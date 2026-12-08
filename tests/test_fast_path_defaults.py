"""Regression tests for fast-path ingest, retrieval, and sidecar defaults."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cymatix_context import native, tagger
from cymatix_context.config import IngestionConfig, load_config
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.storage import sidecars
from cymatix_context.tagger_rules import RuleNlp
from tests.conftest import make_gene


def test_ingestion_config_fast_path_defaults():
    cfg = IngestionConfig()
    assert cfg.tagger_impl == "rules"
    assert cfg.defer_indexes is True
    assert cfg.build_sidecars_on_ingest is True
    assert cfg.ingest_workers == 0


def test_shipped_toml_matches_fast_path_defaults():
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(str(repo_root / "cymatix.toml"))
    assert cfg.ingestion.tagger_impl == "rules"
    assert cfg.ingestion.defer_indexes is True
    assert cfg.ingestion.build_sidecars_on_ingest is True
    assert cfg.ingestion.ingest_workers == 0


def test_env_overrides_fast_path_config(tmp_path, monkeypatch):
    toml_path = tmp_path / "cymatix.toml"
    toml_path.write_text("[ingestion]\ntagger_impl = \"rules\"\n", encoding="utf-8")
    monkeypatch.setenv("CYMATIX_TAGGER_IMPL", "spacy")
    monkeypatch.setenv("CYMATIX_DEFER_INDEXES", "0")
    monkeypatch.setenv("CYMATIX_BUILD_SIDECARS", "false")
    cfg = load_config(str(toml_path))
    assert cfg.ingestion.tagger_impl == "spacy"
    assert cfg.ingestion.defer_indexes is False
    assert cfg.ingestion.build_sidecars_on_ingest is False


def test_invalid_tagger_impl_raises_value_error(tmp_path):
    toml_path = tmp_path / "bad.toml"
    toml_path.write_text("[ingestion]\ntagger_impl = \"bogus\"\n", encoding="utf-8")
    with pytest.raises(ValueError, match="tagger_impl"):
        load_config(str(toml_path))


def test_tagger_defaults_to_rules_without_env(monkeypatch):
    monkeypatch.delenv("CYMATIX_TAGGER_IMPL", raising=False)
    monkeypatch.setattr(tagger, "_nlp", None)
    monkeypatch.setattr(tagger, "_nlp_impl", None)
    assert isinstance(tagger._get_nlp(), RuleNlp)
    monkeypatch.setattr(tagger, "_nlp", None)
    monkeypatch.setattr(tagger, "_nlp_impl", None)


def test_build_all_sidecars_skips_when_native_unavailable(tmp_path, monkeypatch):
    db_path = tmp_path / "s.db"
    db_path.write_bytes(b"")
    monkeypatch.setattr(native, "AVAILABLE", False)
    rep = sidecars.build_all_sidecars(str(db_path))
    assert rep["tagidx"] is None
    assert rep["tantivy"] is None
    assert rep["skipped"] and "native unavailable" in rep["skipped"]
    assert rep["errors"] == []


def test_build_all_sidecars_skips_memory_store():
    rep = sidecars.build_all_sidecars(":memory:")
    assert rep["skipped"] == "not a file-backed store"


def test_build_all_sidecars_stamps_and_builds_both(tmp_path, monkeypatch):
    db_path = tmp_path / "store.db"
    store = KnowledgeStore(str(db_path), cover_index_autobuild=False)
    store.upsert_doc(make_gene(gene_id="g1", content="alpha beta gamma", domains=["alpha"]))
    store.close()

    monkeypatch.setattr(native, "AVAILABLE", True)
    monkeypatch.setattr(native, "has", lambda name: name in ("tagidx_build", "bm25_build_from_sqlite"))
    monkeypatch.setattr(
        sidecars,
        "build_tag_index",
        lambda path, busy_timeout_s=60.0: {
            "gen": 7, "n_docs": 1, "n_tags": 1, "n_postings": 1,
            "n_skipped": 0, "bytes": 64, "seconds": 0.01, "path": f"{path}.tagidx",
        },
    )

    def _fake_bm25_build(path, out_dir, num_threads=4, heap_mb=512, schema="v1"):
        os.makedirs(out_dir, exist_ok=True)
        (Path(out_dir) / "meta.json").write_text("{}", encoding="utf-8")
        return (1, 0.01)

    monkeypatch.setattr(native, "bm25_build_from_sqlite", _fake_bm25_build)
    monkeypatch.setattr(native, "clear_bm25_pool", lambda _p=None: None)

    rep = sidecars.build_all_sidecars(str(db_path))
    assert rep["errors"] == []
    assert rep["tagidx"]["gen"] == 7
    assert rep["tantivy"]["gen"] == 7
    assert rep["tantivy"]["n_docs"] == 1
    gen_file = Path(f"{db_path}.tantivy") / ".cymatix_gen"
    assert gen_file.read_text(encoding="utf-8").strip() == "7"


def test_tantivy_freshness_gate_falls_back_when_dirty(tmp_path, monkeypatch):
    db_path = tmp_path / "fresh.db"
    store = KnowledgeStore(str(db_path), cover_index_autobuild=False)
    try:
        store.upsert_doc(make_gene(gene_id="g1", content="hello world", domains=["hello"]))
        tdir = tmp_path / "fresh.db.tantivy"
        tdir.mkdir()

        # Legacy unstamped directory is usable when CYMATIX_TANTIVY is enabled.
        monkeypatch.delenv("CYMATIX_TANTIVY", raising=False)
        assert store._tantivy_dir_if_fresh(str(db_path)) == str(tdir)

        # Disabled via env -> None.
        monkeypatch.setenv("CYMATIX_TANTIVY", "0")
        assert store._tantivy_dir_if_fresh(str(db_path)) is None
        monkeypatch.delenv("CYMATIX_TANTIVY", raising=False)

        # Stamp tagidx_state to (gen=3, dirty=0) and matching .cymatix_gen -> fresh!
        conn = sqlite3.connect(str(db_path))
        conn.execute("UPDATE tagidx_state SET gen = 3, dirty = 0 WHERE id = 0")
        conn.commit()
        conn.close()
        (tdir / ".cymatix_gen").write_text("3\n", encoding="utf-8")
        assert store._tantivy_dir_if_fresh(str(db_path)) == str(tdir)

        # A write flips dirty=1 via trigger -> stale, falls back to FTS5!
        store.upsert_doc(make_gene(gene_id="g2", content="second doc", domains=["second"]))
        assert store._tantivy_dir_if_fresh(str(db_path)) is None
    finally:
        store.close()


def test_cli_ingest_rebuilds_sidecars_by_default_and_honors_opt_out(tmp_path, monkeypatch):
    from cymatix_context.cli import cmd_ingest

    f1 = tmp_path / "a.txt"
    f1.write_text("hello world", encoding="utf-8")

    fake_sess = MagicMock()
    fake_sess.config = MagicMock(ingestion=IngestionConfig())
    fake_sess.wire_format = "legacy"
    fake_sess.ingest.return_value = MagicMock(gene_ids=["g1"], bytes_written=11)
    fake_sess.rebuild_sidecars.return_value = {
        "tagidx": {"gen": 1}, "tantivy": {"gen": 1}, "skipped": None, "errors": [],
    }
    monkeypatch.setattr(cmd_ingest, "open_session", lambda: fake_sess)

    # Single file stays in-process (no ingest_many) and calls rebuild_sidecars().
    rc = cmd_ingest.run([str(f1), "--json"])
    assert rc == 0
    fake_sess.ingest.assert_called_once()
    fake_sess.ingest_many.assert_not_called()
    fake_sess.rebuild_sidecars.assert_called_once()

    # --no-sidecars skips rebuild_sidecars().
    fake_sess.rebuild_sidecars.reset_mock()
    rc2 = cmd_ingest.run([str(f1), "--no-sidecars", "--json"])
    assert rc2 == 0
    fake_sess.rebuild_sidecars.assert_not_called()
