"""`cymatix mcp install`: point a chat host's MCP config at a lane."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from cymatix_context.cli import cmd_mcp
from cymatix_context.cli import output
from cymatix_context.integrations.host_profiles import get_profile, parse_host_config


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    for var in ("CYMATIX_GENOME_PATH", "CYMATIX_BENCH_ENABLED", "CYMATIX_SERVER_PORT"):
        monkeypatch.delenv(var, raising=False)
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text(
        "[server]\nbench_enabled = true\n"
        "[[lanes]]\n"
        'name = "staging"\nport = 11441\ngenome_path = "genomes/staging/genome.db"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CYMATIX_CONFIG", str(cfg))


def _run(tmp_path, *args):
    return cmd_mcp.run(["install", *args, "--workspace", str(tmp_path / "ws"),
                        "--home", str(tmp_path / "home")])


def _servers(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["mcpServers"]


def test_install_primary_lane_writes_canonical_entry(tmp_path):
    assert _run(tmp_path, "--host", "claude-code") == output.EXIT_OK
    target = tmp_path / "ws" / ".mcp.json"
    entry = _servers(target)["cymatix-context"]
    assert entry["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    assert entry["env"]["CYMATIX_MCP_HOST"] == "claude-code"
    # cymatix-status must accept what we wrote.
    parsed = parse_host_config(target, get_profile("claude-code"))
    assert parsed.configuration == "canonical"


def test_install_other_lanes_sit_beside_the_primary(tmp_path):
    target = tmp_path / "ws" / ".mcp.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}),
                      encoding="utf-8")
    assert _run(tmp_path, "--host", "claude-code") == output.EXIT_OK
    assert _run(tmp_path, "--host", "claude-code", "--lane", "bench") == output.EXIT_OK
    assert _run(tmp_path, "--host", "claude-code", "--lane", "staging") == output.EXIT_OK
    servers = _servers(target)
    assert servers["other"] == {"command": "x"}
    assert servers["cymatix-context-bench"]["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11439"
    assert servers["cymatix-context-staging"]["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11441"
    assert servers["cymatix-context"]["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    # The primary entry stays canonical with lane entries alongside it.
    assert parse_host_config(target, get_profile("claude-code")).configuration == "canonical"


def test_reinstall_keeps_user_env_and_backs_up(tmp_path):
    target = tmp_path / "ws" / ".mcp.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"mcpServers": {"cymatix-context": {
        "command": "python", "args": ["-m", "cymatix_context.mcp_server"],
        "env": {"CYMATIX_MCP_URL": "http://127.0.0.1:9999", "CYMATIX_USER": "max"},
    }}}), encoding="utf-8")
    original = target.read_text(encoding="utf-8")
    assert _run(tmp_path, "--host", "claude-code") == output.EXIT_OK
    env = _servers(target)["cymatix-context"]["env"]
    assert env["CYMATIX_USER"] == "max"
    assert env["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    backups = list(target.parent.glob(".mcp.json.bak-*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == original


def test_unknown_lane_is_rejected_and_nothing_written(tmp_path, capsys):
    assert _run(tmp_path, "--host", "claude-code", "--lane", "nope") == output.EXIT_BAD_ARGS
    assert not (tmp_path / "ws" / ".mcp.json").exists()
    assert "staging" in capsys.readouterr().err


def test_invalid_json_target_is_left_alone(tmp_path):
    target = tmp_path / "ws" / ".mcp.json"
    target.parent.mkdir(parents=True)
    target.write_text("{ not json", encoding="utf-8")
    assert _run(tmp_path, "--host", "claude-code") == output.EXIT_ERROR
    assert target.read_text(encoding="utf-8") == "{ not json"


def test_dry_run_writes_nothing(tmp_path, capsys):
    assert _run(tmp_path, "--host", "claude-code", "--lane", "bench", "--dry-run") == output.EXIT_OK
    assert not (tmp_path / "ws" / ".mcp.json").exists()
    assert "cymatix-context-bench" in capsys.readouterr().out


@pytest.mark.parametrize("host,scope,expected", [
    ("claude-code", "workspace", "ws/.mcp.json"),
    ("claude-code", "user", "home/.claude.json"),
    ("cursor", "workspace", "ws/.cursor/mcp.json"),
    ("cursor", "user", "home/.cursor/mcp.json"),
    ("gemini-cli", "user", "home/.gemini/settings.json"),
    ("antigravity", "workspace", "ws/.agents/mcp_config.json"),
    ("antigravity", "user", "home/.gemini/config/mcp_config.json"),
    ("codex", "workspace", "ws/.codex/config.toml"),
    ("codex", "user", "home/.codex/config.toml"),
    ("vscode", "workspace", "ws/.vscode/mcp.json"),
    ("windsurf", "user", "home/.codeium/windsurf/mcp_config.json"),
    ("qwen-code", "workspace", "ws/.qwen/settings.json"),
    ("qwen-code", "user", "home/.qwen/settings.json"),
    ("kimi-code", "user", "home/.kimi/mcp.json"),
])
def test_target_paths(tmp_path, host, scope, expected):
    got = cmd_mcp.target_path(host, scope, workspace=tmp_path / "ws", home=tmp_path / "home")
    assert got == tmp_path / expected


def test_install_antigravity_windsurf_qwen_kimi_canonical(tmp_path):
    assert _run(tmp_path, "--host", "antigravity") == output.EXIT_OK
    ag_target = tmp_path / "home" / ".gemini" / "config" / "mcp_config.json"
    assert parse_host_config(ag_target, get_profile("antigravity")).configuration == "canonical"
    assert _servers(ag_target)["cymatix-context"]["env"]["CYMATIX_AGENT_KIND"] == "gemini"

    assert _run(tmp_path, "--host", "gemini-cli") == output.EXIT_OK
    gcli_target = tmp_path / "home" / ".gemini" / "settings.json"
    assert parse_host_config(gcli_target, get_profile("gemini-cli")).configuration == "canonical"
    assert _servers(gcli_target)["cymatix-context"]["env"]["CYMATIX_AGENT_KIND"] == "gemini"

    for host, rel in [
        ("windsurf", ".codeium/windsurf/mcp_config.json"),
        ("qwen-code", ".qwen/settings.json"),
        ("kimi-code", ".kimi/mcp.json"),
    ]:
        assert _run(tmp_path, "--host", host) == output.EXIT_OK
        target = tmp_path / "home" / rel
        entry = _servers(target)["cymatix-context"]
        assert entry["env"]["CYMATIX_MCP_HOST"] == host
        assert entry["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"


def test_install_vscode_uses_servers_and_stdio_type(tmp_path):
    assert _run(tmp_path, "--host", "vscode") == output.EXIT_OK
    target = tmp_path / "ws" / ".vscode" / "mcp.json"
    data = json.loads(target.read_text(encoding="utf-8"))
    assert "mcpServers" not in data
    entry = data["servers"]["cymatix-context"]
    assert entry["type"] == "stdio"
    assert entry["command"] == "python"
    assert entry["env"]["CYMATIX_MCP_HOST"] == "vscode"


def test_install_codex_fresh_is_canonical(tmp_path):
    assert _run(tmp_path, "--host", "codex") == output.EXIT_OK
    target = tmp_path / "home" / ".codex" / "config.toml"
    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    entry = parsed["mcp_servers"]["cymatix-context"]
    assert entry["command"] == "python"
    assert entry["args"] == ["-m", "cymatix_context.mcp_server"]
    assert entry["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    assert entry["env"]["CYMATIX_MCP_HOST"] == "codex"


def test_install_codex_toml_preserves_unicode_and_windows_paths(tmp_path):
    target = tmp_path / "home" / ".codex" / "config.toml"
    target.parent.mkdir(parents=True)
    target.write_text(
        'model = "gpt-5"\n'
        'note = "Ship fast 🚀"\n'
        '[projects."C:\\\\Users\\\\dev\\\\proj"]\n'
        'trust_level = "trusted"\n',
        encoding="utf-8",
    )
    assert _run(tmp_path, "--host", "codex") == output.EXIT_OK
    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    assert parsed["note"] == "Ship fast 🚀"
    assert parsed["projects"][r"C:\Users\dev\proj"]["trust_level"] == "trusted"
    assert parsed["mcp_servers"]["cymatix-context"]["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    assert parse_host_config(target, get_profile("codex")).configuration == "canonical"


def test_install_codex_toml_preserves_unrelated_keys_and_user_env(tmp_path):
    target = tmp_path / "home" / ".codex" / "config.toml"
    target.parent.mkdir(parents=True)
    target.write_text(
        'model = "gpt-5"\n'
        '[features]\n'
        'shell_tool = true\n\n'
        '[mcp_servers.other]\n'
        'command = "other-bin"\n\n'
        '[mcp_servers."cymatix-context"]\n'
        'command = "custom-py"\n'
        'args = ["-m", "custom"]\n\n'
        '[mcp_servers."cymatix-context".env]\n'
        'CYMATIX_MCP_URL = "http://127.0.0.1:9999"\n'
        'CYMATIX_USER = "max"\n',
        encoding="utf-8",
    )
    assert _run(tmp_path, "--host", "codex") == output.EXIT_OK
    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5"
    assert parsed["features"] == {"shell_tool": True}
    assert parsed["mcp_servers"]["other"] == {"command": "other-bin"}
    entry = parsed["mcp_servers"]["cymatix-context"]
    assert entry["command"] == "custom-py"
    assert entry["args"] == ["-m", "custom"]
    assert entry["env"]["CYMATIX_USER"] == "max"
    assert entry["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    assert entry["env"]["CYMATIX_MCP_HOST"] == "codex"


def test_install_codex_toml_preserves_unicode_and_windows_paths(tmp_path):
    target = tmp_path / "home" / ".codex" / "config.toml"
    target.parent.mkdir(parents=True)
    target.write_text(
        'model = "gpt-5"\n'
        'note = "Ship fast 🚀"\n'
        '[projects."C:\\\\Users\\\\dev\\\\proj"]\n'
        'trust_level = "trusted"\n',
        encoding="utf-8",
    )
    assert _run(tmp_path, "--host", "codex") == output.EXIT_OK
    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    assert parsed["note"] == "Ship fast 🚀"
    assert parsed["projects"][r"C:\Users\dev\proj"]["trust_level"] == "trusted"
    assert parsed["mcp_servers"]["cymatix-context"]["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"


def test_invalid_codex_toml_is_left_alone(tmp_path):
    target = tmp_path / "home" / ".codex" / "config.toml"
    target.parent.mkdir(parents=True)
    target.write_text("[mcp_servers\nbroken =", encoding="utf-8")
    assert _run(tmp_path, "--host", "codex") == output.EXIT_ERROR
    assert target.read_text(encoding="utf-8") == "[mcp_servers\nbroken ="


def test_claude_desktop_path_per_platform(tmp_path):
    home = tmp_path / "home"
    assert cmd_mcp.target_path(
        "claude-desktop", "user", workspace=tmp_path, home=home,
        platform="win32", appdata=str(tmp_path / "AppData" / "Roaming"),
    ) == tmp_path / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
    assert cmd_mcp.target_path(
        "claude-desktop", "user", workspace=tmp_path, home=home, platform="darwin",
    ) == home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"


def test_list_lanes_prints_mcp_urls(tmp_path, capsys):
    assert cmd_mcp.run(["lanes"]) == output.EXIT_OK
    out = capsys.readouterr().out
    assert "stable" in out and "http://127.0.0.1:11437" in out
    assert "staging" in out and "http://127.0.0.1:11441" in out


# ── MCP proxy sends the admin token ─────────────────────────────────────


def test_mcp_http_sends_bearer_token_when_set(monkeypatch):
    from cymatix_context.mcp import mcp_server

    seen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(req, timeout):
        seen["auth"] = req.get_header("Authorization")
        return _Resp()

    monkeypatch.setattr(mcp_server.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("CYMATIX_ADMIN_TOKEN", "s3cret")
    mcp_server._http("POST", "/ingest", {"content": "x"})
    assert seen["auth"] == "Bearer s3cret"

    monkeypatch.delenv("CYMATIX_ADMIN_TOKEN")
    mcp_server._http("GET", "/health")
    assert seen["auth"] is None


def test_install_sets_codex_enabled_and_antigravity_disabled_false(tmp_path):
    assert _run(tmp_path, "--host", "codex") == output.EXIT_OK
    codex_cfg = tomllib.loads((tmp_path / "home" / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert codex_cfg["mcp_servers"]["cymatix-context"]["enabled"] is True

    assert _run(tmp_path, "--host", "antigravity") == output.EXIT_OK
    ag_cfg = _servers(tmp_path / "home" / ".gemini" / "config" / "mcp_config.json")
    assert ag_cfg["cymatix-context"]["disabled"] is False


@pytest.mark.parametrize("host,expected_rel", [
    ("claude-code", "ws/.claude/skills/cymatix-context/SKILL.md"),
    ("codex", "home/.agents/skills/cymatix-context/SKILL.md"),
    ("gemini-cli", "home/.gemini/skills/cymatix-context/SKILL.md"),
    ("antigravity", "home/.gemini/config/skills/cymatix-context/SKILL.md"),
])
def test_install_with_skill_writes_canonical_skill(tmp_path, host, expected_rel):
    from cymatix_context.integrations.host_profiles import discover_skill, load_canonical_skill_text

    assert _run(tmp_path, "--host", host, "--with-skill") == output.EXIT_OK
    skill_path = tmp_path / expected_rel
    assert skill_path.is_file()
    assert skill_path.read_text(encoding="utf-8") == load_canonical_skill_text()

    report = discover_skill(get_profile(host), workspace=tmp_path / "ws", home=tmp_path / "home")
    assert report.installation == "present"
    assert report.path == skill_path


def test_install_skill_subcommand_dry_run_and_idempotent(tmp_path, capsys):
    rc = cmd_mcp.run([
        "install-skill", "--host", "claude-desktop",
        "--workspace", str(tmp_path / "ws"),
        "--home", str(tmp_path / "home"),
        "--dry-run",
    ])
    assert rc == output.EXIT_OK
    target = tmp_path / "home" / ".claude" / "skills" / "cymatix-context" / "SKILL.md"
    assert not target.exists()

    rc = cmd_mcp.run([
        "install-skill", "--host", "claude-desktop",
        "--workspace", str(tmp_path / "ws"),
        "--home", str(tmp_path / "home"),
    ])
    assert rc == output.EXIT_OK
    assert target.is_file()

    # Re-running is idempotent and creates no backup when unchanged.
    rc = cmd_mcp.run([
        "install-skill", "--host", "claude-desktop",
        "--workspace", str(tmp_path / "ws"),
        "--home", str(tmp_path / "home"),
    ])
    assert rc == output.EXIT_OK
    assert "already up to date" in capsys.readouterr().out
    assert list(target.parent.glob("SKILL.md.bak-*")) == []


def test_install_plugin_antigravity_creates_discoverable_bundle(tmp_path):
    from cymatix_context.integrations.host_profiles import discover_host_config, discover_skill

    rc = cmd_mcp.run([
        "install-plugin", "--host", "antigravity",
        "--workspace", str(tmp_path / "ws"),
        "--home", str(tmp_path / "home"),
    ])
    assert rc == output.EXIT_OK

    plugin_dir = tmp_path / "home" / ".gemini" / "config" / "plugins" / "cymatix-context"
    manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "cymatix-context"
    assert (plugin_dir / "mcp_config.json").is_file()
    assert (plugin_dir / "skills" / "cymatix-context" / "SKILL.md").is_file()

    profile = get_profile("antigravity")
    parsed, _ = discover_host_config(profile, workspace=tmp_path / "ws", home=tmp_path / "home")
    skill = discover_skill(profile, workspace=tmp_path / "ws", home=tmp_path / "home")
    assert parsed.configuration == "canonical"
    assert parsed.activation == "enabled"
    assert skill.installation == "present"


def test_install_t3_code_grok_build_pi_roo_cline_with_skill(tmp_path):
    # T3 Code (JSON user settings + ~/.agents/skills)
    assert _run(tmp_path, "--host", "t3-code", "--with-skill") == output.EXIT_OK
    t3_entry = _servers(tmp_path / "home" / ".t3" / "userdata" / "settings.json")["cymatix-context"]
    assert t3_entry["env"]["CYMATIX_MCP_HOST"] == "t3-code"
    assert (tmp_path / "home" / ".agents" / "skills" / "cymatix-context" / "SKILL.md").is_file()

    # Grok Build (TOML ~/.grok/config.toml + ~/.grok/skills)
    assert _run(tmp_path, "--host", "grok-build", "--with-skill") == output.EXIT_OK
    grok_cfg = tomllib.loads((tmp_path / "home" / ".grok" / "config.toml").read_text(encoding="utf-8"))
    grok_entry = grok_cfg["mcp_servers"]["cymatix-context"]
    assert grok_entry["command"] == "python"
    assert grok_entry["env"]["CYMATIX_MCP_HOST"] == "grok-build"
    assert grok_entry["env"]["CYMATIX_AGENT_KIND"] == "grok"
    assert (tmp_path / "home" / ".grok" / "skills" / "cymatix-context" / "SKILL.md").is_file()

    # Pi Coding Agent (JSON ~/.pi/agent/mcp.json + ~/.agents/skills)
    assert _run(tmp_path, "--host", "pi", "--with-skill") == output.EXIT_OK
    pi_entry = _servers(tmp_path / "home" / ".pi" / "agent" / "mcp.json")["cymatix-context"]
    assert pi_entry["env"]["CYMATIX_MCP_HOST"] == "pi"
    assert (tmp_path / "home" / ".agents" / "skills" / "cymatix-context" / "SKILL.md").is_file()

    # Roo Code (workspace .roo/mcp.json + .roo/skills)
    assert _run(tmp_path, "--host", "roo-code", "--with-skill") == output.EXIT_OK
    roo_entry = _servers(tmp_path / "ws" / ".roo" / "mcp.json")["cymatix-context"]
    assert roo_entry["env"]["CYMATIX_MCP_HOST"] == "roo-code"
    assert (tmp_path / "ws" / ".roo" / "skills" / "cymatix-context" / "SKILL.md").is_file()

    # Cline (user ~/.cline/data/settings/cline_mcp_settings.json, disabled=False)
    assert _run(tmp_path, "--host", "cline", "--with-skill") == output.EXIT_OK
    cline_entry = _servers(
        tmp_path / "home" / ".cline" / "data" / "settings" / "cline_mcp_settings.json"
    )["cymatix-context"]
    assert cline_entry["disabled"] is False
    assert cline_entry["env"]["CYMATIX_MCP_HOST"] == "cline"


def test_install_opencode_uses_nested_mcp_servers_and_command_array(tmp_path):
    assert _run(tmp_path, "--host", "opencode", "--with-skill") == output.EXIT_OK
    target = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    data = json.loads(target.read_text(encoding="utf-8"))
    assert "mcpServers" not in data
    entry = data["mcp"]["servers"]["cymatix-context"]
    assert entry["type"] == "local"
    assert entry["command"] == ["python", "-m", "cymatix_context.mcp_server"]
    assert entry["environment"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    assert entry["environment"]["CYMATIX_MCP_HOST"] == "opencode"


