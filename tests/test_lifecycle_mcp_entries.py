"""Finding, removing and recording MCP entries in chat-host configs."""
from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import pytest

from cymatix_context.cli import cmd_mcp, output
from cymatix_context.lifecycle import mcp_entries
from cymatix_context.lifecycle.mcp_entries import (
    backups_of, cut_toml_table, entry_owner, find_entries, record_target,
    recorded_targets, remove_entry,
)
from tests.lifecycle_helpers import make_roots, no_real_machine  # noqa: F401


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text("[server]\nbench_enabled = true\n", encoding="utf-8")
    monkeypatch.setenv("CYMATIX_CONFIG", str(cfg))
    monkeypatch.setenv("APPDATA", str(tmp_path / "home" / "AppData" / "Roaming"))


def _install(tmp_path, *args, action="install", ws="work"):
    return cmd_mcp.run([action, *args, "--workspace", str(tmp_path / ws),
                        "--home", str(tmp_path / "home")])


def _parse(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    return tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)


HOST_SCOPES = [(h, s) for h, scopes in cmd_mcp._TARGETS.items()
               for s in (scopes or {"user": ""})]


@pytest.mark.parametrize("host,scope", HOST_SCOPES)
def test_install_then_remove_restores_every_host(tmp_path, host, scope):
    import sys
    roots = make_roots(tmp_path, platform=sys.platform)
    path = cmd_mcp.target_path(host, scope, workspace=roots.cwd, home=roots.home,
                               appdata=roots.appdata)
    before: dict = {"zz_setting": "é"}
    node = before
    for key in cmd_mcp.container_path(host):
        node[key] = {}
        node = node[key]
    node["other"] = {"command": "x"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cmd_mcp._serialize_config(before, cmd_mcp._HOST_FORMAT.get(host, "json")),
                    encoding="utf-8")

    assert _install(tmp_path, "--host", host, "--scope", scope) == output.EXIT_OK
    assert _install(tmp_path, "--host", host, "--scope", scope, "--lane", "bench") == output.EXIT_OK
    entries, problems = find_entries(roots)
    assert problems == []
    assert {(e.host, e.path, e.name, e.owner, e.scope) for e in entries} == {
        (host, path, "cymatix-context", "pip", scope),
        (host, path, "cymatix-context-bench", "pip", scope)}
    for entry in entries:
        result = remove_entry(entry)
        assert result.ok and result.backup.exists()
    assert _parse(path) == before
    assert find_entries(roots) == ([], [])


CODEX = '''# my notes
model = "x"

[mcp_servers.cymatix-context]
command = "python"
args = ["-m", "cymatix_context.mcp_server"]
[mcp_servers.cymatix-context.env]
A = "1"
[mcp_servers.cymatix-context.tools.cymatix_health]
approval = "auto"

# keep this comment
[mcp_servers.other]
command = "y"
[projects.'f:\\projects\\cymatix-context']
trust = true
'''
OURS = ("mcp_servers", "cymatix-context")


def test_toml_cut_keeps_comments_and_neighbours():
    out = cut_toml_table(CODEX, OURS)
    assert out == (CODEX[:CODEX.index("[mcp_servers.cymatix-context]")]
                   + CODEX[CODEX.index("# keep this"):])


def test_toml_cut_keeps_crlf():
    text = CODEX.replace("\n", "\r\n")
    assert cut_toml_table(text, OURS) == cut_toml_table(CODEX, OURS).replace("\n", "\r\n")


def test_toml_cut_keeps_notes_at_the_end_of_the_file():
    text = '[mcp_servers.cymatix-context]\ncommand = "python"\n\n# todo\n\n# more\n'
    assert cut_toml_table(text, OURS) == "# todo\n\n# more\n"


def test_toml_cut_handles_split_and_quoted_tables():
    text = ('[mcp_servers."cymatix-context"]\ncommand = "python"\n'
            '[a]\nx = 1\n[ mcp_servers . cymatix-context . env ] # ours\nA = "1"\n[b]\ny = 2\n')
    assert cut_toml_table(text, OURS) == "[a]\nx = 1\n[b]\ny = 2\n"


@pytest.mark.parametrize("text", [
    'mcp_servers = { cymatix-context = { command = "python" } }\n',
    '[mcp_servers]\ncymatix-context.command = "python"\n',
    '[mcp_servers.cymatix-context]\nargs = [\n["x"]\n]\n[b]\ny = 2\n',
])
def test_toml_it_cannot_cut_is_refused(text):
    with pytest.raises(ValueError):
        cut_toml_table(text, OURS)


def test_lane_entry_is_separate():
    text = CODEX + '[mcp_servers.cymatix-context-bench]\ncommand = "python"\n'
    servers = tomllib.loads(cut_toml_table(text, OURS))["mcp_servers"]
    assert set(servers) == {"other", "cymatix-context-bench"}


@pytest.mark.parametrize("entry,owner", [
    ({"command": "python", "args": ["-m", "cymatix_context.mcp_server"]}, "pip"),
    ({"command": ["python", "-m", "cymatix_context.mcp_server"]}, "pip"),  # opencode
    ({"command": "cmd", "args": ["/c", "python", "-m", "cymatix_context.mcp_server"]}, "pip"),
    ({"command": "C:/Apps/Cymatix/cymatix-engine.exe", "args": ["mcp"]}, "desktop"),
    ({"command": "/opt/Cymatix/cymatix-engine", "args": ["mcp"]}, "desktop"),
    ({"command": "cymatix", "args": ["mcp", "serve"]}, "pip"),
    ({"url": "http://127.0.0.1:11441/mcp"}, "pip"),
    ({"url": "https://example.com/mcp"}, "unrecognized"),
    ({"url": "http://[bad"}, "unrecognized"),
    ({"command": "node", "args": ["mine.js"]}, "unrecognized"),
    ({"command": "node", "args": ["cymatix_context.mcp_server.js"]}, "unrecognized"),
    ({"command": 3, "args": "x"}, "unrecognized"),
    ("not a table", "unrecognized"),
])
def test_entry_owner(tmp_path, entry, owner):
    assert entry_owner(entry, tmp_path) == owner


def test_absolute_python_is_ours_only_inside_our_environment(tmp_path):
    args = ["-m", "cymatix_context.mcp_server"]
    ours, theirs = tmp_path / "a", tmp_path / "ab"
    assert entry_owner({"command": str(ours / "bin" / "python"), "args": args}, ours) == "pip"
    assert entry_owner({"command": str(theirs / "bin" / "python"), "args": args}, ours) == "other"
    assert entry_owner({"command": str(theirs / "bin" / "cymatix")}, ours) == "other"


def test_entry_of_an_environment_nested_in_ours_is_other(tmp_path):
    work = tmp_path / "base" / "envs" / "work"
    (work / "conda-meta").mkdir(parents=True)
    entry = {"command": str(work / "bin" / "python"), "args": ["-m", "cymatix_context.mcp_server"]}
    assert entry_owner(entry, tmp_path / "base") == "other"


def _claude(tmp_path) -> Path:
    path = tmp_path / "home" / ".claude.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"skillUsage": {"cymatix-context": 4}}), encoding="utf-8")
    assert _install(tmp_path, "--host", "claude-code", "--scope", "user") == output.EXIT_OK
    return path


def test_host_change_after_listing_is_kept(tmp_path):
    path = _claude(tmp_path)
    [entry], _ = find_entries(make_roots(tmp_path))
    data = _parse(path)
    data["added_later"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    assert remove_entry(entry).ok
    assert _parse(path)["added_later"] is True


def test_other_mentions_are_ignored(tmp_path):
    path = _claude(tmp_path)
    [entry], _ = find_entries(make_roots(tmp_path))
    assert remove_entry(entry).ok
    assert _parse(path) == {"skillUsage": {"cymatix-context": 4}, "mcpServers": {}}


def test_entry_already_gone_writes_nothing(tmp_path):
    path = _claude(tmp_path)
    [entry], _ = find_entries(make_roots(tmp_path))
    assert remove_entry(entry).ok
    raw, n = path.read_bytes(), len(backups_of(path))
    again = remove_entry(entry)
    assert again.ok and again.backup is None
    assert path.read_bytes() == raw and len(backups_of(path)) == n


@pytest.mark.parametrize("raw", [b"{ not json", b"\xff\xfe{\x00}\x00", b"[]"])
def test_unreadable_config_is_untouched(tmp_path, raw):
    path = _claude(tmp_path)
    [entry], _ = find_entries(make_roots(tmp_path))
    path.write_bytes(raw)
    entries, problems = find_entries(make_roots(tmp_path))
    assert entries == [] and len(problems) == 1 and str(path) in problems[0]
    result = remove_entry(entry)
    assert not result.ok and str(path) in result.message
    assert path.read_bytes() == raw


def test_refused_toml_names_the_table_and_is_untouched(tmp_path):
    path = tmp_path / "home" / ".codex" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text('mcp_servers = { cymatix-context = { command = "python", '
                    'args = ["-m", "cymatix_context.mcp_server"] } }\n', encoding="utf-8")
    raw = path.read_bytes()
    [entry], _ = find_entries(make_roots(tmp_path))
    result = remove_entry(entry)
    assert not result.ok
    assert "mcp_servers.cymatix-context" in result.message and str(path) in result.message
    assert path.read_bytes() == raw and backups_of(path) == []


def test_linked_config_stays_a_link(tmp_path):
    path = _claude(tmp_path)
    real = tmp_path / "dotfiles.json"
    os.replace(path, real)
    try:
        path.symlink_to(real)
    except OSError:
        pytest.skip("cannot create symlinks here")
    [entry], _ = find_entries(make_roots(tmp_path))
    assert remove_entry(entry).ok
    assert path.is_symlink() and _parse(real)["mcpServers"] == {}


def test_recorded_workspace_target_is_found(tmp_path):
    assert _install(tmp_path, "--host", "cursor", "--scope", "workspace", ws="proj") == output.EXIT_OK
    roots = make_roots(tmp_path)
    [entry], _ = find_entries(roots)
    assert entry.path == tmp_path / "proj" / ".cursor" / "mcp.json"
    assert entry.scope == "workspace"
    # A second install does not repeat the record.
    assert _install(tmp_path, "--host", "cursor", "--scope", "workspace", ws="proj") == output.EXIT_OK
    assert recorded_targets(roots.state) == [("cursor", entry.path)]


def test_workspace_argument_finds_unrecorded_projects(tmp_path):
    assert _install(tmp_path, "--host", "cursor", "--scope", "workspace", ws="proj") == output.EXIT_OK
    roots = make_roots(tmp_path)
    (roots.state / "mcp_targets.json").unlink()
    assert find_entries(roots) == ([], [])
    assert len(find_entries(roots, [tmp_path / "proj"])[0]) == 1


def test_plugin_bundle_entry_is_found(tmp_path):
    assert _install(tmp_path, "--host", "antigravity", action="install-plugin") == output.EXIT_OK
    [entry], _ = find_entries(make_roots(tmp_path))
    assert entry.host == "antigravity" and entry.path.name == "mcp_config.json"
    assert entry.path.parent.name == "cymatix-context"


def test_install_dry_run_records_nothing(tmp_path):
    assert _install(tmp_path, "--host", "cursor", "--dry-run") == output.EXIT_OK
    assert not (tmp_path / "home" / ".cymatix").exists()


def test_failed_recording_does_not_fail_the_install(tmp_path, capsys):
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / ".cymatix").write_text("in the way", encoding="utf-8")
    assert _install(tmp_path, "--host", "cursor") == output.EXIT_OK
    assert "record" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["{nope", "{}", '[1, {"host": 2, "path": "x"}, {"host": "cursor"}]'])
def test_malformed_record_is_ignored(tmp_path, raw):
    (tmp_path / "mcp_targets.json").write_text(raw, encoding="utf-8")
    assert recorded_targets(tmp_path) == []
    record_target(tmp_path, "cursor", tmp_path / "a.json")
    assert recorded_targets(tmp_path) == [("cursor", tmp_path / "a.json")]


def test_backups_of_matches_only_ours(tmp_path):
    path = tmp_path / ".mcp.json"
    ours = tmp_path / ".mcp.json.bak-20261222-101112-123456"
    for p in (path, ours, tmp_path / ".mcp.json.bak-mine"):
        p.touch()
    assert backups_of(path) == [ours]


def test_skill_installs_are_recorded_with_their_hash(tmp_path):
    assert _install(tmp_path, "--host", "cline", action="install-skill") == output.EXIT_OK
    [(path, digest)] = mcp_entries.recorded_skills(tmp_path / "home" / ".cymatix")
    assert path == tmp_path / "home" / ".cline" / "skills" / "cymatix-context" / "SKILL.md"
    assert digest == mcp_entries.text_digest(path)
    assert recorded_targets(tmp_path / "home" / ".cymatix") == []
