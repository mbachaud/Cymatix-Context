"""Carry out a footprint, then list again to check nothing was left.

Every item is its own step: a failure is recorded and the rest goes on. The
one exception is that nothing a process still uses is deleted after stopping
that process failed.
"""
from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, List, Optional, Set

from . import processes
from .footprint import Footprint, Item, is_link, present
from .mcp_entries import RECORD_FILENAME, remove_entry
from .processes import CymatixProc

log = logging.getLogger("cymatix.lifecycle.uninstall")

_STOP_ORDER = ("launcher", "server", "telemetry", "mcp")
_REMOVE_ORDER = ("skill", "host-plugin", "shortcut", "plugins", "account", "telemetry",
                 "state", "store", "trace", "vault")
# What a process that would not stop may still be using.
_USES = {
    "launcher": {"plugins", "state", "store", "trace", "vault"},
    "server": {"plugins", "state", "store", "trace", "vault"},
    "telemetry": {"telemetry"},
}


@dataclass
class Report:
    done: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    kept: List[Item] = field(default_factory=list)
    manual: List[Item] = field(default_factory=list)
    unchecked: List[Item] = field(default_factory=list)

    def exit_code(self) -> int:
        return 1 if self.failed or any(i.blocking for i in self.unchecked) else 0


# ── deleting ──────────────────────────────────────────────────────────


def _retry_writable(func: Callable, path: str) -> Optional[OSError]:
    """Windows refuses to delete read-only files; clear the flag and retry."""
    try:
        if not is_link(Path(path)):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError as exc:
        return exc
    return None


def remove_path(path: Path) -> List[str]:
    """Delete a file or folder; returns what could not be deleted.

    Refuses a link, which means the path changed after it was listed. Links
    inside a folder are deleted as links; what they point to is not touched.
    """
    if not present(path):
        return []
    if is_link(path) or is_link(path.parent):
        return [f"{path}: is a link now, so it was left alone"]
    problems: List[str] = []

    def failed(func: Callable, name: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        left = exc
        if sys.platform == "win32" and func in (os.unlink, os.rmdir):
            left = _retry_writable(func, name)
        # A folder that is only non-empty because of a file we already named
        # adds nothing.
        if left is not None and not (problems and func is os.rmdir):
            problems.append(f"{name}: {getattr(left, 'strerror', None) or left}")

    if path.is_dir():
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=failed)
        else:
            shutil.rmtree(path, onerror=lambda f, p, info: failed(f, p, info[1]))
    else:
        try:
            os.unlink(path)
        except OSError as exc:
            failed(os.unlink, str(path), exc)
    return problems


def _prune(folders: List[Path]) -> None:
    """Drop folders we emptied. ``rmdir`` never removes one with contents."""
    for folder in folders:
        if is_link(folder):
            continue
        try:
            folder.rmdir()
        except OSError:
            log.debug("left %s in place", folder)


# ── the run ───────────────────────────────────────────────────────────


class _Run:
    def __init__(self, stop, token_store, run, on_step) -> None:
        self.stop, self.token_store = stop, token_store
        self.run, self.on_step = run, on_step
        self.report = Report()
        self.protected: Set[str] = set()
        self.failed_labels: Set[str] = set()

    def ok(self, message: str) -> None:
        self.report.done.append(message)
        self.on_step(message)

    def fail(self, item: Item, message: str) -> None:
        self.report.failed.append(message)
        self.failed_labels.add(item.label)
        self.on_step(f"FAILED: {message}")

    # -- services ----------------------------------------------------------

    def _command(self, cmd: List[str]) -> Optional[str]:
        """None when it worked or the program does not exist here."""
        try:
            done = self.run(cmd, capture_output=True, text=True, errors="replace", check=False,
                            timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except FileNotFoundError:
            return None
        except (OSError, subprocess.SubprocessError) as exc:
            return str(exc)
        if done.returncode == 0:
            return None
        return (done.stderr or done.stdout or f"exit code {done.returncode}").strip()

    def service(self, item: Item) -> None:
        [unit] = item.paths
        systemd = unit.suffix == ".service"
        if systemd:
            problem = self._command(["systemctl", "--user", "disable", "--now", unit.name])
            if problem:
                self.fail(item, f"could not disable {unit.name}: {problem}")
                return
        else:
            # An agent that isn't loaded makes this fail, which is fine. One
            # that is still running shows up in the final check.
            problem = self._command(["launchctl", "unload", str(unit)])
            if problem:
                log.info("launchctl unload %s: %s", unit, problem)
        self.files(item)
        if systemd:
            problem = self._command(["systemctl", "--user", "daemon-reload"])
            if problem:
                log.warning("systemctl daemon-reload: %s", problem)

    # -- processes ---------------------------------------------------------

    def stop_all(self, items: List[Item], kinds=_STOP_ORDER) -> None:
        for kind in kinds:
            for item in items:
                proc = item.ref
                if item.action != "stop" or not isinstance(proc, CymatixProc) or proc.kind != kind:
                    continue
                problem = self.stop(proc)
                if problem:
                    self.fail(item, f"{item.label}: {problem}")
                    self.protected |= _USES.get(kind, set())
                else:
                    self.ok(f"stopped {item.label}")

    # -- removing ----------------------------------------------------------

    def entry(self, item: Item) -> bool:
        result = remove_entry(item.ref)
        if not result.ok:
            self.fail(item, result.message)
            return False
        self.ok(result.message)
        if result.backup is not None:
            self.on_step(f"  previous file backed up to {result.backup}")
        return True

    def account(self, item: Item) -> None:
        from ..plugins.account import EMAIL_KEY, TOKEN_KEY, KeyringTokenStore
        store = self.token_store if self.token_store is not None else KeyringTokenStore()
        try:
            for key in (TOKEN_KEY, EMAIL_KEY):
                if store.get(key) is not None:
                    store.delete(key)
        except Exception as exc:  # noqa: BLE001 - keyring backends raise anything
            self.fail(item, f"could not delete the {item.label}: {exc}")
            return
        self.ok(f"removed {item.label}")

    def files(self, item: Item, skip: Set[str] = frozenset()) -> None:
        problems = [p for path in item.paths if path.name not in skip for p in remove_path(path)]
        if problems:
            self.fail(item, f"could not remove {item.label}: " + "; ".join(problems))
        else:
            self.ok(f"removed {item.label}")


def execute(
    fp: Footprint, *, recollect: Callable[[], Footprint],
    stop: Callable[[CymatixProc], Optional[str]] = processes.stop, token_store: Any = None,
    run: Callable[..., Any] = subprocess.run, on_step: Callable[[str], None] = print,
) -> Report:
    r = _Run(stop, token_store, run, on_step)

    # Nothing may restart what we stop, so the login service goes first.
    for item in fp.items:
        if item.kind == "service" and item.action == "remove":
            r.service(item)
    r.stop_all(fp.items)
    if any(i.kind == "process" and i.blocking for i in fp.items):
        r.protected |= _USES["server"]

    entries = [i for i in fp.items if i.kind == "mcp" and i.action == "remove"]
    all_entries_gone = all([r.entry(item) for item in entries])
    if entries or any(isinstance(i.ref, CymatixProc) and i.ref.kind == "mcp" for i in fp.items):
        # A chat host may have restarted its process while its entry was there.
        again = [i for i in recollect().items if i.label not in r.failed_labels]
        r.stop_all(again, kinds=("mcp",))

    # Without the record, a retry could not find a project's config again.
    keep_record = set() if all_entries_gone else {RECORD_FILENAME}
    for kind in _REMOVE_ORDER:
        for item in fp.items:
            if item.kind != kind or item.action != "remove":
                continue
            if kind in r.protected:
                r.fail(item, f"left {item.label} alone: a process that uses it is still running")
            elif kind == "account":
                r.account(item)
            else:
                r.files(item, skip=keep_record if kind == "state" else frozenset())
    _prune([p.parent for i in fp.items if i.action == "remove" and i.kind in ("skill", "trace")
            for p in i.paths] + list(fp.prune))

    after = recollect()
    for item in after.items:
        if item.action in ("stop", "remove") and item.label not in r.failed_labels:
            r.fail(item, f"still there: {item.label}")
    r.report.kept = [i for i in after.items if i.action == "keep"]
    r.report.manual = [i for i in after.items if i.action == "manual"]
    # We may just have removed the evidence (the plugin folder, for the token).
    evident = {i.label for i in fp.items if i.blocking}
    r.report.unchecked = [replace(i, blocking=i.blocking or i.label in evident)
                          for i in after.items if i.action == "unchecked"]
    return r.report
