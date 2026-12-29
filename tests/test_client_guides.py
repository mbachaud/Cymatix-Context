"""The guides for chat programs name settings that this program would write."""
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ROOT / "docs" / "clients"
HOSTS = ("claude-code", "claude-desktop", "codex", "gemini-cli", "antigravity")
OWN = {"<org>", "<party-id>", "<user>", "<agent-handle>"}


def entry(text: str, is_toml: bool) -> dict:
    """The entry of Cymatix in a settings file."""
    servers = tomllib.loads(text)["mcp_servers"] if is_toml else json.loads(text)["mcpServers"]
    return servers["cymatix-context"]


def in_guide(host: str) -> dict:
    text = (GUIDES / f"{host}.md").read_text(encoding="utf-8")
    block = text.split(f"<!-- BEGIN GENERATED MCP: {host} -->")[1].split("<!-- END GENERATED MCP")[0]
    kind, body = re.fullmatch(r"\s*```(json|toml)\n(.*)```\s*", block, re.S).groups()
    return entry(body, kind == "toml")


@pytest.mark.parametrize("host", HOSTS)
def test_the_entry_is_the_one_that_install_writes(host, tmp_path):
    program = os.environ.get("CYMATIX_RS")
    if not program:
        pytest.skip("CYMATIX_RS names no program")
    env = {key: value for key, value in os.environ.items() if not key.startswith("CYMATIX_")}
    env |= {name: str(tmp_path) for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")}
    shown = subprocess.run([program, "mcp", "install", "--host", host, "--dry-run"], cwd=tmp_path, env=env,
                           capture_output=True, text=True, encoding="utf-8", check=True).stdout
    written = entry("\n".join(line for line in shown.splitlines() if not line.startswith("#")), host == "codex")
    guide = in_guide(host)
    assert guide["command"] == "cymatix"
    assert guide["args"] == written["args"]
    # Who is asking is for the reader to fill in; everything else is the same.
    assert {key: value for key, value in guide["env"].items() if value not in OWN} == written["env"]


@pytest.mark.parametrize("path", sorted(GUIDES.glob("*.md")), ids=lambda path: path.stem)
def test_nobodys_own_folders_or_keys(path):
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"[A-Za-z]:\\(Users|Projects)\\(?!<)|/(Users|home)/(?!<)[^/\s]+/", text)
    assert not re.search(r"\b(sk-|ghp_|github_pat_)[A-Za-z0-9_-]{12,}", text)
