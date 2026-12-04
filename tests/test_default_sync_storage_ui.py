"""Tests for human-readable storage sizing, per-store file filters, Sync Now, and Simple/Advanced UI."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from cymatix_context.config import SyncConfig
from cymatix_context.launcher.genome_registry import (
    format_bytes,
    measure_sidecar_bytes,
    volume_usage,
)
from cymatix_context.store_settings import (
    StoreSettings,
    apply_to_sync_config,
    load_settings,
    normalize_excludes,
    normalize_extensions,
    save_settings,
)


def test_format_bytes_scales_b_kb_mb_gb_tb():
    assert format_bytes(0) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1024) == "1.00 KB"
    assert format_bytes(1536) == "1.50 KB"
    assert format_bytes(5 * 1024 * 1024) == "5.00 MB"
    assert format_bytes(250 * 1024 * 1024) == "250.0 MB"
    assert format_bytes(3 * 1024 ** 3) == "3.00 GB"
    assert format_bytes(2 * 1024 ** 4) == "2.00 TB"


def test_measure_sidecar_bytes_and_volume_usage(tmp_path: Path):
    db = tmp_path / "main.db"
    db.write_bytes(b"a" * 2048)
    (tmp_path / "main.db-wal").write_bytes(b"b" * 1024)
    (tmp_path / "main.db.cymatix.json").write_text("{}", encoding="utf-8")
    tantivy_dir = tmp_path / "main.db.tantivy"
    tantivy_dir.mkdir()
    (tantivy_dir / "seg.bin").write_bytes(b"c" * 4096)

    sidecar = measure_sidecar_bytes(db)
    assert sidecar >= 1024 + 4096 + 2

    vol = volume_usage(db)
    assert vol is not None
    assert vol["total_bytes"] > 0
    assert vol["free_bytes"] >= 0
    assert any(u in vol["total_human"] for u in ("KB", "MB", "GB", "TB"))
    assert 0.0 <= vol["used_pct"] <= 100.0


def test_store_settings_file_filters_roundtrip_and_apply(tmp_path: Path):
    db = tmp_path / "notes.db"
    db.write_bytes(b"")

    assert normalize_extensions(["MD", ".txt", " md ", ".", ""]) == [".md", ".txt"]
    assert normalize_excludes([" .git ", "node_modules", ".git", ""]) == [".git", "node_modules"]

    st = StoreSettings(
        frozen=False,
        sync_enabled=True,
        sync_roots=[str(tmp_path)],
        sync_include=["MD", ".pdf"],
        sync_exclude=["node_modules", ".git"],
        sync_max_file_bytes=5 * 1024 * 1024,
    )
    save_settings(db, st)
    loaded = load_settings(db)
    assert loaded.sync_include == [".md", ".pdf"]
    assert loaded.sync_exclude == ["node_modules", ".git"]
    assert loaded.sync_max_file_bytes == 5 * 1024 * 1024

    applied = apply_to_sync_config(SyncConfig(), loaded)
    assert applied.enabled is True
    assert applied.include == [".md", ".pdf"]
    assert applied.exclude == ["node_modules", ".git"]
    assert applied.max_file_bytes == 5 * 1024 * 1024


def test_launcher_filters_api_sync_now_and_simple_mode_html(tmp_path: Path):
    from cymatix_context.launcher import genome_registry
    from cymatix_context.launcher.app import create_app

    db = tmp_path / "test.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE genes (gene_id TEXT, source_id TEXT)")
    conn.execute("INSERT INTO genes VALUES ('g1', 'docs/readme.md')")
    conn.commit()
    conn.close()

    info = genome_registry._read_genome_info(db)

    store = MagicMock()
    store.load.return_value = {}
    supervisor = MagicMock()
    supervisor.is_running.return_value = False
    supervisor.owns_process.return_value = False
    supervisor.last_start_pending = False
    supervisor.cymatix_port = 11437
    supervisor.cymatix_host = "127.0.0.1"
    collector = MagicMock()
    collector.collect.return_value = {
        "cymatix": {"running": False, "availability": "stopped"},
        "database": {
            "active_path": str(db),
            "count": 1,
            "volume": volume_usage(db),
            "entries": [{
                **info.as_dict(),
                "is_active": True,
                "settings": {"frozen": False, "sync_enabled": True, "sync_roots": [str(tmp_path)]},
                "sync": {
                    "enabled": True,
                    "roots": [str(tmp_path)],
                    "source": "store",
                    "include": [".md", ".txt"],
                    "exclude": [".git"],
                    "max_file_bytes": 2 * 1024 * 1024,
                    "max_file_human": "2.00 MB",
                },
            }],
        },
    }

    app = create_app(store=store, supervisor=supervisor, collector=collector)

    with TestClient(app) as client:
        html = client.get("/").text
        assert 'data-action="ui-mode-toggle"' in html
        assert 'data-storage-volume' in html
        assert 'data-filters-modal' in html
        assert 'data-action="store-open-filters"' in html
        assert 'data-action="store-sync-now"' in html

        # Sync now returns 503 when server is stopped.
        r_sync = client.post("/api/sync/rescan")
        assert r_sync.status_code == 503

        # Persist per-store file filters through /api/genome/settings.
        with patch.object(genome_registry, "discover_genomes", return_value=[info]), \
             patch.object(genome_registry, "active_genome_path", return_value=db):
            r_set = client.post(
                "/api/genome/settings",
                json={
                    "path": str(db),
                    "sync_include": [".md", "py"],
                    "sync_exclude": [".git", "dist"],
                    "sync_max_file_bytes": 4 * 1024 * 1024,
                },
            )
        assert r_set.status_code == 200
        saved = load_settings(db)
        assert saved.sync_include == [".md", ".py"]
        assert saved.sync_exclude == [".git", "dist"]
        assert saved.sync_max_file_bytes == 4 * 1024 * 1024
