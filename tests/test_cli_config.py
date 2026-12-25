"""Tests for `cymatix config show`."""
from __future__ import annotations

import pytest

import json

from tests.conftest import run_cli as _run


def test_config_show_emits_json_by_default(monkeypatch, tmp_path):
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text(
        "[budget]\nribosome_tokens = 3500\n[server]\nport = 11437\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CYMATIX_CONFIG", str(cfg))

    rc, out, err = _run(["config", "show"])
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["budget"]["ribosome_tokens"] == 3500
    assert payload["server"]["port"] == 11437


def test_config_show_text_mode(monkeypatch, tmp_path):
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text("[budget]\nribosome_tokens = 4000\n", encoding="utf-8")
    monkeypatch.setenv("CYMATIX_CONFIG", str(cfg))

    rc, out, err = _run(["config", "show", "--text"])
    assert rc == 0, err
    assert "ribosome_tokens" in out
    assert "4000" in out


def test_config_show_falls_back_to_defaults_when_no_toml(monkeypatch, tmp_path):
    monkeypatch.setenv("CYMATIX_CONFIG", str(tmp_path / "missing.toml"))

    rc, out, err = _run(["config", "show"])
    assert rc == 0, err
    payload = json.loads(out)
    assert isinstance(payload.get("budget"), dict)
    assert isinstance(payload.get("server"), dict)


def test_config_show_text_mode_uses_json_scalars(monkeypatch, tmp_path):
    """Booleans + None should serialize as JSON (true/false/null), not Python repr."""
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text(
        "[budget]\nlegibility_enabled = true\nsession_delivery_enabled = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CYMATIX_CONFIG", str(cfg))

    rc, out, err = _run(["config", "show", "--text"])
    assert rc == 0, err
    assert "= true" in out
    assert "= false" in out
    assert "= True" not in out
    assert "= False" not in out


@pytest.mark.parametrize("how", [[], ["--text"]])
def test_config_show_hides_the_admin_token(capsys, monkeypatch, how):
    """As /admin/config-dump does: this output ends up in issues and chats."""
    from cymatix_context.cli import cmd_config

    monkeypatch.setenv("CYMATIX_ADMIN_TOKEN", "s3cret-token")
    assert cmd_config.run(["show", *how]) == 0
    out = capsys.readouterr().out
    assert "s3cret-token" not in out
    assert "<redacted>" in out


def test_shown_settings_hold_no_password_of_an_address():
    from cymatix_context.config import CymatixConfig, shown_config

    config = CymatixConfig()
    config.server.upstream = "http://me:s3c@ret@models:1/v1?key=s3cret&x=1"
    config.encoder_daemon.url = "http://127.0.0.1:11440"
    shown = shown_config(config)
    assert shown["server"]["upstream"] == "http://<redacted>@models:1/v1?<redacted>"
    assert shown["encoder_daemon"]["url"] == "http://127.0.0.1:11440"
    assert config.server.upstream.startswith("http://me:")
