"""Desktop plugin installs: no half-written setups, documented paths, no
status regressions, and manifests that follow the package version."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cymatix_context.cli import cmd_mcp, output
from cymatix_context.integrations.host_profiles import discover_profile

ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = (
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    "gemini-extension.json",
)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text("", encoding="utf-8")
    monkeypatch.setenv("CYMATIX_CONFIG", str(cfg))
    # claude-desktop reads %APPDATA% on Windows; keep the real one out of reach.
    monkeypatch.setenv("APPDATA", str(tmp_path / "home" / "AppData" / "Roaming"))


def _run(action, tmp_path, *args):
    return cmd_mcp.run([action, *args, "--workspace", str(tmp_path / "ws"),
                        "--home", str(tmp_path / "home")])


def _written(tmp_path):
    # ~/.cymatix/mcp_targets.json is Cymatix's own note of what it wrote.
    return [p for base in ("ws", "home") for p in (tmp_path / base).rglob("*")
            if p.is_file() and p.parent.name != ".cymatix"]


# -- --with-skill checks the skill path before writing anything ---------------

@pytest.mark.parametrize("host", sorted(
    set(cmd_mcp.supported_hosts()) - set(cmd_mcp.supported_skill_hosts())
))
def test_with_skill_on_a_host_without_one_writes_nothing(tmp_path, host, capsys):
    assert _run("install", tmp_path, "--host", host, "--with-skill") == output.EXIT_BAD_ARGS
    assert "skill" in capsys.readouterr().err
    assert _written(tmp_path) == []


def test_with_skill_on_an_unsupported_scope_writes_nothing(tmp_path):
    rc = _run("install", tmp_path, "--host", "claude-desktop",
              "--scope", "workspace", "--with-skill")
    assert rc == output.EXIT_BAD_ARGS
    assert _written(tmp_path) == []


# -- skill folders the hosts document -----------------------------------------

@pytest.mark.parametrize("host,scope,expected", [
    # docs.cline.bot/customization/skills: .cline/skills, not .agents/skills.
    ("cline", "user", "home/.cline/skills/cymatix-context/SKILL.md"),
    ("cline", "workspace", "ws/.cline/skills/cymatix-context/SKILL.md"),
    # pi docs/skills.md: the shared Agent Skills folders.
    ("pi", "user", "home/.agents/skills/cymatix-context/SKILL.md"),
    ("pi", "workspace", "ws/.agents/skills/cymatix-context/SKILL.md"),
])
def test_skill_goes_where_the_host_reads_it(tmp_path, host, scope, expected):
    assert _run("install-skill", tmp_path, "--host", host, "--scope", scope) == output.EXIT_OK
    assert _written(tmp_path) == [tmp_path / expected]


# -- status auto-detection keeps working --------------------------------------

def test_claude_code_still_wins_when_claude_desktop_is_also_set_up(tmp_path):
    from cymatix_context.integrations.host_profiles import get_profile

    assert _run("install", tmp_path, "--host", "claude-code", "--scope", "user") == output.EXIT_OK
    desktop = tmp_path / "home" / get_profile("claude-desktop").config_candidates[0].relative_path
    desktop.parent.mkdir(parents=True, exist_ok=True)
    desktop.write_text((tmp_path / "home" / ".claude.json").read_text(encoding="utf-8"),
                       encoding="utf-8")

    found = discover_profile(workspace=tmp_path / "ws", home=tmp_path / "home")
    assert found.selection == "claude-code"
    assert found.matches[0].profile_id == "claude-code"

    (tmp_path / "home" / ".claude.json").unlink()
    found = discover_profile(workspace=tmp_path / "ws", home=tmp_path / "home")
    assert found.selection == "claude-desktop"


def test_antigravity_config_and_plugin_together_are_one_host(tmp_path):
    assert _run("install", tmp_path, "--host", "antigravity") == output.EXIT_OK
    assert _run("install-plugin", tmp_path, "--host", "antigravity") == output.EXIT_OK
    found = discover_profile(workspace=tmp_path / "ws", home=tmp_path / "home")
    assert found.selection == "antigravity"


# -- manifests ----------------------------------------------------------------

def test_codex_presentation_uses_the_documented_interface_block():
    plugin = json.loads((ROOT / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    assert "extensions" not in plugin
    assert plugin["interface"]["displayName"] == "Cymatix Context"
    assert plugin["interface"]["defaultPrompt"]


def test_gemini_settings_left_blank_do_not_reach_the_server_as_placeholders():
    # Gemini CLI passes "${NAME}" through unchanged when NAME is unset.
    ext = json.loads((ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
    env = ext["mcpServers"]["cymatix-context"]["env"]
    for setting in ext["settings"]:
        name = setting["envVar"]
        assert env[name].startswith("${" + name + ":-")


def test_blank_mcp_url_means_the_default():
    pytest.importorskip("mcp.server.mcpserver")
    proc = subprocess.run(
        [sys.executable, "-c",
         "from cymatix_context.mcp import mcp_server as m; print(m.CYMATIX_URL)"],
        env={**os.environ, "CYMATIX_MCP_URL": ""}, cwd=str(ROOT),
        capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout.strip() == "http://127.0.0.1:11437", proc.stderr


# -- release.py keeps manifest versions in step -------------------------------

@pytest.fixture(scope="module")
def release():
    spec = importlib.util.spec_from_file_location("release_mod", ROOT / "scripts/release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "repo"
    files = {
        "pyproject.toml": '[project]\nname = "x"\nversion = "0.9.1"\n',
        "cymatix_context/__init__.py": '__version__ = "0.9.1"\n',
        "CHANGELOG.md": "# Changelog\n\n## Unreleased\n\n- **feat:** a thing.\n",
        **{rel: '{\n  "name": "x",\n  "version": "0.9.1",\n  "k": "é"\n}\n' for rel in MANIFESTS},
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(text.encode("utf-8"))
    return root


@pytest.mark.parametrize("args,version", [
    (("pre", "--n", "1"), "0.9.2b1"),
    (("final", "--version", "0.9.2"), "0.9.2"),
])
def test_release_bumps_every_manifest(release, tree, args, version, capsys):
    assert release.main(["--repo-root", str(tree), *args, "--write"]) == 0
    out = capsys.readouterr().out
    git_add = next(line for line in out.splitlines() if "git add" in line)
    for rel in MANIFESTS:
        text = (tree / rel).read_bytes().decode("utf-8")
        assert text == '{\n  "name": "x",\n  "version": "%s",\n  "k": "é"\n}\n' % version
        assert rel in git_add


def test_release_check_reports_a_stale_manifest(release, tree, capsys):
    path = tree / MANIFESTS[0]
    path.write_bytes(path.read_bytes().replace(b"0.9.1", b"0.9.0"))
    assert release.main(["--repo-root", str(tree), "check", "--skip-git"]) == 1
    assert MANIFESTS[0] in capsys.readouterr().out
