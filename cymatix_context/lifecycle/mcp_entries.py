"""Find, remove and record the MCP entries Cymatix writes into chat hosts.

Same safety rules as ``cymatix mcp install``: back up, replace atomically, and
leave a file alone when it cannot be read. TOML is cut as text, so comments and
formatting survive; the result is parsed and compared before it is written.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import ntpath
import os
import posixpath
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from ..cli import cmd_mcp
from .roots import Roots

log = logging.getLogger("cymatix.lifecycle.mcp_entries")

RECORD_FILENAME = "mcp_targets.json"

_NAME_RE = re.compile(r"^cymatix-context(-[A-Za-z0-9_-]+)?$")
_SCRIPT_RE = re.compile(r"^cymatix(-[a-z]+)*$")
_BACKUP_RE = re.compile(r"\.bak-\d{8}-\d{6}-\d{6}$")
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


@dataclass(frozen=True)
class McpEntry:
    host: str
    path: Path
    name: str
    owner: str       # "pip" | "desktop" | "other" | "unrecognized"
    scope: str = ""  # "user" | "workspace"


@dataclass(frozen=True)
class RemoveResult:
    ok: bool
    message: str
    backup: Optional[Path] = None


# ── who an entry belongs to ───────────────────────────────────────────


def is_inside(path: str | Path, folder: Path) -> bool:
    """Is *path* at or under *folder*? Compared as written and with links in
    the folder resolved, never by following *path* itself (a virtual
    environment's python is often a link out of it)."""
    p = os.path.normcase(os.path.abspath(path))
    for base in {os.path.abspath(folder), os.path.realpath(folder)}:
        b = os.path.normcase(base)
        if p == b or p.startswith(b.rstrip("\\/") + os.sep):
            return True
    return False


def _is_environment(folder: str) -> bool:
    return any(os.path.exists(os.path.join(folder, m)) for m in ("pyvenv.cfg", "conda-meta"))


def _in_nested_environment(path: str, env: Path) -> bool:
    """Is there another environment between *path* and *env*?"""
    stops = {os.path.normcase(os.path.abspath(env)), os.path.normcase(os.path.realpath(env))}
    folder = os.path.abspath(path)
    while os.path.normcase(folder) not in stops:
        if _is_environment(folder):
            return True
        parent = os.path.dirname(folder)
        if parent == folder:
            return False
        folder = parent
    return False


def belongs_to(program: str | Path, env: Path) -> bool:
    """Does *program* run from the environment (or checkout) at *env*?

    Being inside the folder is not enough: conda keeps other environments in
    its base, and a checkout can hold ``.venv`` folders. A link outside every
    environment, such as pipx's ``~/.local/bin`` commands, counts as its target.
    """
    path = os.path.abspath(program)
    if is_inside(path, env):
        return not _in_nested_environment(path, env)
    parent = os.path.dirname(path)
    if _is_environment(parent) or _is_environment(os.path.dirname(parent)):
        return False
    real = os.path.realpath(path)
    return is_inside(real, env) and not _in_nested_environment(real, env)


def program_stem(token: str) -> str:
    """``C:/x/Cymatix-Server.exe`` -> ``cymatix-server``, on any platform."""
    name = ntpath.basename(token).lower()
    return name[:-4] if name.endswith(".exe") else name


def _argv(entry: Dict[str, Any]) -> List[str]:
    command, args = entry.get("command"), entry.get("args")
    argv = list(command) if isinstance(command, list) else [command]
    argv += args if isinstance(args, list) else []
    argv = [a for a in argv if isinstance(a, str) and a]
    if len(argv) > 2 and program_stem(argv[0]) == "cmd" and argv[1].lower() == "/c":
        argv = argv[2:]
    return argv


def runs_module(argv: Sequence[str], package: str = "cymatix_context") -> bool:
    """Does the command line contain ``-m cymatix_context[.something]``?"""
    return any(flag == "-m" and (mod == package or mod.startswith(package + "."))
               for flag, mod in zip(argv, argv[1:]))


def _is_loopback(url: object) -> bool:
    try:
        return isinstance(url, str) and urlparse(url).hostname in _LOOPBACK
    except ValueError:
        return False


def entry_owner(entry: object, prefix: Path) -> str:
    """Which kind of install an entry named like ours belongs to."""
    if not isinstance(entry, dict):
        return "unrecognized"
    argv = _argv(entry)
    program = argv[0] if argv else ""
    if program_stem(program) == "cymatix-engine":
        return "desktop"
    if runs_module(argv) or _SCRIPT_RE.match(program_stem(program)):
        absolute = ntpath.isabs(program) or posixpath.isabs(program)
        return "other" if absolute and not belongs_to(program, prefix) else "pip"
    if any(_is_loopback(entry.get(key)) for key in ("url", "httpUrl", "serverUrl")):
        return "pip"
    return "unrecognized"


def entry_program(entry: McpEntry) -> Optional[str]:
    """The program an entry starts, or None when it can't be read."""
    data, err = _load(entry.path, entry.host)
    servers = None if err or data is None else _servers(data, entry.host)
    raw = servers.get(entry.name) if servers else None
    argv = _argv(raw) if isinstance(raw, dict) else []
    return argv[0] if argv else None


# ── finding ───────────────────────────────────────────────────────────


def _load(path: Path, host: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    return cmd_mcp._load_existing(path, cmd_mcp._HOST_FORMAT.get(host, "json"))


def _servers(data: Dict[str, Any], host: str) -> Optional[Dict[str, Any]]:
    node: Any = data
    for key in cmd_mcp.container_path(host):
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else None


Target = Tuple[str, str, Path]  # host, scope, config file


def host_targets(
    home: Path, projects: Sequence[Path], *, platform: str, appdata: Optional[str],
) -> Iterator[Target]:
    """Every config file a host reads, in the home folder and in *projects*."""
    for host, scopes in cmd_mcp._TARGETS.items():
        if "user" in scopes or not scopes:
            yield host, "user", cmd_mcp.target_path(
                host, "user", workspace=home, home=home, platform=platform, appdata=appdata)
        if "workspace" in scopes:
            for project in projects:
                yield host, "workspace", project / scopes["workspace"]
    for host, scopes in cmd_mcp._PLUGIN_TARGETS.items():
        for scope, rel in scopes.items():
            for base in ([home] if scope == "user" else projects):
                yield host, scope, base / rel / "mcp_config.json"


def find_entries(
    roots: Roots, workspaces: Sequence[Path] = (),
) -> Tuple[List[McpEntry], List[str]]:
    """Every entry named like ours, and the config files that can't be read."""
    targets = [*host_targets(roots.home, [roots.cwd, *workspaces],
                             platform=roots.platform, appdata=roots.appdata),
               *((host, "workspace", path) for host, path in recorded_targets(roots.state))]
    return scan(targets, roots.prefix)


def scan(targets: Iterable[Target], prefix: Path) -> Tuple[List[McpEntry], List[str]]:
    entries: List[McpEntry] = []
    problems: List[str] = []
    seen = set()
    for host, scope, path in targets:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        data, err = _load(path, host)
        if err is not None or data is None:
            problems.append(err or f"could not read {path}")
            continue
        for name, raw in (_servers(data, host) or {}).items():
            if _NAME_RE.match(name):
                entries.append(McpEntry(host, path, name, entry_owner(raw, prefix), scope))
    return entries, problems


def backups_of(path: Path) -> List[Path]:
    """The ``.bak-<timestamp>`` files ``mcp install`` left beside *path*."""
    try:
        names = os.listdir(path.parent)
    except OSError:
        return []
    return sorted(path.parent / n for n in names
                  if n.startswith(path.name + ".bak-") and _BACKUP_RE.fullmatch(n[len(path.name):]))


# ── removing ──────────────────────────────────────────────────────────


def _header_path(line: str) -> Optional[Tuple[str, ...]]:
    """The key path of a ``[table]`` or ``[[table]]`` line, else None."""
    if not line.lstrip().startswith("["):
        return None
    try:
        node: Any = tomllib.loads(line.strip())
    except tomllib.TOMLDecodeError:
        return None
    keys: List[str] = []
    while node:
        if isinstance(node, list):
            node = node[0]
            continue
        key, node = next(iter(node.items()))
        keys.append(key)
    return tuple(keys)


def _without(data: Dict[str, Any], path: Tuple[str, ...]) -> Dict[str, Any]:
    """*data* minus the key at *path*, and minus containers that leaves empty."""
    out = copy.deepcopy(data)
    chain = [out]
    for key in path[:-1]:
        node = chain[-1].get(key)
        if not isinstance(node, dict):
            return out
        chain.append(node)
    chain[-1].pop(path[-1], None)
    for parent, key in reversed(list(zip(chain, path[:-1]))):
        if not parent[key]:
            del parent[key]
    return out


def cut_toml_table(text: str, path: Tuple[str, ...]) -> str:
    """*text* without the table at *path* and the tables under it.

    Everything else stays byte for byte, including comments that follow our
    last key. Raises ValueError when the cut would change anything else, for
    example when the entry is an inline table.
    """
    lines = re.findall(r"[^\n]*\n|[^\n]+", text)
    out: List[str] = []
    cut: List[str] = []

    def close_cut() -> None:
        end = len(cut)
        while end and (not cut[end - 1].strip() or cut[end - 1].lstrip().startswith("#")):
            end -= 1
        while end < len(cut) and not cut[end].strip():
            end += 1
        out.extend(cut[end:])
        cut.clear()

    cutting = False
    for line in lines:
        header = _header_path(line)
        if header is not None:
            ours = header[:len(path)] == path
            if cutting and not ours:
                close_cut()
            cutting = ours
        (cut if cutting else out).append(line)
    close_cut()

    result = "".join(out)
    try:
        parsed = tomllib.loads(result)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"cutting {'.'.join(path)} would break the file: {exc}") from exc
    before = tomllib.loads(text)
    node: Any = parsed
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    if node is not None:
        raise ValueError(f"{'.'.join(path)} is not a plain [table]")
    if _without(parsed, path) != _without(before, path):
        raise ValueError(f"cutting {'.'.join(path)} would change other settings")
    return result


def remove_entry(entry: McpEntry) -> RemoveResult:
    """Take one entry out of its config file, reading the file afresh."""
    data, err = _load(entry.path, entry.host)
    if err is not None or data is None:
        return RemoveResult(False, err or f"could not read {entry.path}")
    servers = _servers(data, entry.host)
    if servers is None or entry.name not in servers:
        return RemoveResult(True, f"{entry.name} is already gone from {entry.path}")
    key_path = (*cmd_mcp.container_path(entry.host), entry.name)
    # Write through a link, so a config kept in a dotfiles folder stays linked.
    real = Path(os.path.realpath(entry.path))
    try:
        with open(real, encoding="utf-8", newline="") as fh:
            raw = fh.read()
        if cmd_mcp._HOST_FORMAT.get(entry.host) == "toml":
            content = cut_toml_table(raw, key_path)
        else:
            del servers[entry.name]
            content = _dump_json(data)
            if "\r\n" in raw:
                content = content.replace("\n", "\r\n")
        backup = cmd_mcp._write_atomic(real, content, newline="")
    except ValueError as exc:
        return RemoveResult(False, f"could not edit {entry.path} safely ({exc}); "
                                   f"delete {'.'.join(key_path)} from it yourself")
    except OSError as exc:
        return RemoveResult(False, f"could not write {entry.path}: {exc}")
    return RemoveResult(True, f"removed {entry.name} from {entry.path}", backup)


def _dump_json(data: Dict[str, Any]) -> str:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate only survives escaped
        text = json.dumps(data, indent=2) + "\n"
    return text


# ── the record of what installs wrote ─────────────────────────────────
#
# Project-level files can't be found by looking, so ``mcp install`` notes each
# file it writes. Skills also keep a hash: it tells a copy we wrote from one
# the user has edited since.


def _read_record(state: Path) -> List[Dict[str, str]]:
    try:
        raw = json.loads((state / RECORD_FILENAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.warning("Ignoring unreadable %s: %s", state / RECORD_FILENAME, exc)
        return []
    if not isinstance(raw, list):
        return []
    return [r for r in raw if isinstance(r, dict)
            and isinstance(r.get("host"), str) and isinstance(r.get("path"), str)]


def _add_record(state: Path, row: Dict[str, str]) -> None:
    rows = _read_record(state)
    if row in rows:
        return
    state.mkdir(parents=True, exist_ok=True)
    dest = state / RECORD_FILENAME
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps([*rows, row], indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, dest)


def digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def text_digest(path: Path) -> str:
    """Hash of a text file, ignoring line-ending style."""
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def record_target(state: Path, host: str, path: Path) -> None:
    _add_record(state, {"host": host, "path": os.path.abspath(path)})


def recorded_targets(state: Path) -> List[Tuple[str, Path]]:
    return [(r["host"], Path(r["path"])) for r in _read_record(state)
            if "kind" not in r and r["host"] in cmd_mcp._TARGETS]


def record_skill(state: Path, host: str, path: Path) -> None:
    _add_record(state, {"kind": "skill", "host": host, "path": os.path.abspath(path),
                        "sha256": text_digest(path)})


def recorded_skills(state: Path) -> List[Tuple[Path, str]]:
    return [(Path(r["path"]), str(r.get("sha256", ""))) for r in _read_record(state)
            if r.get("kind") == "skill"]


def record_plugin(state: Path, host: str, plugin_dir: Path) -> None:
    _add_record(state, {"kind": "plugin", "host": host, "path": os.path.abspath(plugin_dir)})


def recorded_plugins(state: Path) -> List[Tuple[str, Path]]:
    return [(r["host"], Path(r["path"])) for r in _read_record(state) if r.get("kind") == "plugin"]
