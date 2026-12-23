"""List what Cymatix has on this machine and what should happen to each thing.

Read-only. ``--dry-run``, the prompt, the uninstall itself and its final check
all use this one list, so they can't disagree.

Shared folders are cleaned by known name, never as a whole: anything not
recognised is kept and reported. Links are never followed.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..cli import cmd_mcp
from ..config import CymatixConfig, VaultConfig
from ..sqlite_uri import sqlite_ro_uri
from ..store_settings import store_companions
from . import mcp_entries, processes
from .install_kind import InstallKind, removal_command
from .mcp_entries import McpEntry, belongs_to, is_inside
from .processes import CymatixProc
from .roots import Roots

log = logging.getLogger("cymatix.lifecycle.footprint")

NOT_RECOGNISED = "not recognised"
IS_LINK = "is a link"
NSSM_SERVICE = "CymatixLauncher"

_STATE_FILES = re.compile(r"mem_sync_state\.json|mcp_targets\.json(\.tmp)?")
_TRACE_FILES = re.compile(r"packets(-.+)?\.jsonl|\.trace_key")
# What the launcher and its supervisors write, one pair of files per lane.
_LAUNCHER_LOGS = re.compile(r"(launcher|cymatix(-[a-z0-9_-]+)?|headroom)\.log(\.\d+)?")
_LAUNCHD_LOGS = ("cymatix-launcher.log", "cymatix-launcher.err.log")  # deploy/launchd
_REPARSE_POINT = 0x400


@dataclass(frozen=True)
class Item:
    # process service mcp skill host-plugin shortcut plugins account telemetry
    # state store trace vault bench config leftover package
    kind: str
    label: str                    # text for the user
    action: str                   # "stop" | "remove" | "keep" | "manual" | "unchecked"
    paths: Tuple[Path, ...] = ()
    size: int = 0
    reason: str = ""
    ref: object = None            # McpEntry or CymatixProc
    blocking: bool = False        # an "unchecked" item we have evidence for: exit 1


@dataclass
class Footprint:
    items: List[Item] = field(default_factory=list)
    other_install: Optional[str] = None  # why shared state is kept, or None
    prune: Tuple[Path, ...] = ()         # our own folders to drop if they end up empty


# ── files, without following links ────────────────────────────────────


def is_link(path: Path) -> bool:
    """A symlink, or a Windows junction (which ``is_symlink`` misses)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT
                                            and getattr(st, "st_reparse_tag", 0)
                                            == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1))


def present(path: Path) -> bool:
    return os.path.lexists(path)


def _children(folder: Path) -> List[Path]:
    """What is in a real folder; nothing for a missing or linked one."""
    if is_link(folder):
        return []
    try:
        return sorted(folder / name for name in os.listdir(folder))
    except OSError:
        return []


def _has_files(folder: Path) -> bool:
    return any(is_link(p) or not p.is_dir() or _has_files(p) for p in _children(folder))


def size_of(path: Path) -> int:
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if stat.S_ISDIR(st.st_mode) and not is_link(path):
        return sum(size_of(p) for p in _children(path))
    return 0 if is_link(path) else st.st_size


def _short(path: Path, roots: Roots) -> str:
    """``~/...`` for paths under the home folder."""
    try:
        return "~/" + path.relative_to(roots.home).as_posix()
    except ValueError:
        return str(path)


def _count(n: int, thing: str) -> str:
    return f"{n} {thing}" + ("" if n == 1 else "s")


# ── the pieces ────────────────────────────────────────────────────────


class _Collector:
    def __init__(self, roots: Roots, config: CymatixConfig, kind: InstallKind,
                 delete_data: bool, workspaces: Sequence[Path]) -> None:
        self.roots, self.config, self.kind = roots, config, kind
        self.delete_data, self.workspaces = delete_data, list(workspaces)
        self.items: List[Item] = []
        self.other: Optional[str] = None

    def add(self, kind: str, label: str, action: str, *paths: Path, **kw: Any) -> None:
        self.items.append(Item(kind, label, action, tuple(paths),
                               sum(size_of(p) for p in paths), **kw))

    def shared(self, kind: str, label: str, *paths: Path) -> None:
        """Something both installs use: removed only with the last one."""
        if self.other:
            self.add(kind, label, "keep", *paths, reason="another install uses it")
        else:
            self.add(kind, label, "remove", *paths)

    # -- processes ---------------------------------------------------------

    def ports(self) -> List[int]:
        from ..lanes import resolve_lanes
        ports = [lane.port for lane in resolve_lanes(self.config)]
        for path in _children(self.roots.launcher_state):
            if path.name == "state.json" or path.name.endswith("-state.json"):
                port = _read_json(path).get("cymatix_port")
                if type(port) is int and 0 < port < 65536:
                    ports.append(port)
        return list(dict.fromkeys(ports))

    def processes(self, procs: Sequence[CymatixProc]) -> None:
        for p in procs:
            where = f", port {p.port}" if p.port else ""
            if p.pid <= 0:
                self.add("process", f"server on port {p.port}", "unchecked", ref=p, blocking=True,
                         reason="something answers there, but which process it is could not be checked")
            elif p.owner == "parent":
                self.add("process", f"{p.kind} pid {p.pid}{where}", "unchecked", ref=p, blocking=True,
                         reason="it started this command; quit it and run this from another terminal")
            elif p.owner == "other":
                self.add("process", f"{p.kind} pid {p.pid}{where}", "keep", ref=p,
                         reason="belongs to another install")
            elif p.owner == "unknown" and self.other:
                self.add("process", f"{p.kind} pid {p.pid}{where}", "keep", ref=p,
                         reason="may belong to the other install")
            else:
                self.add("process", f"{p.kind} pid {p.pid}{where}", "stop", ref=p)
        if not processes.have_psutil():
            self.add("process", "launcher and chat processes", "unchecked",
                     reason="psutil is not installed, so only servers on known ports were checked")

    # -- the login service -------------------------------------------------

    def service_files(self) -> List[Path]:
        from ..launcher import installer
        target = installer.target_path(self.roots.platform)
        if target is None:
            return []
        unit = self.roots.home / target.relative_to(Path.home())
        files = [unit]
        if self.roots.platform == "darwin":
            files.append(unit.with_name(installer.LEGACY_DARWIN_PLIST_NAME))
        return [f for f in files if present(f)]

    def foreign_service_program(self, unit: Path) -> Optional[str]:
        """The launcher a service file starts, when another install owns it."""
        try:
            text = unit.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        for token in re.findall(r"/[^\s<>\"']*cymatix-launcher(?=[\s<\"']|$)", text):
            if os.path.isfile(token) and not self._is_our_script(token):
                return token
        return None

    def _is_our_script(self, script: str) -> bool:
        if any(belongs_to(script, env) for env in (self.roots.prefix, self.roots.package_root)):
            return True
        # `pip install --user` puts scripts elsewhere; they still name our Python.
        try:
            with open(script, "rb") as fh:
                first = fh.readline(4096).decode("utf-8", "replace").strip()
        except OSError:
            return False
        return first.startswith("#!") and belongs_to(first[2:].split(" ")[0], self.roots.prefix)

    def service(self) -> None:
        for unit in self.service_files():
            label = f"login service {_short(unit, self.roots)}"
            if self.foreign_service_program(unit):
                self.add("service", label, "keep", unit, reason="starts another install")
            else:
                self.add("service", label, "remove", unit)
        if self.roots.platform == "win32":
            state = nssm_service_state()
            if state == "present":
                self.add("service", f"Windows service, as administrator: nssm stop {NSSM_SERVICE}, "
                                    f"then nssm remove {NSSM_SERVICE} confirm", "manual")
            elif state == "unknown":
                self.add("service", f"Windows service {NSSM_SERVICE}", "unchecked",
                         reason="Windows did not say whether it exists")

    # -- MCP entries, skills, host plugins ---------------------------------

    def host_targets(self) -> List[mcp_entries.Target]:
        r = self.roots
        return [*mcp_entries.host_targets(r.home, [r.cwd, *self.workspaces],
                                          platform=r.platform, appdata=r.appdata),
                *((h, "workspace", p) for h, p in mcp_entries.recorded_targets(r.state))]

    def mcp(self, entries: Sequence[McpEntry], problems: Sequence[str]) -> None:
        bundles = self.host_plugins(entries)
        ours = "desktop" if self.kind is InstallKind.DESKTOP else "pip"
        why = {"desktop": "belongs to the desktop app", "pip": "belongs to a pip install",
               "other": "belongs to another Python environment",
               "unrecognized": "does not start Cymatix"}
        for e in entries:
            if any(is_inside(e.path, b) for b in bundles):
                continue
            label = f"{e.name} in {_short(e.path, self.roots)}"
            if e.owner == ours:
                self.items.append(Item("mcp", label, "remove", (e.path,), ref=e))
            else:
                self.items.append(Item("mcp", label, "keep", (e.path,), ref=e, reason=why[e.owner]))

        seen: Set[str] = set()
        for _host, _scope, path in self.host_targets():
            key = os.path.normcase(os.path.abspath(path))
            if key in seen or any(is_inside(path, b) for b in bundles):
                continue
            seen.add(key)
            for problem in problems:
                if str(path) in problem:
                    self.items.append(Item("mcp", _short(path, self.roots), "unchecked", (path,),
                                           reason=problem, blocking=_mentions_us(path)))
                    break
            for backup in mcp_entries.backups_of(path):
                self.add("config", f"backup {_short(backup, self.roots)}", "keep", backup,
                         reason="may hold your other settings")

    def _placed(self, table: Dict[str, Dict[str, str]]) -> List[Tuple[str, Path]]:
        """(host, path) in the home folder and the projects named on the command line."""
        out = []
        for host, scopes in table.items():
            if "user" in scopes:
                out.append((host, self.roots.home / scopes["user"]))
            if "workspace" in scopes:
                out += [(host, ws / scopes["workspace"]) for ws in self.workspaces]
        return out

    def _known_skill(self, path: Path) -> bool:
        """Is this file exactly what an install of ours wrote?"""
        from ..integrations import host_profiles
        try:
            digest = mcp_entries.text_digest(path)
        except OSError:
            return False
        recorded = {(os.path.normcase(p), d) for p, d in mcp_entries.recorded_skills(self.roots.state)}
        if (os.path.normcase(os.path.abspath(path)), digest) in recorded:
            return True
        try:
            shipped = host_profiles.load_canonical_skill_text()
        except OSError:
            return False
        return digest == mcp_entries.digest(shipped)

    def skills(self) -> None:
        # A project may track its own copy, so one there counts only when we
        # recorded writing it or the user named the project.
        paths = [p for _h, p in self._placed(cmd_mcp._SKILL_TARGETS)]
        paths += [p for p, _d in mcp_entries.recorded_skills(self.roots.state)]
        for path in dict.fromkeys(paths):
            if not present(path):
                continue
            label = f"skill {_short(path, self.roots)}"
            if is_link(path) or is_link(path.parent):
                self.add("skill", label, "keep", path, reason=IS_LINK)
            elif self._known_skill(path):
                self.shared("skill", label, path)
            else:
                self.add("skill", label, "keep", path,
                         reason="changed since it was installed, or from another version")

    def host_plugins(self, entries: Sequence[McpEntry]) -> List[Path]:
        """Add the plugin folders; returns the ones that go as a whole."""
        ours = "desktop" if self.kind is InstallKind.DESKTOP else "pip"
        folders = self._placed(cmd_mcp._PLUGIN_TARGETS)
        folders += mcp_entries.recorded_plugins(self.roots.state)
        whole = []
        for _host, folder in dict.fromkeys(folders):
            if not present(folder):
                continue
            label = f"chat plugin {_short(folder, self.roots)}"
            inside = [e for e in entries if is_inside(e.path, folder)]
            if is_link(folder):
                self.add("host-plugin", label, "keep", folder, reason=IS_LINK)
            elif any(e.owner != ours for e in inside):
                self.add("host-plugin", label, "keep", folder, reason="belongs to another install")
            elif self._bundle_is_untouched(folder, {e.name for e in inside}):
                self.add("host-plugin", label, "remove", folder)
                whole.append(folder)
            else:
                self.add("host-plugin", label, "keep", folder, reason="holds something we did not write")
        return whole

    def _bundle_is_untouched(self, folder: Path, our_names: Set[str]) -> bool:
        skill = folder / "skills" / "cymatix-context" / "SKILL.md"
        known = {folder / "plugin.json", folder / "mcp_config.json", skill}
        known |= {b for k in list(known) for b in mcp_entries.backups_of(k)}
        if any(is_link(f) or f not in known for f in _files_under(folder)):
            return False
        servers = _read_json(folder / "mcp_config.json").get("mcpServers", {})
        return (_read_json(folder / "plugin.json").get("name") == "cymatix-context"
                and isinstance(servers, dict) and set(servers) <= our_names
                and (not present(skill) or self._known_skill(skill)))

    # -- shortcuts, plugins, account, telemetry ----------------------------

    def shortcuts(self, target_of: Callable[[Path], Optional[str]]) -> None:
        for folder in self.roots.shortcut_dirs:
            link = folder / "Cymatix.lnk"
            if not present(link):
                continue
            label = f"shortcut {_short(link, self.roots)}"
            target = target_of(link)
            if not target:
                self.add("shortcut", label, "keep", link, reason="could not read where it points")
            elif is_inside(target, self.roots.package_root) or is_inside(target, self.roots.prefix):
                self.add("shortcut", label, "remove", link)
            else:
                self.add("shortcut", label, "keep", link, reason=f"points to {target}")

    def plugins(self) -> None:
        from ..plugins.install import STAGING_DIRNAME
        default = self.roots.plugin_dir
        custom = Path(self.config.plugins.dir) if self.config.plugins.dir else None
        if custom is not None and present(custom) and not _same(custom, default):
            self.add("plugins", f"plugins {_short(custom, self.roots)}", "keep", custom,
                     reason="a folder you chose")
        paths = [p for p in (default, default.parent / STAGING_DIRNAME) if present(p)]
        for link in [p for p in paths if is_link(p)]:
            self.add("plugins", f"plugins {_short(link, self.roots)}", "keep", link, reason=IS_LINK)
            paths.remove(link)
        if paths:
            count = sum(p.is_dir() for p in _children(default))
            self.shared("plugins", _count(count, "plugin"), *paths)
        for other in _children(default.parent):
            if other.name not in (default.name, STAGING_DIRNAME):
                self.add("plugins", f"plugin data {_short(other, self.roots)}", "keep", other,
                         reason=NOT_RECOGNISED)

    def account(self, token_store: Any) -> None:
        from ..plugins.account import EMAIL_KEY, TOKEN_KEY, KeyringTokenStore, KeyringUnavailable
        label = "sign-in token in the OS keyring"
        try:
            store = token_store if token_store is not None else KeyringTokenStore()
            found = any([store.get(key) for key in (TOKEN_KEY, EMAIL_KEY)])
        except Exception as exc:  # noqa: BLE001 - keyring backends raise anything
            if not isinstance(exc, KeyringUnavailable):
                log.warning("reading the OS keyring failed: %s", exc)
            self.add("account", label, "unchecked", reason="the OS keyring could not be opened",
                     blocking=present(self.roots.plugin_dir))
            return
        if found:
            self.shared("account", label)

    def telemetry(self) -> None:
        from ..launcher import observability_paths as paths
        r = self.roots
        if present(r.observability):
            label = f"telemetry data and logs {_short(r.observability, r)}"
            if is_link(r.observability):
                self.add("telemetry", label, "keep", r.observability, reason=IS_LINK)
            else:
                self.shared("telemetry", label, r.observability)
        # Downloads and rendered configs git ignores; nothing else in a checkout goes.
        names = [folder for folder, _exe in paths._BINARY_LAYOUT.values()] + [".install-complete"]
        ours = [r.native_otel / n for n in names]
        ours += [r.native_otel / "configs" / n for n in paths.ALL_CONFIG_FILES]
        ours = [p for p in ours if present(p) and not is_link(p) and not is_link(p.parent)]
        if ours:
            self.add("telemetry", f"telemetry programs {_short(r.native_otel, r)}", "remove", *ours)
        compose = r.package_root / "deploy" / "otel" / "docker-compose.yml"
        if compose.is_file():
            self.add("telemetry", "if you started the Docker telemetry stack: "
                                  f'docker compose -f "{compose}" down -v', "manual")

    # -- ~/.cymatix --------------------------------------------------------

    def state(self) -> None:
        r = self.roots
        ours: List[Path] = []
        unknown: List[Path] = []

        def sort_out(folder: Path, known: Callable[[Path], bool], skip: Iterable[str] = ()) -> None:
            for path in _children(folder):
                if path.name not in skip:
                    (ours if known(path) and not is_link(path) else unknown).append(path)

        sort_out(r.state, lambda p: _is_file(p) and bool(_STATE_FILES.fullmatch(p.name)),
                 skip={"launcher", "shared", "lanes", "vault", "bench"})
        sort_out(r.launcher_state, lambda p: _is_file(p) and _is_launcher_file(p))
        if not _same(r.selection_dir, r.launcher_state):
            # A folder the user chose, where only the store selection is ours.
            for path in _children(r.selection_dir):
                if _is_file(path) and path.name in _selection_names():
                    self.shared("state", f"saved store selection {_short(path, r)}", path)
        if r.platform == "darwin":
            logs = [r.home / "Library" / "Logs" / n for n in _LAUNCHD_LOGS]
            logs = [p for p in logs if _is_file(p)]
            if logs:
                self.shared("state", f"login service logs {_short(logs[0].parent, r)}", *logs)
        for link in (r.state, r.launcher_state, r.state / "shared", r.state / "lanes"):
            if is_link(link):
                self.add("state", _short(link, r), "keep", link, reason=IS_LINK)
        lanes = _children(r.state / "lanes")
        for lane in lanes:
            if is_link(lane) or not lane.is_dir():
                unknown.append(lane)
            else:
                sort_out(lane, lambda p: False, skip={"shared", "vault"})
        for shared in (r.state / "shared", *(lane / "shared" for lane in lanes)):
            inbox = shared / "inbox"
            sort_out(shared, lambda p: p.is_dir() and p.name in ("outbox", "signals"), skip={"inbox"})
            if not present(inbox):
                continue
            if not is_link(inbox) and (self.delete_data or not _has_files(inbox)):
                ours.append(inbox)
            else:
                self.add("state", f"inbox {_short(inbox, r)}", "keep", inbox,
                         reason="holds notes that were never added to a store")
        if ours:
            self.shared("state", f"{_short(r.state, r)} (launcher, lanes, shared)", *ours)
        for path in unknown:
            self.add("state", _short(path, r), "keep", path,
                     reason=IS_LINK if is_link(path) else NOT_RECOGNISED)

    # -- user data ---------------------------------------------------------

    def data(self, kind: str, label: str, *paths: Path) -> None:
        self.add(kind, label, "remove" if self.delete_data else "keep", *paths,
                 reason="" if self.delete_data else "your data")

    def store_paths(self) -> List[Path]:
        from ..lanes import resolve_lanes
        from ..launcher.genome_registry import _SELECTION_FILENAME
        named = [lane.genome_path for lane in resolve_lanes(self.config)]
        named.append(_read_json(self.roots.selection_dir / _SELECTION_FILENAME).get("genome_path"))
        paths = [Path(os.path.normpath(self.roots.cwd / Path(n).expanduser()))
                 for n in named if isinstance(n, str) and n and n != ":memory:"]
        unique = {os.path.normcase(p): p for p in reversed(paths)}
        return [p for p in reversed(list(unique.values())) if present(p)]

    def stores(self) -> None:
        from ..telemetry.trace import resolve_trace_settings
        trace_path = resolve_trace_settings(self.config.trace)["path"]
        stores = []
        for db in self.store_paths():
            label = f"store {_short(db, self.roots)}"
            # The path comes from a config file, so it can name anything.
            if self.delete_data and not is_link(db) and not is_store(db):
                self.add("store", label, "keep", db, reason="not a Cymatix store")
                continue
            stores.append(db)
            if is_link(db) or is_link(db.parent):
                self.add("store", label, "keep", db, reason=IS_LINK)
                continue
            if db.name == "main.genome.db":
                self.add("store", label, "keep", db,
                         reason="routes to separate shard files; delete its folder yourself")
                continue
            paths = [db, *(p for p in store_companions(db) if not is_link(p))]
            metrics = db.parent / "metrics.json"
            # A common name, so take it only with the server's own fields in it.
            if _is_file(metrics) and {"prompt_tokens", "first_seen_at"} <= set(_read_json(metrics)):
                paths.append(metrics)
                label += " with its metrics.json"
            self.data("store", label, *paths)
        # Match the server's own rule: a set path wins, else beside the store.
        folders = ([self.roots.cwd / Path(trace_path).expanduser()] if trace_path
                   else [db.parent / "traces" for db in stores if not is_link(db.parent)])
        for folder in dict.fromkeys(folders):
            files = [p for p in _children(folder) if _is_file(p) and _TRACE_FILES.fullmatch(p.name)]
            if not files:
                continue
            label = f"packet traces {_short(folder, self.roots)}"
            if self.delete_data:
                self.add("trace", label, "remove", *files)
            else:
                self.add("trace", label, "keep", folder, reason="your data")

    def vaults(self) -> None:
        r = self.roots
        configured = self.config.vault.path
        folders = [r.state / "vault", *(lane / "vault" for lane in _children(r.state / "lanes")
                                        if not is_link(lane))]
        if configured and configured != VaultConfig().path:
            custom = r.cwd / Path(configured).expanduser()
            if present(custom) and not any(_same(custom, f) for f in folders):
                self.add("vault", f"vault {_short(custom, r)}", "keep", custom, reason="a folder you chose")
        for folder in folders:
            if not present(folder):
                continue
            label = f"vault {_short(folder, r)}"
            if is_link(folder):
                self.add("vault", label, "keep", folder, reason=IS_LINK)
            elif self.other:
                self.add("vault", label, "keep", folder, reason="another install uses it")
            else:
                self.data("vault", label, folder)
        bench = r.state / "bench"
        if present(bench):
            self.add("bench", f"benchmark results {_short(bench, r)}", "keep", bench, reason="your data")

    def config_file(self) -> None:
        path = self.roots.cwd / (os.environ.get("CYMATIX_CONFIG") or "cymatix.toml")
        if _is_file(path):
            self.add("config", f"config {_short(path, self.roots)}", "keep", path, reason="your settings")

    # -- leftovers ---------------------------------------------------------

    def leftovers(self) -> None:
        r = self.roots
        if self.kind is not InstallKind.DESKTOP:
            data = _desktop_user_data(r)
            if present(data):
                self.add("leftover", f"desktop app data {_short(data, r)}", "keep", data,
                         reason="may hold the desktop app's stores")
        for old in (r.home / ".helix", r.observability.parent.with_name("helix-context")):
            if present(old):
                self.add("leftover", f"files from before the rename {_short(old, r)}", "manual", old,
                         reason="delete the folder if you don't need it")

    # -- other installs ----------------------------------------------------

    def find_other_install(self, entries: Sequence[McpEntry], procs: Sequence[CymatixProc]) -> None:
        self.other = self._other_install(entries, procs)

    def _other_install(self, entries: Sequence[McpEntry], procs: Sequence[CymatixProc]) -> Optional[str]:
        desktop = self.kind is InstallKind.DESKTOP
        for p in procs:
            if p.owner == "other":
                return f"{p.kind} pid {p.pid} runs from another install"
        for e in entries:
            if e.owner == "other" or (e.owner == "desktop" and not desktop):
                program = mcp_entries.entry_program(e)
                if program and os.path.isfile(program):
                    return f"{_short(e.path, self.roots)} starts {program}"
        for unit in self.service_files():
            program = self.foreign_service_program(unit)
            if program:
                return f"the login service starts {program}"
        if desktop:
            command = shutil.which("cymatix")
            return f"the cymatix command is installed at {command}" if command else None
        for app in self.roots.desktop_app_dirs:
            for engine in ("resources/engine", "Contents/Resources/engine"):
                for exe in ("cymatix-engine.exe", "cymatix-engine"):
                    if (app / engine / exe).is_file():
                        return f"the desktop app is installed at {app}"
        return None


# ── small readers ─────────────────────────────────────────────────────


def _is_file(path: Path) -> bool:
    return path.is_file() and not is_link(path)


def is_store(path: Path) -> bool:
    """Is this a SQLite file with Cymatix's document table? Opened read-only.
    A shard router has a ``shards`` table instead."""
    try:
        with open(path, "rb") as fh:
            if fh.read(16) != b"SQLite format 3\0":
                return False
    except OSError:
        return False
    # Plain read-only sees tables still in the write-ahead log. It fails when
    # the log's index file is missing, and then the file alone will do.
    for uri in (sqlite_ro_uri(path), sqlite_ro_uri(path) + "&immutable=1"):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            try:
                row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                   "AND name IN ('genes', 'shards')").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        if row:
            return True
    return False


def _files_under(folder: Path) -> List[Path]:
    out: List[Path] = []
    for path in _children(folder):
        out += _files_under(path) if path.is_dir() and not is_link(path) else [path]
    return out


def _selection_names() -> Tuple[str, str]:
    from ..launcher.genome_registry import _SELECTION_FILENAME
    return _SELECTION_FILENAME, _SELECTION_FILENAME + ".tmp"


def _is_launcher_file(path: Path) -> bool:
    name = path.name
    if name.endswith("-state.json"):  # a lane's; other tools use this ending too
        return "cymatix_pid" in _read_json(path)
    return (name in _selection_names() or name == "state.json"
            or _LAUNCHER_LOGS.fullmatch(name) is not None
            or re.fullmatch(r"state_.+\.tmp", name) is not None)


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _mentions_us(path: Path) -> bool:
    try:
        raw = path.read_bytes().replace(b"\0", b"")  # UTF-16 reads the same without the zeros
    except OSError:
        return True
    return b"cymatix-context" in raw


def _same(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _desktop_user_data(roots: Roots) -> Path:
    if roots.platform == "win32":
        return Path(roots.appdata or roots.home / "AppData" / "Roaming") / "Cymatix"
    if roots.platform == "darwin":
        return roots.home / "Library" / "Application Support" / "Cymatix"
    return roots.home / ".config" / "Cymatix"


def nssm_service_state() -> str:
    """``"present"``, ``"absent"`` or ``"unknown"``. Windows only."""
    try:
        done = subprocess.run([processes.system_program("sc.exe"), "query", NSSM_SERVICE],
                              capture_output=True, check=False, timeout=15,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    # 1060: the specified service does not exist as an installed service.
    return {0: "present", 1060: "absent"}.get(done.returncode, "unknown")


def read_shortcut_target(link: Path) -> Optional[str]:
    """Where a Windows .lnk points, or None when that can't be read."""
    if sys.platform != "win32":
        return None
    script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
              "(New-Object -ComObject WScript.Shell).CreateShortcut($env:CYMATIX_LNK).TargetPath")
    try:
        done = subprocess.run(
            [processes.system_program(processes.POWERSHELL), "-NoProfile", "-NonInteractive",
             "-Command", script],
            capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=30,
            env={**os.environ, "CYMATIX_LNK": str(link)},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("could not read shortcut %s: %s", link, exc)
        return None
    return done.stdout.strip() or None


# ── the list ──────────────────────────────────────────────────────────


def collect(
    roots: Roots, *, config: CymatixConfig, kind: InstallKind, delete_data: bool = False,
    workspaces: Sequence[Path] = (), procs: Optional[Sequence[CymatixProc]] = None,
    token_store: Any = None,
    shortcut_target: Callable[[Path], Optional[str]] = read_shortcut_target,
) -> Footprint:
    c = _Collector(roots, config, kind, delete_data, workspaces)
    if procs is None:
        procs = processes.find(roots, c.ports())
    entries, problems = mcp_entries.find_entries(roots, workspaces)
    c.find_other_install(entries, procs)

    c.processes(procs)
    c.service()
    c.mcp(entries, problems)
    c.skills()
    c.shortcuts(shortcut_target)
    c.plugins()
    c.account(token_store)
    c.telemetry()
    c.state()
    c.stores()
    c.vaults()
    c.config_file()
    c.leftovers()
    c.add("package", removal_command(kind, sys.executable), "manual")
    return Footprint(_without_nested(c.items), c.other, () if c.other else _own_folders(roots))


def _own_folders(roots: Roots) -> Tuple[Path, ...]:
    """Folders only Cymatix makes, innermost first."""
    lanes = [lane for lane in _children(roots.state / "lanes") if lane.is_dir()]
    out = [folder for lane in lanes for folder in (lane / "shared", lane)]
    out += [roots.state / "lanes", roots.state / "shared", roots.state / "launcher", roots.state,
            roots.plugin_dir.parent, roots.observability.parent]
    if roots.plugin_dir.parent.parent.name == "cymatix":  # Windows repeats the name
        out.append(roots.plugin_dir.parent.parent)
    return tuple(out)


def _without_nested(items: List[Item]) -> List[Item]:
    """Never remove a folder that holds something listed as kept."""
    kept = [p for i in items if i.action == "keep" for p in i.paths]
    out = []
    for item in items:
        if item.action == "remove" and item.kind != "mcp" and any(
                k != p and is_inside(k, p) for p in item.paths for k in kept):
            item = replace(item, action="keep", reason="holds something that is kept")
        out.append(item)
    return out
