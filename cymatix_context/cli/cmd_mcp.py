"""`cymatix mcp lanes|install|install-skill|install-plugin|remove|serve` — wire chat hosts to Cymatix.

Each lane (see ``cymatix_context/lanes.py``) is its own server on its own
port, and a chat picks one through its MCP entry's ``CYMATIX_MCP_URL``.
``install`` writes that entry:

- the primary lane as the canonical ``cymatix-context`` entry that
  ``cymatix-status`` validates;
- any other lane as ``cymatix-context-<lane>`` beside it, so one host can
  reach several lanes as separate MCP servers.

An existing entry keeps its command, args and any env keys the user added
(identity fields such as ``CYMATIX_USER``); only the URL and host tags are
rewritten. The target file is backed up before every write and replaced
atomically. Supports JSON (``mcpServers`` / VS Code ``servers``) and Codex TOML
(``mcp_servers``).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import tempfile
import tomllib
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import output
from .dispatcher import invoked_prog

_SERVER_NAME = "cymatix-context"
_COMMAND = "python"
_ARGS = ["-m", "cymatix_context.mcp_server"]
_TOML_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")

# host -> {scope: path relative to that scope's root}. claude-desktop has no
# workspace scope; its user path is platform-specific (see target_path).
_TARGETS: Dict[str, Dict[str, str]] = {
    "claude-code": {"workspace": ".mcp.json", "user": ".claude.json"},
    "cursor": {"workspace": ".cursor/mcp.json", "user": ".cursor/mcp.json"},
    "gemini-cli": {"workspace": ".gemini/settings.json", "user": ".gemini/settings.json"},
    "claude-desktop": {},
    "antigravity": {
        "workspace": ".agents/mcp_config.json",
        "user": ".gemini/config/mcp_config.json",
    },
    "codex": {"workspace": ".codex/config.toml", "user": ".codex/config.toml"},
    "vscode": {"workspace": ".vscode/mcp.json"},
    "windsurf": {"user": ".codeium/windsurf/mcp_config.json"},
    "qwen-code": {"workspace": ".qwen/settings.json", "user": ".qwen/settings.json"},
    "kimi-code": {"user": ".kimi/mcp.json"},
    "t3-code": {"user": ".t3/userdata/settings.json"},
    "grok-build": {"workspace": ".grok/config.toml", "user": ".grok/config.toml"},
    "pi": {"workspace": ".pi/mcp.json", "user": ".pi/agent/mcp.json"},
    "opencode": {"workspace": "opencode.json", "user": ".config/opencode/opencode.json"},
    "roo-code": {"workspace": ".roo/mcp.json"},
    "cline": {"user": ".cline/data/settings/cline_mcp_settings.json"},
}
_DEFAULT_SCOPE = {
    "claude-desktop": "user",
    "gemini-cli": "user",
    "antigravity": "user",
    "codex": "user",
    "windsurf": "user",
    "qwen-code": "user",
    "kimi-code": "user",
    "t3-code": "user",
    "grok-build": "user",
    "pi": "user",
    "opencode": "user",
    "cline": "user",
}
_HOST_FORMAT: Dict[str, str] = {"codex": "toml", "grok-build": "toml"}
_CONTAINER_KEY: Dict[str, str] = {
    "codex": "mcp_servers",
    "grok-build": "mcp_servers",
    "vscode": "servers",
}
_ENTRY_TYPE: Dict[str, str] = {"vscode": "stdio"}
_AGENT_KIND: Dict[str, str] = {
    "antigravity": "gemini",
    "gemini-cli": "gemini",
    "grok-build": "grok",
}

# host -> {scope: relative path for SKILL.md}
_SKILL_TARGETS: Dict[str, Dict[str, str]] = {
    "claude-code": {
        "workspace": ".claude/skills/cymatix-context/SKILL.md",
        "user": ".claude/skills/cymatix-context/SKILL.md",
    },
    "claude-desktop": {
        "user": ".claude/skills/cymatix-context/SKILL.md",
    },
    "codex": {
        "workspace": ".agents/skills/cymatix-context/SKILL.md",
        "user": ".agents/skills/cymatix-context/SKILL.md",
    },
    "gemini-cli": {
        "workspace": ".agents/skills/cymatix-context/SKILL.md",
        "user": ".gemini/skills/cymatix-context/SKILL.md",
    },
    "antigravity": {
        "workspace": ".agents/skills/cymatix-context/SKILL.md",
        "user": ".gemini/config/skills/cymatix-context/SKILL.md",
    },
    "cursor": {
        "workspace": ".cursor/skills/cymatix-context/SKILL.md",
        "user": ".cursor/skills/cymatix-context/SKILL.md",
    },
    "t3-code": {
        "workspace": ".agents/skills/cymatix-context/SKILL.md",
        "user": ".agents/skills/cymatix-context/SKILL.md",
    },
    "grok-build": {
        "workspace": ".grok/skills/cymatix-context/SKILL.md",
        "user": ".grok/skills/cymatix-context/SKILL.md",
    },
    "pi": {
        "workspace": ".agents/skills/cymatix-context/SKILL.md",
        "user": ".agents/skills/cymatix-context/SKILL.md",
    },
    "opencode": {
        "workspace": ".agents/skills/cymatix-context/SKILL.md",
        "user": ".agents/skills/cymatix-context/SKILL.md",
    },
    "roo-code": {
        "workspace": ".roo/skills/cymatix-context/SKILL.md",
        "user": ".roo/skills/cymatix-context/SKILL.md",
    },
    "cline": {
        "workspace": ".cline/skills/cymatix-context/SKILL.md",
        "user": ".cline/skills/cymatix-context/SKILL.md",
    },
}

# host -> {scope: relative directory for a self-contained native plugin bundle}
_PLUGIN_TARGETS: Dict[str, Dict[str, str]] = {
    "antigravity": {
        "workspace": ".agents/plugins/cymatix-context",
        "user": ".gemini/config/plugins/cymatix-context",
    },
}
_PLUGIN_DEFAULT_SCOPE: Dict[str, str] = {
    "antigravity": "user",
}


def supported_hosts() -> list:
    """Host ids ``install`` accepts: the one list the desktop rail offers."""
    return sorted(_TARGETS)


def supported_skill_hosts() -> list:
    """Host ids ``install-skill`` and ``--with-skill`` accept."""
    return sorted(_SKILL_TARGETS)


def supported_plugin_hosts() -> list:
    """Host ids ``install-plugin`` accepts."""
    return sorted(_PLUGIN_TARGETS)


def skill_target_path(
    host: str,
    scope: str,
    *,
    workspace: Path,
    home: Path,
) -> Path:
    """The native SKILL.md destination for *host* at *scope*."""
    scopes = _SKILL_TARGETS.get(host)
    if not scopes:
        raise ValueError(f"{host} has no native skill install path")
    rel = scopes.get(scope)
    if rel is None:
        raise ValueError(f"{host} has no {scope} skill install path")
    return (workspace if scope == "workspace" else home) / rel


def plugin_target_dir(
    host: str,
    scope: str,
    *,
    workspace: Path,
    home: Path,
) -> Path:
    """The native plugin directory for *host* at *scope*."""
    scopes = _PLUGIN_TARGETS.get(host)
    if not scopes:
        raise ValueError(f"{host} has no native plugin install path")
    rel = scopes.get(scope)
    if rel is None:
        raise ValueError(f"{host} has no {scope} plugin install path")
    return (workspace if scope == "workspace" else home) / rel


def target_path(
    host: str,
    scope: str,
    *,
    workspace: Path,
    home: Path,
    platform: str = sys.platform,
    appdata: Optional[str] = None,
) -> Path:
    """The MCP config file ``install`` writes for *host* at *scope*."""
    if host == "claude-desktop":
        if platform == "win32":
            base = Path(appdata or os.environ.get("APPDATA") or home / "AppData" / "Roaming")
            return base / "Claude" / "claude_desktop_config.json"
        if platform == "darwin":
            return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    rel = _TARGETS[host].get(scope)
    if rel is None:
        raise ValueError(f"{host} has no {scope} MCP config")
    return (workspace if scope == "workspace" else home) / rel


def container_path(host: str) -> Tuple[str, ...]:
    """Keys leading to the server table in *host*'s config file."""
    if host == "opencode":
        return ("mcp", "servers")
    return (_CONTAINER_KEY.get(host, "mcpServers"),)


def entry_name(lane: str) -> str:
    from ..lanes import PRIMARY_LANE
    return _SERVER_NAME if lane == PRIMARY_LANE else f"{_SERVER_NAME}-{lane}"


def _lanes():
    from ..config import load_config
    from ..lanes import resolve_lanes
    cfg = load_config()
    return cfg, resolve_lanes(cfg)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{invoked_prog()} mcp",
        description="Point a chat host's MCP config at a Cymatix lane.",
    )
    sub = parser.add_subparsers(dest="action", metavar="<action>")
    sub.add_parser("lanes", help="List lanes and the CYMATIX_MCP_URL for each.")
    inst = sub.add_parser("install", help="Write or update a host's MCP entry for a lane.")
    inst.add_argument("--host", required=True, choices=sorted(_TARGETS),
                      help="Chat host whose MCP config to write.")
    inst.add_argument("--lane", default="stable",
                      help="Lane to point at (default: stable). See `mcp lanes`.")
    inst.add_argument("--scope", choices=("workspace", "user"), default=None,
                      help="Project-level or user-level config (default depends on host).")
    inst.add_argument("--workspace", default=None,
                      help="Project root for workspace scope (default: cwd).")
    inst.add_argument("--home", default=None, help=argparse.SUPPRESS)
    inst.add_argument("--server-command", default=None,
                      help="Command that starts the MCP server (default: python, "
                           "the canonical entry). The desktop app passes its bundled "
                           "engine here so chats work without a Python install.")
    inst.add_argument("--server-arg", action="append", default=None,
                      help="Argument for --server-command (repeatable).")
    inst.add_argument("--with-skill", action="store_true",
                      help="Also install the canonical cymatix-context SKILL.md for this host.")
    inst.add_argument("--dry-run", action="store_true",
                      help="Print the entry and target file without writing.")
    inst_skill = sub.add_parser(
        "install-skill",
        help="Install the canonical cymatix-context SKILL.md into a host's skill directory.",
    )
    inst_skill.add_argument("--host", required=True, choices=sorted(_SKILL_TARGETS),
                            help="Chat host whose skill directory to write.")
    inst_skill.add_argument("--scope", choices=("workspace", "user"), default=None,
                            help="Project-level or user-level skill directory (default depends on host).")
    inst_skill.add_argument("--workspace", default=None,
                            help="Project root for workspace scope (default: cwd).")
    inst_skill.add_argument("--home", default=None, help=argparse.SUPPRESS)
    inst_skill.add_argument("--dry-run", action="store_true",
                            help="Print the target skill path without writing.")
    inst_plugin = sub.add_parser(
        "install-plugin",
        help="Install a self-contained native plugin bundle (MCP + skill + manifest).",
    )
    inst_plugin.add_argument("--host", required=True, choices=sorted(_PLUGIN_TARGETS),
                             help="Chat host whose plugin directory to write.")
    inst_plugin.add_argument("--lane", default="stable",
                             help="Lane to point the plugin MCP entry at (default: stable).")
    inst_plugin.add_argument("--scope", choices=("workspace", "user"), default=None,
                             help="Project-level or user-level plugin directory (default depends on host).")
    inst_plugin.add_argument("--workspace", default=None,
                             help="Project root for workspace scope (default: cwd).")
    inst_plugin.add_argument("--home", default=None, help=argparse.SUPPRESS)
    inst_plugin.add_argument("--server-command", default=None,
                             help="Command that starts the MCP server (default: python).")
    inst_plugin.add_argument("--server-arg", action="append", default=None,
                             help="Argument for --server-command (repeatable).")
    inst_plugin.add_argument("--dry-run", action="store_true",
                             help="Print the plugin files without writing.")
    rem = sub.add_parser("remove", help="Remove Cymatix entries from a host's MCP config.")
    which = rem.add_mutually_exclusive_group(required=True)
    which.add_argument("--host", choices=sorted(_TARGETS), help="Chat host to clean.")
    which.add_argument("--all", action="store_true", help="Clean every supported chat host.")
    rem.add_argument("--lane", default=None,
                     help="Remove only this lane's entry (default: every Cymatix entry).")
    rem.add_argument("--scope", choices=("workspace", "user"), default=None,
                     help="Project-level or user-level config (default: both).")
    rem.add_argument("--workspace", default=None,
                     help="Project root for workspace scope (default: cwd).")
    rem.add_argument("--home", default=None, help=argparse.SUPPRESS)
    rem.add_argument("--dry-run", action="store_true",
                     help="Print what would be removed without writing.")
    serve = sub.add_parser("serve", help="Serve the MCP tools over loopback streamable HTTP.")
    serve.add_argument("--http", action="store_true",
                       help="Use the HTTP transport (required; stdio is the default `mcp_server`).")
    serve.add_argument("--port", type=int, default=11441, help="Port (default: 11441).")
    serve.add_argument("--host", default="127.0.0.1",
                       help="Bind address; only 127.0.0.1 is supported.")
    serve.add_argument("--lane", default="stable",
                       help="Lane whose server the tools proxy to (default: stable).")
    serve.add_argument("--profile", choices=("lean", "full", "remote-read"), default="lean",
                       help="Tool surface (default: lean; remote-read is retrieval only).")
    return parser


def _cmd_serve(args: argparse.Namespace) -> int:
    if args.host != "127.0.0.1":
        output.eprint("non-loopback MCP HTTP binds are not supported")
        return output.EXIT_BAD_ARGS
    if not args.http:
        output.eprint("mcp serve requires --http")
        return output.EXIT_BAD_ARGS
    _cfg, lanes = _lanes()
    by_name = {lane.name: lane for lane in lanes}
    lane = by_name.get(args.lane)
    if lane is None:
        output.eprint(f"no lane named {args.lane!r}; known lanes: {', '.join(by_name)}")
        return output.EXIT_BAD_ARGS
    if args.profile == "full":
        # The full surface must be requested before the server module prunes
        # its tools at import.
        os.environ["CYMATIX_MCP_FULL"] = "1"
    from ..mcp import mcp_server
    try:
        mcp_server.serve_http(
            args.port, args.profile, host=args.host,
            upstream_url=f"http://127.0.0.1:{lane.port}",
        )
    except KeyboardInterrupt:
        pass
    return output.EXIT_OK


def _cmd_lanes() -> int:
    _cfg, lanes = _lanes()
    for lane in lanes:
        print(f"{lane.name:<12} {lane.role:<8} http://127.0.0.1:{lane.port:<6} "
              f"{entry_name(lane.name):<28} {lane.genome_path}")
    return output.EXIT_OK


def _updated_entry(
    existing: object,
    url: str,
    host: str,
    command: Optional[str] = None,
    command_args: Optional[list] = None,
) -> Dict[str, object]:
    entry: Dict[str, object] = dict(existing) if isinstance(existing, dict) else {}
    if host == "opencode":
        # OpenCode V2 schema: mcp.servers.<name> uses type="local",
        # command=[exe, *args], and environment={...}.
        entry["type"] = "local"
        if command:
            entry["command"] = [command, *list(command_args or [])]
        else:
            entry.setdefault("command", [_COMMAND, *_ARGS])
        env = entry.get("environment")
        env = dict(env) if isinstance(env, dict) else {}
        env["CYMATIX_MCP_URL"] = url
        env["CYMATIX_MCP_HOST"] = host
        env.setdefault("CYMATIX_AGENT_KIND", _AGENT_KIND.get(host, host))
        entry["environment"] = env
        return entry
    entry_type = _ENTRY_TYPE.get(host)
    if entry_type:
        entry["type"] = entry_type
    if command:
        # Explicit server command (the desktop app's bundled engine) wins.
        entry["command"] = command
        entry["args"] = list(command_args or [])
    else:
        entry.setdefault("command", _COMMAND)
        entry.setdefault("args", list(_ARGS))
    if host == "codex":
        entry.setdefault("enabled", True)
    elif host in {"antigravity", "cline"}:
        entry.setdefault("disabled", False)
    env = entry.get("env")
    env = dict(env) if isinstance(env, dict) else {}
    env["CYMATIX_MCP_URL"] = url
    env["CYMATIX_MCP_HOST"] = host
    env.setdefault("CYMATIX_AGENT_KIND", _AGENT_KIND.get(host, host))
    entry["env"] = env
    return entry


def _toml_key(key: str) -> str:
    return key if _TOML_BARE_KEY.match(key) else json.dumps(key, ensure_ascii=False)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        pairs = ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + pairs + " }" if pairs else "{}"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}")


def _is_aot(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(x, dict) for x in value)


def _emit_toml_table(
    table: Dict[str, Any],
    prefix: Tuple[str, ...],
    lines: List[str],
    *,
    emit_header: bool = True,
) -> None:
    scalars = []
    subtables = []
    aots = []
    for k, v in table.items():
        key = str(k)
        if isinstance(v, dict):
            subtables.append((key, v))
        elif _is_aot(v):
            aots.append((key, v))
        else:
            scalars.append((key, v))

    if emit_header and prefix and (scalars or (not subtables and not aots)):
        if lines:
            lines.append("")
        lines.append("[" + ".".join(_toml_key(part) for part in prefix) + "]")
    for k, v in scalars:
        lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
    for k, sub in subtables:
        _emit_toml_table(sub, (*prefix, k), lines)
    for k, items in aots:
        hdr = "[[" + ".".join(_toml_key(part) for part in (*prefix, k)) + "]]"
        for item in items:
            if lines:
                lines.append("")
            lines.append(hdr)
            _emit_toml_table(item, (*prefix, k), lines, emit_header=False)


def _dump_toml(data: Dict[str, Any]) -> str:
    lines: List[str] = []
    _emit_toml_table(data, (), lines)
    return ("\n".join(lines) + "\n") if lines else ""


def _serialize_config(data: Dict[str, Any], fmt: str) -> str:
    if fmt == "toml":
        return _dump_toml(data)
    return json.dumps(data, indent=2) + "\n"


def _load_existing(path: Path, fmt: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not path.exists():
        return {}, None
    try:
        raw = path.read_text(encoding="utf-8")
        if fmt == "toml":
            parsed = tomllib.loads(raw)
        else:
            parsed = json.loads(raw or "{}")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        label = "TOML" if fmt == "toml" else "JSON"
        return None, f"{path} is not readable {label} ({exc}); not modifying it"
    if not isinstance(parsed, dict):
        label = "TOML table" if fmt == "toml" else "JSON object"
        return None, f"{path} is not a {label}; not modifying it"
    return parsed, None


def _write_atomic(path: Path, content: str, newline: Optional[str] = None) -> Optional[Path]:
    """Back up *path* (if present), then replace it atomically. Returns the
    backup path. ``newline=""`` writes *content*'s own line endings. A linked
    file stays linked, and a file keeps who may read it."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if path.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        shutil.copy2(path, backup)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(content)
        if backup is not None:
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return backup


def _leads_out(path: Path, scope: str, workspace: Path) -> Optional[str]:
    """Why *path* must not be written, if it must not. A project may be
    somebody else's, and a link in it could have any file overwritten."""
    if scope != "workspace":
        return None
    real, root = Path(os.path.realpath(path)), Path(os.path.realpath(workspace))
    if real.is_relative_to(root):
        return None
    return f"{path} leads out of the project, to {real}; not writing there"


def _record(home: Path, kind: str, host: str, path: Path) -> None:
    """Note what we wrote so ``cymatix uninstall`` can find it. An install
    that worked never fails over this."""
    from ..lifecycle import mcp_entries

    write = {
        "config": mcp_entries.record_target,
        "skill": mcp_entries.record_skill,
        "plugin": mcp_entries.record_plugin,
    }[kind]
    try:
        write(home / ".cymatix", host, path)
    except OSError as exc:
        output.eprint(f"could not record {path} for a later uninstall: {exc}")


def _install_skill_for_host(
    host: str,
    scope: str,
    *,
    workspace: Path,
    home: Path,
    dry_run: bool,
) -> int:
    from ..integrations.host_profiles import load_canonical_skill_text

    try:
        dest = skill_target_path(host, scope, workspace=workspace, home=home)
    except ValueError as exc:
        output.eprint(str(exc))
        return output.EXIT_BAD_ARGS
    problem = _leads_out(dest, scope, workspace)
    if problem:
        output.eprint(problem)
        return output.EXIT_ERROR

    try:
        skill_text = load_canonical_skill_text()
    except OSError as exc:
        output.eprint(f"could not read canonical SKILL.md: {exc}")
        return output.EXIT_ERROR

    if dry_run:
        print(f"# would write skill to {dest}")
        return output.EXIT_OK

    if dest.is_file() and dest.read_text(encoding="utf-8") == skill_text:
        print(f"skill already up to date at {dest}")
        return output.EXIT_OK

    try:
        backup = _write_atomic(dest, skill_text)
    except OSError as exc:
        output.eprint(f"could not write {dest}: {exc}")
        return output.EXIT_ERROR
    _record(home, "skill", host, dest)
    print(f"cymatix-context skill written to {dest}")
    if backup is not None:
        print(f"previous skill backed up to {backup}")
    return output.EXIT_OK


def _cmd_install_skill(args: argparse.Namespace) -> int:
    scope = args.scope or _DEFAULT_SCOPE.get(args.host, "workspace")
    return _install_skill_for_host(
        args.host,
        scope,
        workspace=Path(args.workspace or os.getcwd()),
        home=Path(args.home) if args.home else Path.home(),
        dry_run=args.dry_run,
    )


def _antigravity_plugin_manifest() -> Dict[str, Any]:
    pkg_dir = Path(__file__).resolve().parent.parent
    for candidate in (
        pkg_dir.parent / "deploy" / "antigravity-plugin" / "plugin.json",
        pkg_dir / "_bundled" / "plugins" / "antigravity" / "plugin.json",
    ):
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    return {
        "name": "cymatix-context",
        "displayName": "Cymatix Context",
        "description": (
            "Deterministic context retrieval and memory compression for local "
            "and team knowledge stores."
        ),
        "suggestedPrompts": [
            "Check Cymatix server health and list active agent sessions",
            "Retrieve architectural context from Cymatix before exploring the codebase",
            "Build a freshness-labeled context packet to verify edit safety",
        ],
    }


def _cmd_install_plugin(args: argparse.Namespace) -> int:
    from ..integrations.host_profiles import load_canonical_skill_text

    _cfg, lanes = _lanes()
    by_name = {lane.name: lane for lane in lanes}
    lane = by_name.get(args.lane)
    if lane is None:
        output.eprint(f"no lane named {args.lane!r}; known lanes: {', '.join(by_name)}")
        return output.EXIT_BAD_ARGS

    scope = args.scope or _PLUGIN_DEFAULT_SCOPE.get(args.host, "user")
    try:
        plugin_dir = plugin_target_dir(
            args.host,
            scope,
            workspace=Path(args.workspace or os.getcwd()),
            home=Path(args.home) if args.home else Path.home(),
        )
    except ValueError as exc:
        output.eprint(str(exc))
        return output.EXIT_BAD_ARGS

    try:
        skill_text = load_canonical_skill_text()
    except OSError as exc:
        output.eprint(f"could not read canonical SKILL.md: {exc}")
        return output.EXIT_ERROR

    manifest_path = plugin_dir / "plugin.json"
    mcp_path = plugin_dir / "mcp_config.json"
    skill_path = plugin_dir / "skills" / "cymatix-context" / "SKILL.md"

    for file in (manifest_path, mcp_path, skill_path):
        problem = _leads_out(file, scope, Path(args.workspace or os.getcwd()))
        if problem:
            output.eprint(problem)
            return output.EXIT_ERROR

    existing_mcp, err = _load_existing(mcp_path, "json")
    if err is not None or existing_mcp is None:
        output.eprint(err or f"could not read {mcp_path}")
        return output.EXIT_ERROR
    servers = existing_mcp.get("mcpServers", {})
    if not isinstance(servers, dict):
        output.eprint(f"{mcp_path}: mcpServers is not an object; not modifying it")
        return output.EXIT_ERROR

    name = entry_name(lane.name)
    url = f"http://127.0.0.1:{lane.port}"
    servers = dict(servers)
    servers[name] = _updated_entry(
        servers.get(name), url, args.host, args.server_command, args.server_arg
    )
    existing_mcp["mcpServers"] = servers

    manifest_json = json.dumps(_antigravity_plugin_manifest(), indent=2) + "\n"
    mcp_json = _serialize_config(existing_mcp, "json")

    if args.dry_run:
        print(f"# would write plugin to {plugin_dir}")
        print(f"#   {manifest_path}")
        print(f"#   {mcp_path}")
        print(f"#   {skill_path}")
        return output.EXIT_OK

    try:
        _write_atomic(manifest_path, manifest_json)
        _write_atomic(mcp_path, mcp_json)
        _write_atomic(skill_path, skill_text)
    except OSError as exc:
        output.eprint(f"could not write plugin to {plugin_dir}: {exc}")
        return output.EXIT_ERROR
    _record(Path(args.home) if args.home else Path.home(), "plugin", args.host, plugin_dir)
    print(f"cymatix-context plugin installed to {plugin_dir} ({name} -> {url})")
    print(f"Refresh or restart {args.host} to pick up the plugin.")
    return output.EXIT_OK


def _cmd_install(args: argparse.Namespace) -> int:
    _cfg, lanes = _lanes()
    by_name = {lane.name: lane for lane in lanes}
    lane = by_name.get(args.lane)
    if lane is None:
        output.eprint(f"no lane named {args.lane!r}; known lanes: {', '.join(by_name)}")
        return output.EXIT_BAD_ARGS

    scope = args.scope or _DEFAULT_SCOPE.get(args.host, "workspace")
    try:
        path = target_path(
            args.host, scope,
            workspace=Path(args.workspace or os.getcwd()),
            home=Path(args.home) if args.home else Path.home(),
        )
        written = [path]
        if args.with_skill:
            # Resolve the skill path before the config is written, so a host
            # or scope without one fails with nothing half-installed.
            written.append(skill_target_path(
                args.host, scope,
                workspace=Path(args.workspace or os.getcwd()),
                home=Path(args.home) if args.home else Path.home(),
            ))
    except ValueError as exc:
        output.eprint(str(exc))
        return output.EXIT_BAD_ARGS
    for file in written:
        problem = _leads_out(file, scope, Path(args.workspace or os.getcwd()))
        if problem:
            output.eprint(problem)
            return output.EXIT_ERROR

    fmt = _HOST_FORMAT.get(args.host, "json")
    container_key = _CONTAINER_KEY.get(args.host, "mcpServers")

    data, err = _load_existing(path, fmt)
    if err is not None or data is None:
        output.eprint(err or f"could not read {path}")
        return output.EXIT_ERROR

    name = entry_name(lane.name)
    url = f"http://127.0.0.1:{lane.port}"
    if args.host == "opencode":
        mcp_section = data.get("mcp", {})
        if not isinstance(mcp_section, dict):
            output.eprint(f"{path}: mcp is not an object; not modifying it")
            return output.EXIT_ERROR
        servers = mcp_section.get("servers", {})
        if not isinstance(servers, dict):
            output.eprint(f"{path}: mcp.servers is not an object; not modifying it")
            return output.EXIT_ERROR
        servers = dict(servers)
        servers[name] = _updated_entry(servers.get(name), url, args.host,
                                       args.server_command, args.server_arg)
        mcp_section = dict(mcp_section)
        mcp_section["servers"] = servers
        data["mcp"] = mcp_section
        dry_run_preview: Dict[str, Any] = {"mcp": {"servers": {name: servers[name]}}}
    else:
        servers = data.get(container_key, {})
        if not isinstance(servers, dict):
            output.eprint(f"{path}: {container_key} is not a table/object; not modifying it")
            return output.EXIT_ERROR
        servers = dict(servers)
        servers[name] = _updated_entry(servers.get(name), url, args.host,
                                       args.server_command, args.server_arg)
        data[container_key] = servers
        dry_run_preview = {container_key: {name: servers[name]}}

    if args.dry_run:
        print(f"# would write {path}")
        print(_serialize_config(dry_run_preview, fmt), end="")
        if args.with_skill:
            return _install_skill_for_host(
                args.host,
                scope,
                workspace=Path(args.workspace or os.getcwd()),
                home=Path(args.home) if args.home else Path.home(),
                dry_run=True,
            )
        return output.EXIT_OK

    try:
        backup = _write_atomic(path, _serialize_config(data, fmt))
    except OSError as exc:
        output.eprint(f"could not write {path}: {exc}")
        return output.EXIT_ERROR
    _record(Path(args.home) if args.home else Path.home(), "config", args.host, path)
    print(f"{name} -> {url} (lane {lane.name}) written to {path}")
    if backup is not None:
        print(f"previous file backed up to {backup}")
    if args.with_skill:
        skill_rc = _install_skill_for_host(
            args.host,
            scope,
            workspace=Path(args.workspace or os.getcwd()),
            home=Path(args.home) if args.home else Path.home(),
            dry_run=False,
        )
        if skill_rc != output.EXIT_OK:
            return skill_rc
    print(f"Restart {args.host} (or reload its MCP servers) to pick it up.")
    return output.EXIT_OK


def _cmd_remove(args: argparse.Namespace) -> int:
    from ..lifecycle import mcp_entries

    home = Path(args.home) if args.home else Path.home()
    workspace = Path(args.workspace or os.getcwd())
    hosts = sorted(_TARGETS) if args.all else [args.host]
    targets = [t for t in mcp_entries.host_targets(
        home, [workspace], platform=sys.platform, appdata=os.environ.get("APPDATA"))
        if t[0] in hosts and args.scope in (None, t[1])]
    entries, problems = mcp_entries.scan(targets, Path(sys.prefix))
    if args.lane is not None:
        entries = [e for e in entries if e.name == entry_name(args.lane)]

    failed = bool(problems)
    for problem in problems:
        output.eprint(problem)
    if not entries and not problems:
        print("no Cymatix entries found")
    for entry in entries:
        # The user named these, so another install's entries go too. One that
        # does not start Cymatix only shares the name.
        if entry.owner == "unrecognized":
            print(f"kept {entry.name} in {entry.path}: it does not start Cymatix")
            continue
        if args.dry_run:
            print(f"would remove {entry.name} from {entry.path}")
            continue
        result = mcp_entries.remove_entry(entry)
        if not result.ok:
            output.eprint(result.message)
            failed = True
            continue
        print(result.message)
        if result.backup is not None:
            print(f"previous file backed up to {result.backup}")

    if args.lane is None:
        _print_skills_and_plugins_left(hosts, args.scope, workspace, home)
    return output.EXIT_ERROR if failed else output.EXIT_OK


def _print_skills_and_plugins_left(
    hosts: List[str], scope: Optional[str], workspace: Path, home: Path,
) -> None:
    left = {}
    for label, table in (("skill file", _SKILL_TARGETS), ("plugin folder", _PLUGIN_TARGETS)):
        for host in hosts:
            for name, rel in table.get(host, {}).items():
                path = (workspace if name == "workspace" else home) / rel
                if scope in (None, name) and path.exists():
                    left[path] = label
    for path, label in left.items():
        print(f"{label} stays at {path} (other hosts may read it); delete it if you are done with it")


def run(argv: list[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.action == "remove":
        return _cmd_remove(args)
    if args.action == "lanes":
        return _cmd_lanes()
    if args.action == "install":
        return _cmd_install(args)
    if args.action == "install-skill":
        return _cmd_install_skill(args)
    if args.action == "install-plugin":
        return _cmd_install_plugin(args)
    if args.action == "serve":
        return _cmd_serve(args)
    parser.print_help(file=sys.stderr)
    return output.EXIT_BAD_ARGS
