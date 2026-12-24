"""`cymatix mcp remove`: take our entries out of a chat host's MCP config."""
from __future__ import annotations

import json

import pytest

from cymatix_context.cli import cmd_mcp, output
from tests.lifecycle_helpers import no_real_machine  # noqa: F401


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text("[server]\nbench_enabled = true\n", encoding="utf-8")
    monkeypatch.setenv("CYMATIX_CONFIG", str(cfg))
    monkeypatch.setenv("APPDATA", str(tmp_path / "home" / "AppData" / "Roaming"))
    monkeypatch.chdir(tmp_path)


def _run(tmp_path, action, *args, ws="ws"):
    return cmd_mcp.run([action, *args, "--workspace", str(tmp_path / ws),
                        "--home", str(tmp_path / "home")])


def _install(tmp_path, *args, **kw):
    assert _run(tmp_path, "install", *args, **kw) == output.EXIT_OK


def _names(path):
    return set(json.loads(path.read_text(encoding="utf-8"))["mcpServers"])


@pytest.mark.parametrize("args", [(), ("--host", "cursor", "--all"), ("--host", "nope")])
def test_needs_exactly_one_of_host_or_all(tmp_path, args):
    with pytest.raises(SystemExit) as exc:
        _run(tmp_path, "remove", *args)
    assert exc.value.code == output.EXIT_BAD_ARGS


def test_host_removes_every_lane_in_both_scopes_and_nothing_else(tmp_path, capsys):
    for scope in ("user", "workspace"):
        _install(tmp_path, "--host", "cursor", "--scope", scope)
        _install(tmp_path, "--host", "cursor", "--scope", scope, "--lane", "bench")
    _install(tmp_path, "--host", "windsurf")
    capsys.readouterr()
    assert _run(tmp_path, "remove", "--host", "cursor") == output.EXIT_OK
    assert _names(tmp_path / "home" / ".cursor" / "mcp.json") == set()
    assert _names(tmp_path / "ws" / ".cursor" / "mcp.json") == set()
    assert _names(tmp_path / "home" / ".codeium/windsurf/mcp_config.json") == {"cymatix-context"}
    out = capsys.readouterr().out
    assert out.count("removed cymatix-context") == 4 and "backed up to" in out


def test_all_covers_every_host(tmp_path):
    _install(tmp_path, "--host", "cursor", "--scope", "user")
    _install(tmp_path, "--host", "windsurf")
    assert _run(tmp_path, "remove", "--all") == output.EXIT_OK
    assert _names(tmp_path / "home" / ".cursor" / "mcp.json") == set()
    assert _names(tmp_path / "home" / ".codeium/windsurf/mcp_config.json") == set()


def test_lane_removes_only_that_entry_even_if_no_longer_configured(tmp_path):
    _install(tmp_path, "--host", "cursor", "--scope", "user")
    _install(tmp_path, "--host", "cursor", "--scope", "user", "--lane", "bench")
    (tmp_path / "cymatix.toml").write_text("", encoding="utf-8")
    assert _run(tmp_path, "remove", "--host", "cursor", "--lane", "bench") == output.EXIT_OK
    assert _names(tmp_path / "home" / ".cursor" / "mcp.json") == {"cymatix-context"}


def test_scope_limits_the_removal(tmp_path):
    for scope in ("user", "workspace"):
        _install(tmp_path, "--host", "cursor", "--scope", scope)
    assert _run(tmp_path, "remove", "--host", "cursor", "--scope", "workspace") == output.EXIT_OK
    assert _names(tmp_path / "home" / ".cursor" / "mcp.json") == {"cymatix-context"}
    assert _names(tmp_path / "ws" / ".cursor" / "mcp.json") == set()


def test_other_projects_are_left_alone(tmp_path):
    _install(tmp_path, "--host", "cursor", "--scope", "workspace", ws="elsewhere")
    _install(tmp_path, "--host", "cursor", "--scope", "workspace")
    assert _run(tmp_path, "remove", "--host", "cursor") == output.EXIT_OK
    assert _names(tmp_path / "elsewhere" / ".cursor" / "mcp.json") == {"cymatix-context"}


def test_other_installs_entries_go_but_unrecognized_ones_stay(tmp_path, capsys):
    path = tmp_path / "home" / ".cursor" / "mcp.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"mcpServers": {
        "cymatix-context": {"command": "/opt/cymatix-engine", "args": ["mcp"]},
        "cymatix-context-mine": {"command": "node", "args": ["mine.js"]},
    }}), encoding="utf-8")
    assert _run(tmp_path, "remove", "--host", "cursor") == output.EXIT_OK
    assert _names(path) == {"cymatix-context-mine"}
    assert "kept cymatix-context-mine" in capsys.readouterr().out


def test_dry_run_changes_nothing(tmp_path, capsys):
    _install(tmp_path, "--host", "cursor", "--scope", "user")
    path = tmp_path / "home" / ".cursor" / "mcp.json"
    raw = path.read_bytes()
    capsys.readouterr()
    assert _run(tmp_path, "remove", "--host", "cursor", "--dry-run") == output.EXIT_OK
    assert f"would remove cymatix-context from {path}" in capsys.readouterr().out
    assert path.read_bytes() == raw and len(list(path.parent.iterdir())) == 1


def test_nothing_found(tmp_path, capsys):
    assert _run(tmp_path, "remove", "--all") == output.EXIT_OK
    assert "no Cymatix entries found" in capsys.readouterr().out


def test_unreadable_file_fails(tmp_path, capsys):
    path = tmp_path / "home" / ".cursor" / "mcp.json"
    path.parent.mkdir(parents=True)
    path.write_text("{ not json", encoding="utf-8")
    assert _run(tmp_path, "remove", "--host", "cursor") == output.EXIT_ERROR
    assert str(path) in capsys.readouterr().err
    # Another host's broken file is not this command's business.
    assert _run(tmp_path, "remove", "--host", "windsurf") == output.EXIT_OK


def test_says_when_a_skill_or_plugin_stays(tmp_path, capsys):
    assert _run(tmp_path, "install-plugin", "--host", "antigravity") == output.EXIT_OK
    _install(tmp_path, "--host", "cline", "--with-skill")
    capsys.readouterr()
    assert _run(tmp_path, "remove", "--all") == output.EXIT_OK
    out = capsys.readouterr().out
    assert "skill file stays" in out and "plugin folder stays" in out
