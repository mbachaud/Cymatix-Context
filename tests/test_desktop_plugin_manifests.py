"""Contract tests for Anthropic, OpenAI, and Google native plugin/extension manifests."""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _project_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["version"]


def test_claude_code_plugin_and_marketplace_manifests():
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    marketplace = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))

    assert plugin["name"] == "cymatix-context"
    assert plugin["version"] == _project_version()
    assert plugin["skills"] == "./skills/"
    entry = plugin["mcpServers"]["cymatix-context"]
    assert entry["command"] == "python"
    assert entry["args"] == ["-m", "cymatix_context.mcp_server"]
    assert entry["env"]["CYMATIX_MCP_HOST"] == "claude-code"

    assert any(p["name"] == "cymatix-context" for p in marketplace["plugins"])


def test_openai_codex_plugin_manifest_and_mcp_target():
    plugin = json.loads((ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert plugin["name"] == "cymatix-context"
    assert plugin["version"] == _project_version()
    assert plugin["skills"] == "./skills/"

    mcp_rel = plugin["mcpServers"]
    mcp_path = (ROOT / mcp_rel).resolve()
    assert mcp_path.is_file()
    mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
    entry = mcp["mcpServers"]["cymatix-context"]
    assert entry["type"] == "stdio"
    assert entry["command"] == "python"
    assert entry["args"] == ["-m", "cymatix_context.mcp_server"]
    assert entry["env"]["CYMATIX_MCP_HOST"] == "codex"


def test_google_gemini_cli_extension_manifest():
    ext = json.loads((ROOT / "gemini-extension.json").read_text(encoding="utf-8"))
    assert ext["name"] == "cymatix-context"
    assert ext["version"] == _project_version()
    assert (ROOT / ext["contextFileName"]).is_file()
    entry = ext["mcpServers"]["cymatix-context"]
    assert entry["command"] == "python"
    assert entry["args"] == ["-m", "cymatix_context.mcp_server"]
    assert entry["env"]["CYMATIX_MCP_HOST"] == "gemini-cli"
    assert entry["env"]["CYMATIX_AGENT_KIND"] == "gemini"
    token_setting = next(s for s in ext["settings"] if s["envVar"] == "CYMATIX_ADMIN_TOKEN")
    assert token_setting["sensitive"] is True


def test_google_antigravity_plugin_bundle():
    plugin_dir = ROOT / "deploy" / "antigravity-plugin"
    plugin = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    mcp = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))

    assert plugin["name"] == "cymatix-context"
    assert plugin["description"]
    assert 1 <= len(plugin["suggestedPrompts"]) <= 3
    entry = mcp["mcpServers"]["cymatix-context"]
    assert entry["disabled"] is False
    assert entry["command"] == "python"
    assert entry["args"] == ["-m", "cymatix_context.mcp_server"]
    assert entry["env"]["CYMATIX_MCP_HOST"] == "antigravity"
    assert entry["env"]["CYMATIX_AGENT_KIND"] == "gemini"


def test_perplexity_desktop_connector_template():
    connector = json.loads(
        (ROOT / "deploy" / "perplexity" / "connector.json").read_text(encoding="utf-8")
    )
    assert connector["command"] == "python"
    assert connector["args"] == ["-m", "cymatix_context.mcp_server"]
    assert connector["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    assert connector["env"]["CYMATIX_MCP_HOST"] == "perplexity"
    assert connector["env"]["CYMATIX_AGENT_KIND"] == "perplexity"

