"""load_config() records where its settings came from (config_source), warns
once when it falls back to the built-in defaults, and /admin/config-dump
reports it."""
from __future__ import annotations

import logging

import pytest

from cymatix_context import config as config_mod
from cymatix_context.config import config_source, load_config


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.delenv("CYMATIX_CONFIG", raising=False)
    monkeypatch.setattr(config_mod, "_WARNED_CONFIG_FALLBACK", set())
    monkeypatch.setattr(config_mod, "_LAST_CONFIG_SOURCE", {})


def _fallback_warnings(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "built-in defaults" in r.getMessage()]


def test_loaded_file_is_reported(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text("[know]\nemit_floor = 0.45\n", encoding="utf-8")
    cfg = load_config(str(p))
    assert cfg.know.emit_floor == 0.45
    src = config_source()
    assert src["status"] == "file"
    assert src["via"] == "argument"
    assert src["path"] == str(p.resolve())


def test_missing_file_reports_defaults_and_warns_once(tmp_path, caplog):
    missing = tmp_path / "nope.toml"
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        load_config(str(missing))
        load_config(str(missing))
    assert config_source()["status"] == "missing"
    assert config_source()["path"] == str(missing.resolve())
    assert len(_fallback_warnings(caplog)) == 1


def test_cwd_discovery_is_named(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    load_config()
    src = config_source()
    assert src["via"] == "cwd"
    assert src["status"] == "missing"
    assert src["path"] == str((tmp_path / "cymatix.toml").resolve())


def test_env_path_is_named(tmp_path, monkeypatch):
    p = tmp_path / "lane.toml"
    p.write_text("", encoding="utf-8")
    monkeypatch.setenv("CYMATIX_CONFIG", str(p))
    load_config()
    assert config_source()["via"] == "CYMATIX_CONFIG"
    assert config_source()["status"] == "file"


def test_malformed_file_is_reported(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text("[know\n", encoding="utf-8")
    load_config(str(p))
    src = config_source()
    assert src["status"] == "malformed"
    assert src["error"]


def test_config_dump_includes_source(tmp_path):
    from cymatix_context.config import ServerConfig
    from tests.conftest import make_client, make_cymatix_config

    p = tmp_path / "cymatix.toml"
    p.write_text("", encoding="utf-8")
    load_config(str(p))
    cfg = make_cymatix_config(
        server=ServerConfig(upstream="http://localhost:11434", admin_token="tok"),
    )
    with make_client(cfg) as c:
        body = c.get("/admin/config-dump", headers={"Authorization": "Bearer tok"}).json()
    assert body["config_source"]["path"] == str(p.resolve())
    assert body["config_source"]["status"] == "file"
