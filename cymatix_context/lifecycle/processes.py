"""Find Cymatix processes, say which install they belong to, and stop them.

``psutil`` is optional. Without it only servers can be found, by asking
``/health`` on the configured ports. The ports are asked with psutil too: a
server running as another user (an NSSM service, say) hides its command line.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from .mcp_entries import is_inside, program_stem
from .roots import Roots

log = logging.getLogger("cymatix.lifecycle.processes")

SERVER_APP = "cymatix_context._asgi:app"
_PYTHON_RE = re.compile(r"^(python|pythonw|pypy|py)[0-9.]*$")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TERM_GRACE_S = 3.0


@dataclass(frozen=True)
class RawProc:
    pid: int
    ppid: Optional[int]
    exe: str                  # the program as it was started, where known
    cmdline: Tuple[str, ...]


@dataclass(frozen=True)
class CymatixProc:
    pid: int                  # 0: something answered on the port but gave no pid
    kind: str                 # "launcher" | "server" | "mcp" | "telemetry"
    owner: str                # "this" | "other" | "unknown"
    port: Optional[int] = field(default=None, compare=False)
    cmdline: Tuple[str, ...] = field(default=(), compare=False)


# ── listing ───────────────────────────────────────────────────────────


def _psutil():
    try:
        import psutil
    except ImportError:
        return None
    return psutil


def have_psutil() -> bool:
    return _psutil() is not None


def _started_as(proc, psutil, cmdline: Sequence[str]) -> str:
    """The program path the process was started with.

    On Linux ``exe()`` follows a virtual environment's python to the system
    one, so prefer the command line, looking a bare name up on the PATH the
    process itself has.
    """
    program = cmdline[0] if cmdline else ""
    if os.path.isabs(program):
        return program
    if program:
        try:
            found = shutil.which(program, path=proc.environ().get("PATH") or os.defpath)
        except (psutil.Error, OSError, RuntimeError):
            found = None
        if found and os.path.isabs(found):
            return found
    try:
        return proc.exe() or program
    except (psutil.Error, OSError):
        return program


def _parent_map(psutil) -> Optional[Dict[int, int]]:
    """pid -> parent pid, in one call. On Windows every ``ppid()`` rebuilds
    this map, which takes about 10 s for 650 processes. The function is
    private to psutil, so None means: ask one by one."""
    try:
        return dict(psutil._ppid_map())
    except Exception:  # noqa: BLE001 - private API; any change means "not available"
        log.debug("psutil has no usable parent map", exc_info=True)
        return None


def iter_processes() -> Optional[List[RawProc]]:
    """Every process we may read, or None without psutil."""
    psutil = _psutil()
    if psutil is None:
        return None
    out = []
    parents = _parent_map(psutil)
    for proc in psutil.process_iter():
        try:
            ppid = proc.ppid() if parents is None else parents.get(proc.pid)
        except (psutil.Error, OSError):
            ppid = None
        try:
            cmdline = tuple(proc.cmdline())
        except (psutil.Error, OSError):
            cmdline = ()
        # Only Python and Cymatix programs need the slower PATH lookup.
        stem = program_stem(cmdline[0]) if cmdline else ""
        if _PYTHON_RE.match(stem) or stem.startswith("cymatix"):
            exe = _started_as(proc, psutil, cmdline)
        else:
            exe = cmdline[0] if cmdline else ""
        out.append(RawProc(proc.pid, ppid, exe, cmdline))
    return out


def _script_kind(stem: str, args: Sequence[str]) -> Optional[str]:
    if stem == "cymatix-server":
        return "server"
    if stem == "cymatix-launcher":
        return "launcher"
    if stem == "cymatix":
        return "mcp" if list(args[:2]) == ["mcp", "serve"] else None
    if stem == "cymatix-engine":
        if args and args[0] in ("launcher", "mcp"):
            return args[0]
        if args and args[0] == "cli":
            return _script_kind("cymatix", args[1:])
    return None


def _module_kind(module: str, args: Sequence[str]) -> Optional[str]:
    if module in ("cymatix_context.launcher", "cymatix_context.launcher.app"):
        return "launcher"
    if module in ("cymatix_context.mcp_server", "cymatix_context.mcp.mcp_server"):
        return "mcp"
    if module in ("cymatix_context.server", "cymatix_context._asgi"):
        return "server"
    if module == "cymatix_context.desktop_entry":
        return _script_kind("cymatix-engine", args)
    if module == "cymatix_context.cli":
        return _script_kind("cymatix", args)
    return None


def classify(p: RawProc, native_otel: Path) -> Optional[str]:
    """What kind of Cymatix process this is, or None when it isn't one."""
    argv = p.cmdline or ((p.exe,) if p.exe else ())
    if not argv:
        return None
    if (os.path.isabs(argv[0]) or argv[0].startswith("/")) and is_inside(argv[0], native_otel):
        return "telemetry"
    stem, args = program_stem(argv[0]), argv[1:]
    is_python = bool(_PYTHON_RE.match(stem))
    if (is_python or stem in ("uvicorn", "cymatix-engine")) and SERVER_APP in args:
        return "server"
    if not is_python:
        return _script_kind(stem, args)
    if "-m" in args[:-1]:
        at = args.index("-m")
        return _module_kind(args[at + 1], args[at + 2:])
    return _script_kind(program_stem(args[0]), args[1:]) if args else None


# ── which install ─────────────────────────────────────────────────────


def _runs_from(p: RawProc, roots: Roots) -> bool:
    """Is its program, or the script Python was given, inside this install?"""
    candidates = [p.exe, *p.cmdline[:1]]
    if len(p.cmdline) > 1 and _PYTHON_RE.match(program_stem(p.cmdline[0])):
        candidates.append(p.cmdline[1])
    return any(os.path.isabs(c) and (is_inside(c, roots.prefix) or is_inside(c, roots.package_root))
               for c in candidates if c)


def _lineage(pid: Optional[int], by_pid: Dict[int, RawProc]) -> List[RawProc]:
    """The process and its parents, nearest first. Safe on a pid loop."""
    out: List[RawProc] = []
    seen: Set[int] = set()
    while pid and pid not in seen and pid in by_pid:
        seen.add(pid)
        out.append(by_pid[pid])
        pid = by_pid[pid].ppid
    return out


def _owner(p: RawProc, by_pid: Dict[int, RawProc], roots: Roots) -> str:
    if any(_runs_from(q, roots) for q in _lineage(p.pid, by_pid)):
        return "this"
    return "other" if os.path.isabs(p.exe) else "unknown"


def _port_of(cmdline: Sequence[str]) -> Optional[int]:
    for flag, value in zip(cmdline, cmdline[1:]):
        if flag == "--port" and value.isdigit():
            return int(value)
    return None


def find(
    roots: Roots, ports: Sequence[int], *, procs: Optional[List[RawProc]] = None,
    own_pid: Optional[int] = None, health: Optional[Callable[[int], Optional[int]]] = None,
) -> List[CymatixProc]:
    """Cymatix processes on this machine, except this one and its parents."""
    if procs is None:
        procs = iter_processes()
    own_pid = os.getpid() if own_pid is None else own_pid
    by_pid = {p.pid: p for p in procs or []}
    skip = {own_pid, *(p.pid for p in _lineage(own_pid, by_pid))}

    found: Dict[int, CymatixProc] = {}
    for p in procs or []:
        kind = classify(p, roots.native_otel) if p.pid not in skip else None
        if kind:
            port = _port_of(p.cmdline) if kind == "server" else None
            found[p.pid] = CymatixProc(p.pid, kind, _owner(p, by_pid, roots), port, p.cmdline)

    out = list(found.values())
    unique = list(dict.fromkeys(ports))
    if unique:
        with ThreadPoolExecutor(max_workers=min(8, len(unique))) as pool:
            answers = list(pool.map(health or probe_health, unique))
        for port, pid in zip(unique, answers):
            if pid is None or pid in skip:
                continue
            if pid in found:
                out = [replace(q, port=port) if q.pid == pid else q for q in out]
            else:
                out.append(CymatixProc(pid, "server", "unknown", port))
    return out


def probe_health(port: int) -> Optional[int]:
    """The pid of the server on a loopback port. 0 when one answered without
    saying (``require_auth`` hides it), None when nothing of ours answered."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
    try:
        conn.request("GET", "/health")
        body = json.loads(conn.getresponse().read(1_000_000))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    if not isinstance(body, dict) or "status" not in body:
        return None
    pid = body.get("pid")
    return pid if isinstance(pid, int) and pid > 0 else 0


# ── stopping ──────────────────────────────────────────────────────────


def command_line(pid: int) -> Optional[Tuple[str, ...]]:
    """The live command line of *pid*; None when it is gone or unreadable."""
    psutil = _psutil()
    if psutil is None:
        return None
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return tuple(proc.cmdline())
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError):
        return ()


def _children(pid: int) -> List[int]:
    psutil = _psutil()
    if psutil is None:
        return []
    try:
        return [c.pid for c in psutil.Process(pid).children(recursive=True)]
    except (psutil.Error, OSError):
        return []


def kill(pid: int) -> None:
    """Stop *pid* and its children. Never the process group: a server started
    from a shell may share one with the shell."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                       check=False, timeout=30, creationflags=_NO_WINDOW)
        return
    pids = [pid, *_children(pid)]
    _signal_all(pids, signal.SIGTERM)
    deadline = time.monotonic() + _TERM_GRACE_S
    while time.monotonic() < deadline:
        if not any(_exists(p) for p in pids):
            return
        time.sleep(0.1)
    _signal_all(pids, signal.SIGKILL)


def _signal_all(pids: Sequence[int], sig: int) -> None:
    denied = None
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            denied = exc
    if denied is not None:
        raise denied


def _exists(pid: int) -> bool:
    if have_psutil():
        return command_line(pid) is not None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _still_there(proc: CymatixProc) -> bool:
    """Is it the same process we listed? A pid can be reused in between.
    One that exists but can't be read counts as still there."""
    if proc.cmdline:
        return command_line(proc.pid) in (proc.cmdline, ())
    return proc.port is not None and probe_health(proc.port) == proc.pid


def stop(proc: CymatixProc, *, timeout: float = 10.0) -> Optional[str]:
    """Stop one process. None on success, otherwise why it failed."""
    if proc.pid <= 0:
        return f"the server on port {proc.port} did not say which process it is"
    if not _still_there(proc):
        return None
    if proc.cmdline and command_line(proc.pid) == ():
        return f"pid {proc.pid} can no longer be read, so it was left alone"
    try:
        kill(proc.pid)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not stop pid {proc.pid}: {exc}"
    deadline = time.monotonic() + timeout
    while _still_there(proc):
        if time.monotonic() >= deadline:
            return f"pid {proc.pid} is still running"
        time.sleep(0.1)
    return None
