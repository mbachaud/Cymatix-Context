"""Issue #593 step 1: deprecation warnings for retired knobs.

Each knob below turns on a path that is off by default and scheduled for
removal. Setting one must warn once per process (log WARNING + a
DeprecationWarning), naming the key, the tombstone tag and the issue, and
``/admin/config-dump`` must list it. Defaults and the shipped cymatix.toml
must stay silent. Behaviour is unchanged: the knob still takes effect.
"""
from __future__ import annotations

import logging
import warnings
from pathlib import Path

import pytest

from cymatix_context import config as cfgmod
from cymatix_context.config import (
    CymatixConfig,
    ServerConfig,
    deprecated_knobs_set,
    load_config,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# (toml section, toml line, dotted key reported)
RETIRED = [
    ("retrieval", "dense_embedding_enabled = true", "retrieval.dense_embedding_enabled"),
    ("ingestion", "dense_embed_on_ingest = true", "ingestion.dense_embed_on_ingest"),
    ("ingestion", "splade_enabled = true", "ingestion.splade_enabled"),
    ("ingestion", "sema_embed_on_ingest = true", "ingestion.sema_embed_on_ingest"),
    ("encoder_daemon", 'url = "http://127.0.0.1:11440"', "encoder_daemon.url"),
    ("retrieval", "cover_walk_enabled = true", "retrieval.cover_walk_enabled"),
    ("retrieval", "pki_enabled = true", "retrieval.pki_enabled"),
    ("retrieval", 'fusion_mode = "additive"', "retrieval.fusion_mode"),
    ("retrieval", 'blend_mode = "legacy"', "retrieval.blend_mode"),
]


@pytest.fixture(autouse=True)
def _fresh_warning_state(monkeypatch):
    monkeypatch.delenv("CYMATIX_ENCODER_URL", raising=False)
    cfgmod._reset_retired_warnings()
    yield
    cfgmod._reset_retired_warnings()


def _write_toml(tmp_path: Path, section: str, line: str) -> Path:
    p = tmp_path / "cymatix.toml"
    p.write_text(f"[{section}]\n{line}\n", encoding="utf-8")
    return p


def _retired_records(caplog):
    return [
        r for r in caplog.records
        if r.levelno >= logging.WARNING and cfgmod.RETIRED_KNOBS_TAG in r.getMessage()
    ]


def test_defaults_report_nothing():
    assert deprecated_knobs_set(CymatixConfig()) == []


def test_shipped_toml_is_silent(caplog):
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        cfg = load_config(str(REPO_ROOT / "cymatix.toml"))
    assert deprecated_knobs_set(cfg) == []
    assert _retired_records(caplog) == []


@pytest.mark.parametrize("section,line,key", RETIRED, ids=[r[2] for r in RETIRED])
def test_each_retired_knob_warns_and_is_reported(tmp_path, caplog, section, line, key):
    path = _write_toml(tmp_path, section, line)
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        with pytest.warns(DeprecationWarning, match=key.replace(".", r"\.")):
            cfg = load_config(str(path))
    assert deprecated_knobs_set(cfg) == [key]
    recs = _retired_records(caplog)
    assert len(recs) == 1
    msg = recs[0].getMessage()
    assert key in msg
    assert "#593" in msg


def test_removed_encoder_daemon_url_is_ignored_and_says_so(tmp_path, caplog):
    """#593 PR A: the daemon is gone; the key still loads, warns, and does nothing."""
    import importlib.util

    assert importlib.util.find_spec("cymatix_context.encoder_daemon") is None
    assert importlib.util.find_spec("cymatix_context.backends.encoder_client") is None
    path = _write_toml(tmp_path, "encoder_daemon", 'url = "http://127.0.0.1:11440"')
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            cfg = load_config(str(path))
    assert deprecated_knobs_set(cfg) == ["encoder_daemon.url"]
    msg = _retired_records(caplog)[0].getMessage()
    assert "has been removed" in msg and "ignored" in msg
    assert "still takes effect" not in msg


def test_retired_knob_still_takes_effect(tmp_path):
    path = _write_toml(tmp_path, "retrieval", "dense_embedding_enabled = true")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        cfg = load_config(str(path))
    assert cfg.retrieval.dense_embedding_enabled is True


def test_warns_once_per_key_per_process(tmp_path, caplog):
    path = _write_toml(tmp_path, "ingestion", "splade_enabled = true")
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            load_config(str(path))
            load_config(str(path))
    assert len(_retired_records(caplog)) == 1


def test_env_encoder_url_without_config_file_warns(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CYMATIX_ENCODER_URL", "http://127.0.0.1:11440")
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        with pytest.warns(DeprecationWarning, match=r"encoder_daemon\.url"):
            cfg = load_config(str(tmp_path / "missing.toml"))
    assert deprecated_knobs_set(cfg) == ["encoder_daemon.url"]
    assert len(_retired_records(caplog)) == 1


def test_config_dump_lists_deprecated_knobs():
    from cymatix_context.config import RetrievalConfig
    from tests.conftest import make_client, make_cymatix_config

    cfg = make_cymatix_config(
        server=ServerConfig(upstream="http://localhost:11434", admin_token="tok"),
        retrieval=RetrievalConfig(pki_enabled=True),
    )
    with make_client(cfg) as c:
        body = c.get(
            "/admin/config-dump", headers={"Authorization": "Bearer tok"}
        ).json()
    assert body["deprecated_knobs_set"] == ["retrieval.pki_enabled"]


def test_config_dump_empty_at_defaults():
    from tests.conftest import make_client, make_cymatix_config

    cfg = make_cymatix_config(
        server=ServerConfig(upstream="http://localhost:11434", admin_token="tok"),
    )
    with make_client(cfg) as c:
        body = c.get(
            "/admin/config-dump", headers={"Authorization": "Bearer tok"}
        ).json()
    assert body["deprecated_knobs_set"] == []
