"""Unit tests for the Claude Desktop `.mcpb` bundle builder."""
from __future__ import annotations

import json
import zipfile

from scripts import build_mcpb


def test_build_and_validate_mcpb_bundle(tmp_path):
    out = tmp_path / "cymatix-context.mcpb"
    built = build_mcpb.build_mcpb(out, version="0.99.0")
    assert built == out
    assert out.is_file()
    assert build_mcpb.validate_archive(out) == []

    with zipfile.ZipFile(out, "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "server/run_mcp.py" in names
        assert "icon.png" in names
        assert "skills/cymatix-context/SKILL.md" in names
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    assert manifest["manifest_version"] == "0.3"
    assert manifest["name"] == "cymatix-context"
    assert manifest["version"] == "0.99.0"
    assert manifest["icon"] == "icon.png"
    assert manifest["user_config"]["cymatix_admin_token"]["sensitive"] is True
    assert manifest["server"]["mcp_config"]["env"]["CYMATIX_MCP_HOST"] == "claude-desktop"


def test_core_tools_match_mcp_server_surface():
    from cymatix_context.mcp import mcp_server

    manifest_tools = {t["name"] for t in build_mcpb.build_manifest(version="0.13.1")["tools"]}
    assert manifest_tools == mcp_server._MCP_CORE_TOOLS


def test_build_without_icon_omits_icon_field(tmp_path):
    out = tmp_path / "no-icon.mcpb"
    build_mcpb.build_mcpb(out, icon_path=tmp_path / "missing.png")
    assert build_mcpb.validate_archive(out) == []
    with zipfile.ZipFile(out, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert "icon" not in manifest
        assert "icon.png" not in zf.namelist()


def test_validate_manifest_catches_missing_entrypoint_sensitive_and_unsafe_paths():
    manifest = build_mcpb.build_manifest(version="0.13.1", include_icon=False)
    manifest["user_config"]["cymatix_admin_token"]["sensitive"] = False
    errors = build_mcpb.validate_manifest(manifest, archive_members={"manifest.json", "../evil.py"})
    assert any("server.entry_point" in err for err in errors)
    assert any("sensitive=true" in err for err in errors)
    assert any("unsafe archive member path" in err for err in errors)

    bad_user_cfg = build_mcpb.build_manifest(version="0.13.1", include_icon=False)
    bad_user_cfg["user_config"] = None
    assert any("user_config must be an object" in err for err in build_mcpb.validate_manifest(bad_user_cfg))

    missing_tok = build_mcpb.build_manifest(version="0.13.1", include_icon=False)
    del missing_tok["user_config"]["cymatix_admin_token"]
    assert any("cymatix_admin_token" in err for err in build_mcpb.validate_manifest(missing_tok))


def test_run_mcp_shim_cleans_whitespace_and_placeholders(monkeypatch):
    ns: dict = {}
    exec(build_mcpb._RUN_MCP_SHIM, ns)
    monkeypatch.setenv("CYMATIX_MCP_URL", " http://127.0.0.1:11437 ")
    monkeypatch.setenv("CYMATIX_USER", "${user_config.cymatix_user}")
    monkeypatch.setenv("CYMATIX_ADMIN_TOKEN", "   ")
    ns["_clean_env"]()
    import os

    assert os.environ["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    assert "CYMATIX_USER" not in os.environ
    assert "CYMATIX_ADMIN_TOKEN" not in os.environ


def test_cli_main_validate_roundtrip(tmp_path):
    out = tmp_path / "cli.mcpb"
    rc = build_mcpb.main(["--out", str(out), "--validate"])
    assert rc == 0
    assert out.is_file()
