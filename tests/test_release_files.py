"""What a release is made of: one version, wheels, bundles, and what chat programs start."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import tomllib
import zipfile
from pathlib import Path

import pytest

from scripts import build_mcpb, rust_release

ROOT = Path(__file__).resolve().parents[1]
BINARY = os.environ.get("CYMATIX_RS")
VERSIONED = (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "gemini-extension.json")
# What starts the tools, and the name of the chat program in it.
STARTS = {".claude-plugin/plugin.json": "claude-code", "gemini-extension.json": "gemini-cli", "deploy/codex/mcp.json": "codex",
          "deploy/antigravity-plugin/mcp_config.json": "antigravity", "deploy/perplexity/connector.json": "perplexity"}


def _json(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def _entry(name: str) -> dict:
    settings = _json(name)
    return settings["mcpServers"]["cymatix-context"] if "mcpServers" in settings else settings


# -- one version ---------------------------------------------------------------

def test_one_version_everywhere():
    spec = importlib.util.spec_from_file_location("release_script", ROOT / "scripts/release.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    version = build_mcpb.read_version()
    release.parse_version(version)
    assert release.read_lock_version((ROOT / "rust/Cargo.lock").read_text(encoding="utf-8")) == version
    for name in VERSIONED:
        assert _json(name)["version"] == version, name


@pytest.mark.skipif(not BINARY, reason="CYMATIX_RS names no program")
def test_the_program_says_it_too():
    said = subprocess.run([BINARY, "--version"], capture_output=True, text=True, timeout=60).stdout.split()
    assert said == ["cymatix", build_mcpb.read_version()]


# -- what chat programs start --------------------------------------------------

@pytest.mark.parametrize("name, host", STARTS.items())
def test_chat_programs_start_the_program(name, host):
    entry = _entry(name)
    assert (entry["command"], entry["args"]) == ("cymatix", ["mcp", "serve"])
    assert entry["env"]["CYMATIX_MCP_HOST"] == host
    assert "http://127.0.0.1:11437" in entry["env"]["CYMATIX_MCP_URL"]


def test_plugins_point_at_what_is_there():
    claude, codex, gemini = (_json(name) for name in VERSIONED)
    assert {claude["name"], codex["name"], gemini["name"], _json("deploy/antigravity-plugin/plugin.json")["name"]} == {"cymatix-context"}
    assert claude["skills"] == codex["skills"] == "./skills/"
    assert codex["mcpServers"] == "./deploy/codex/mcp.json"
    assert codex["interface"]["displayName"] == "Cymatix Context" and codex["interface"]["defaultPrompt"]
    assert (ROOT / gemini["contextFileName"]).is_file()
    assert any(plugin["name"] == "cymatix-context" for plugin in _json(".claude-plugin/marketplace.json")["plugins"])


def test_gemini_settings_left_blank_are_empty():
    # Gemini CLI passes "${NAME}" on as it is when NAME is not set.
    extension = _json("gemini-extension.json")
    env = _entry("gemini-extension.json")["env"]
    assert all(env[one["envVar"]].startswith("${" + one["envVar"] + ":-") for one in extension["settings"])
    assert next(one for one in extension["settings"] if one["envVar"] == "CYMATIX_ADMIN_TOKEN")["sensitive"] is True


# -- bundles for Claude Desktop ------------------------------------------------

@pytest.fixture
def program(tmp_path) -> Path:
    path = tmp_path / "program"
    path.write_bytes(b"the program")
    return path


@pytest.mark.parametrize("system, file, platform", [
    ("linux-x64", "server/cymatix", "linux"), ("macos-arm64", "server/cymatix", "darwin"), ("windows-x64", "server/cymatix.exe", "win32")])
def test_a_bundle_holds_the_program(tmp_path, program, system, file, platform):
    made = build_mcpb.build_mcpb(program, system, tmp_path, version="0.99.0")
    assert made.name == f"cymatix-context-0.99.0-{system}.mcpb"
    assert build_mcpb.validate_archive(made) == []
    with zipfile.ZipFile(made) as zipped:
        assert set(zipped.namelist()) == {"manifest.json", file, "icon.png", "skills/cymatix-context/SKILL.md", *rust_release.LICENSES}
        assert zipped.read(file) == b"the program"
        assert zipped.getinfo(file).external_attr >> 16 & 0o111
        manifest = json.loads(zipped.read("manifest.json"))
    assert manifest["version"] == "0.99.0" and manifest["icon"] == "icon.png"
    assert manifest["compatibility"]["platforms"] == [platform]
    server = manifest["server"]
    assert (server["type"], server["entry_point"]) == ("binary", file)
    assert server["mcp_config"]["command"] == "${__dirname}/" + file and server["mcp_config"]["args"] == ["mcp", "serve"]
    assert server["mcp_config"]["env"]["CYMATIX_MCP_HOST"] == "claude-desktop"
    assert manifest["user_config"]["cymatix_admin_token"]["sensitive"] is True


def test_a_bundle_without_an_icon_does_not_name_one(tmp_path, program):
    made = build_mcpb.build_mcpb(program, "linux-x64", tmp_path, icon_path=tmp_path / "missing.png")
    assert build_mcpb.validate_archive(made) == []
    with zipfile.ZipFile(made) as zipped:
        assert "icon" not in json.loads(zipped.read("manifest.json")) and "icon.png" not in zipped.namelist()


def test_a_bad_manifest_is_refused():
    def problems(change, **more):
        manifest = build_mcpb.build_manifest("0.13.1", "linux-x64", include_icon=False)
        change(manifest)
        return " ".join(build_mcpb.validate_manifest(manifest, **more))

    said = problems(lambda m: m["user_config"]["cymatix_admin_token"].update(sensitive=False), archive_members={"manifest.json", "../evil"})
    assert "server.entry_point" in said and "sensitive=true" in said and "unsafe archive member path" in said
    assert "user_config must be an object" in problems(lambda m: m.update(user_config=None))
    assert "cymatix_admin_token" in problems(lambda m: m["user_config"].pop("cymatix_admin_token"))


@pytest.mark.skipif(not BINARY, reason="CYMATIX_RS names no program")
def test_a_bundle_names_the_tools_of_the_program(tmp_path):
    """As Claude Desktop starts it, with the settings left blank."""
    manifest = build_mcpb.build_manifest(build_mcpb.read_version(), "linux-x64")
    start = manifest["server"]["mcp_config"]
    env = {key: value for key, value in os.environ.items() if not key.startswith("CYMATIX_")} | start["env"]
    asked = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    done = subprocess.run([BINARY, *start["args"]], input="".join(json.dumps(one) + "\n" for one in asked), env=env, cwd=tmp_path,
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    answers = {one.get("id"): one for one in map(json.loads, done.stdout.splitlines())}
    assert {tool["name"] for tool in answers[2]["result"]["tools"]} == {tool["name"] for tool in manifest["tools"]}, done.stderr


def test_the_licenses_of_all_libraries_go_along():
    """If not: python scripts/third_party_licenses.py"""
    locked = tomllib.loads((ROOT / "rust/Cargo.lock").read_text(encoding="utf-8"))["package"]
    listed = (ROOT / "THIRD-PARTY-LICENSES.txt").read_text(encoding="utf-8").split("\n" + "=" * 80, 1)[0]
    named = set(re.findall(r"(?m)^(\S+ \d\S*): ", listed))
    assert named == {f"{one['name']} {one['version']}" for one in locked if "source" in one}


# -- wheels, and the way to PyPI -----------------------------------------------

def test_a_wheel_says_what_it_is(tmp_path, program):
    made = rust_release.wheel(program, "1.2.3-b4", "macos-arm64", tmp_path)
    assert made.name == "cymatix_context-1.2.3b4-py3-none-macosx_11_0_arm64.whl"
    with zipfile.ZipFile(made) as zipped:
        about = "cymatix_context-1.2.3b4.dist-info"
        assert set(zipped.namelist()) == {"cymatix_context-1.2.3b4.data/scripts/cymatix",
                                          *(f"{about}/{name}" for name in ("METADATA", "WHEEL", "licenses/LICENSE", "licenses/THIRD-PARTY-LICENSES.txt", "RECORD"))}
        text = zipped.read(f"{about}/METADATA").decode()
    assert "\nVersion: 1.2.3b4\n" in text and text.endswith((ROOT / "README.md").read_text(encoding="utf-8"))
    assert "Requires-Dist" not in text


def test_only_the_signed_wheels_go_to_pypi(tmp_path, program, monkeypatch):
    private, public = rust_release.keypair()
    monkeypatch.setenv(rust_release.KEY, private)
    for system in rust_release.SYSTEMS:
        rust_release.archive(program, "1.2.3", system, tmp_path)
        rust_release.wheel(program, "1.2.3", system, tmp_path)
    rust_release.manifest(tmp_path, "1.2.3")
    wheels = rust_release.check(tmp_path, "1.2.3", public)
    assert len(wheels) == 5

    for args, why in (((tmp_path, "1.2.4", public), "not 1.2.4"), ((tmp_path, "1.2.3", rust_release.keypair()[1]), "signature")):
        with pytest.raises(SystemExit, match=why):
            rust_release.check(*args)
    changed = tmp_path / wheels[0]
    good = changed.read_bytes()
    changed.write_bytes(good + b"x")
    with pytest.raises(SystemExit, match="not those"):
        rust_release.check(tmp_path, "1.2.3", public)
    changed.unlink()
    with pytest.raises(SystemExit, match="not those"):
        rust_release.check(tmp_path, "1.2.3", public)
