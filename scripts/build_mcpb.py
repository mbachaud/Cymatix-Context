"""Build and validate a Claude Desktop `.mcpb` (MCP Bundle v0.3) extension.

Packs the program, ``manifest.json``, the skill and the icon into a
reproducible ``.mcpb`` ZIP archive for one system. Claude Desktop starts the
program in it, which passes the calls on to a ``cymatix`` server, on this
computer or another. Nothing else has to be installed for that.

Usage:
    python scripts/build_mcpb.py rust/target/release/cymatix --system linux-x64
    python scripts/build_mcpb.py cymatix.exe --system windows-x64 --out dist --validate
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Collection, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ICON_PATH = REPO_ROOT / "assets" / "brand" / "generated" / "icon-512.png"
DEFAULT_SKILL_PATH = REPO_ROOT / "skills" / "cymatix-context" / "SKILL.md"
_SKILL_ARCHIVE_PATH = "skills/cymatix-context/SKILL.md"
_ZIP_DATE_TIME = (2026, 1, 1, 0, 0, 0)
#: What Claude Desktop calls them.
_PLATFORMS = {
    "windows-x64": "win32",
    "macos-arm64": "darwin",
    "macos-x64": "darwin",
    "linux-x64": "linux",
    "linux-arm64": "linux",
}

_CORE_TOOLS_META: List[Dict[str, str]] = [
    {"name": "cymatix_context", "description": "Build a compressed context window for a query."},
    {"name": "cymatix_context_packet", "description": "Build an agent-safe context packet with freshness labels."},
    {"name": "cymatix_ingest", "description": "Add content to the cymatix knowledge store."},
    {"name": "cymatix_health", "description": "Check cymatix server and knowledge store health."},
    {"name": "cymatix_sessions_list", "description": "List active agent and MCP sessions."},
    {"name": "cymatix_announce", "description": "Announce the active client model for a session."},
    {"name": "cymatix_document_get", "description": "Fetch a single stored document by ID."},
    {"name": "cymatix_document_query", "description": "Query relevant compressed context documents."},
    {"name": "cymatix_document_preview", "description": "Preview documents that would be selected for a query."},
    {"name": "cymatix_document_fingerprint", "description": "Inspect the semantic fingerprint of a query."},
]


def read_version(cargo_toml: Path = REPO_ROOT / "rust" / "Cargo.toml") -> str:
    """The version of the program in this tree."""
    found = re.search(r'^version = "([^"]+)"$', cargo_toml.read_text(encoding="utf-8"), re.MULTILINE)
    if not found:
        raise ValueError(f"{cargo_toml} names no version")
    return found.group(1)


def _entry_point(system: str) -> str:
    return "server/cymatix.exe" if system.startswith("windows") else "server/cymatix"


def build_manifest(
    version: str,
    system: str,
    *,
    include_icon: bool = True,
) -> Dict[str, Any]:
    """Build an MCPB v0.3 manifest dictionary for Claude Desktop."""
    manifest: Dict[str, Any] = {
        "manifest_version": "0.3",
        "name": "cymatix-context",
        "display_name": "Cymatix Context",
        "version": version,
        "description": (
            "Deterministic context retrieval and memory compression for local "
            "and team knowledge stores."
        ),
        "author": {
            "name": "Michael Bachaud",
            "url": "https://cymatixcontext.com",
        },
        "repository": {
            "type": "git",
            "url": "https://github.com/mbachaud/Cymatix-Context",
        },
        "homepage": "https://cymatixcontext.com",
        "license": "Apache-2.0",
        "compatibility": {
            "platforms": [_PLATFORMS[system]],
        },
        "user_config": {
            "cymatix_url": {
                "type": "string",
                "title": "Cymatix Server URL",
                "description": "HTTP base URL for your running cymatix-context server.",
                "default": "http://127.0.0.1:11437",
                "required": False,
            },
            "cymatix_user": {
                "type": "string",
                "title": "User Handle",
                "description": "Optional human participant handle for session attribution.",
                "required": False,
            },
            "cymatix_admin_token": {
                "type": "string",
                "title": "Admin Bearer Token",
                "description": "Optional bearer token when cymatix server auth is enabled.",
                "sensitive": True,
                "required": False,
            },
        },
        "server": {
            "type": "binary",
            "entry_point": _entry_point(system),
            "mcp_config": {
                "command": "${__dirname}/" + _entry_point(system),
                "args": ["mcp", "serve"],
                "env": {
                    "CYMATIX_MCP_URL": "${user_config.cymatix_url}",
                    "CYMATIX_MCP_HOST": "claude-desktop",
                    "CYMATIX_AGENT_KIND": "claude-desktop",
                    "CYMATIX_USER": "${user_config.cymatix_user}",
                    "CYMATIX_ADMIN_TOKEN": "${user_config.cymatix_admin_token}",
                },
            },
        },
        "tools": list(_CORE_TOOLS_META),
    }
    if include_icon:
        manifest["icon"] = "icon.png"
    return manifest


def _is_safe_archive_path(member: object) -> bool:
    if not isinstance(member, str) or not member or member.startswith("/") or "\\" in member:
        return False
    return ".." not in member.split("/")


def validate_manifest(
    manifest: Dict[str, Any],
    *,
    archive_members: Optional[Collection[str]] = None,
) -> List[str]:
    """Return a list of validation errors; empty list means valid."""
    errors: List[str] = []
    if manifest.get("manifest_version") != "0.3":
        errors.append(f"manifest_version must be '0.3', got {manifest.get('manifest_version')!r}")
    for key in ("name", "version", "description", "license"):
        val = manifest.get(key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"missing or empty required string field: {key}")
    author = manifest.get("author")
    if not isinstance(author, dict) or not isinstance(author.get("name"), str) or not author["name"].strip():
        errors.append("author.name must be a non-empty string")

    if archive_members is not None:
        unsafe = sorted(m for m in archive_members if not _is_safe_archive_path(m))
        if unsafe:
            errors.append(f"unsafe archive member path(s): {', '.join(unsafe)}")

    server = manifest.get("server")
    if not isinstance(server, dict):
        errors.append("server must be an object")
    else:
        if server.get("type") not in {"python", "node", "binary"}:
            errors.append(f"unsupported server.type: {server.get('type')!r}")
        entry_point = server.get("entry_point")
        if not isinstance(entry_point, str) or not entry_point.strip():
            errors.append("server.entry_point must be a non-empty string")
        elif not _is_safe_archive_path(entry_point):
            errors.append(f"unsafe server.entry_point path: {entry_point!r}")
        elif archive_members is not None and entry_point not in archive_members:
            errors.append(f"server.entry_point {entry_point!r} missing from archive")
        mcp_config = server.get("mcp_config")
        if not isinstance(mcp_config, dict):
            errors.append("server.mcp_config must be an object")
        else:
            if not isinstance(mcp_config.get("command"), str) or not mcp_config["command"].strip():
                errors.append("server.mcp_config.command must be a non-empty string")
            if not isinstance(mcp_config.get("args"), list) or not mcp_config["args"]:
                errors.append("server.mcp_config.args must be a non-empty list")

    user_config = manifest.get("user_config")
    if not isinstance(user_config, dict):
        errors.append("user_config must be an object")
    else:
        token_cfg = user_config.get("cymatix_admin_token")
        if not isinstance(token_cfg, dict) or token_cfg.get("sensitive") is not True:
            errors.append("user_config.cymatix_admin_token must be an object with sensitive=true")

    icon = manifest.get("icon")
    if icon is not None:
        if not _is_safe_archive_path(icon):
            errors.append(f"unsafe icon path: {icon!r}")
        elif archive_members is not None and icon not in archive_members:
            errors.append(f"icon {icon!r} declared in manifest is missing from archive")

    return errors


def _write_zip_bytes(zf: zipfile.ZipFile, arcname: str, data: bytes, mode: int = 0o644) -> None:
    info = zipfile.ZipInfo(filename=arcname, date_time=_ZIP_DATE_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o100000 | mode) << 16
    info.create_system = 3  # wherever it is built, so that the mode counts
    zf.writestr(info, data)


def build_mcpb(
    program: Path,
    system: str,
    out: Path = REPO_ROOT / "dist",
    *,
    icon_path: Optional[Path] = DEFAULT_ICON_PATH,
    skill_path: Optional[Path] = DEFAULT_SKILL_PATH,
    version: Optional[str] = None,
) -> Path:
    """Create the `.mcpb` archive in the folder *out* and return its path."""
    resolved_version = version or read_version()
    dest = out / f"cymatix-context-{resolved_version}-{system}.mcpb"
    dest.parent.mkdir(parents=True, exist_ok=True)

    icon_bytes: Optional[bytes] = None
    if icon_path is not None and icon_path.is_file():
        icon_bytes = icon_path.read_bytes()

    skill_bytes: Optional[bytes] = None
    if skill_path is not None and skill_path.is_file():
        skill_bytes = skill_path.read_bytes()

    manifest = build_manifest(resolved_version, system, include_icon=icon_bytes is not None)
    members = {"manifest.json", manifest["server"]["entry_point"]}
    if icon_bytes is not None:
        members.add("icon.png")
    if skill_bytes is not None:
        members.add(_SKILL_ARCHIVE_PATH)
    errors = validate_manifest(manifest, archive_members=members)
    if errors:
        raise ValueError("Invalid MCPB manifest: " + "; ".join(errors))

    manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        _write_zip_bytes(zf, "manifest.json", manifest_bytes)
        _write_zip_bytes(zf, manifest["server"]["entry_point"], program.read_bytes(), 0o755)
        if icon_bytes is not None:
            _write_zip_bytes(zf, "icon.png", icon_bytes)
        if skill_bytes is not None:
            _write_zip_bytes(zf, _SKILL_ARCHIVE_PATH, skill_bytes)
        for name in ("LICENSE", "THIRD-PARTY-LICENSES.txt"):
            _write_zip_bytes(zf, name, (REPO_ROOT / name).read_bytes())
    return dest


def validate_archive(bundle_path: Path) -> List[str]:
    """Validate an existing `.mcpb` archive and return any error strings."""
    with zipfile.ZipFile(bundle_path, "r") as zf:
        members = set(zf.namelist())
        if "manifest.json" not in members:
            return ["manifest.json missing from archive"]
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    return validate_manifest(manifest, archive_members=members)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a Claude Desktop .mcpb bundle.")
    parser.add_argument("program", type=Path, help="The cymatix to pack.")
    parser.add_argument("--system", required=True, choices=sorted(_PLATFORMS), help="What it was built for.")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "dist", help="Folder for the bundle.")
    parser.add_argument("--icon", type=Path, default=DEFAULT_ICON_PATH, help="Optional PNG icon path.")
    parser.add_argument("--version", default=None, help="Override version string.")
    parser.add_argument("--validate", action="store_true", help="Re-open and validate the built archive.")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    out = build_mcpb(args.program, args.system, args.out, icon_path=args.icon, version=args.version)
    if args.validate:
        errors = validate_archive(out)
        if errors:
            for err in errors:
                sys.stderr.write(f"ERROR: {err}\n")
            return 1
    print(f"Built {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
