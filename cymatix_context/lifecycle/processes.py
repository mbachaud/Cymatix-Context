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

from .mcp_entries import belongs_to, is_inside, program_stem
from .roots import Roots

log = logging.getLogger("cymatix.lifecycle.processes")

SERVER_APP = "cymatix_context._asgi:app"
_PYTHON_RE = re.compile(r"^(python|pythonw|pypy|py)[0-9.]*$")
_FRAMEWORK = "/Python.app/Contents/MacOS/"  # says nothing about which environment runs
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
    owner: str                # "this" | "other" | "unknown" | "parent" (it started us)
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
    if _FRAMEWORK in program:
        # macOS framework builds re-launch themselves through Python.app and
        # note the path they were really started as here.
        try:
            return proc.environ().get("__PYVENV_LAUNCHER__") or ""
        except (psutil.Error, OSError, RuntimeError):
            return ""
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
    if stem in ("cymatix", "cymatix-rs") and args and args[0] in ("serve", "launcher"):
        return "server" if args[0] == "serve" else "launcher"
    if stem in ("cymatix", "cymatix-rs"):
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
    return any(belongs_to(c, env) for c in candidates
               if c and os.path.isabs(c) and _FRAMEWORK not in c
               for env in (roots.prefix, roots.package_root))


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
    """Ours when it, or a Cymatix process that started it, runs from here.

    Other parents say nothing: with a system-wide Python, the whole desktop
    session runs from the same prefix.
    """
    kind = classify(p, roots.native_otel)
    for q in _lineage(p.pid, by_pid):
        if classify(q, roots.native_otel) and _runs_from(q, roots):
            return "this"
    # A Windows command stub can sit outside the environment it starts.
    if program_stem(p.cmdline[0] if p.cmdline else p.exe).startswith("cymatix") and any(
            q.ppid == p.pid and classify(q, roots.native_otel) == kind and _runs_from(q, roots)
            for q in by_pid.values()):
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
    """Cymatix processes on this machine, except this one. Those that started
    this command are marked ``parent``: they must not be stopped from here."""
    if procs is None:
        procs = iter_processes()
    own_pid = os.getpid() if own_pid is None else own_pid
    by_pid = {p.pid: p for p in procs or []}
    skip = {own_pid, *(p.pid for p in _lineage(own_pid, by_pid))}

    found: Dict[int, CymatixProc] = {}
    for p in procs or []:
        kind = classify(p, roots.native_otel) if p.pid != own_pid else None
        if kind:
            port = _port_of(p.cmdline) if kind == "server" else None
            owner = "parent" if p.pid in skip else _owner(p, by_pid, roots)
            found[p.pid] = CymatixProc(p.pid, kind, owner, port, p.cmdline)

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
                out.append(_server_on_port(pid, port, roots))
    return out


def _server_on_port(pid: int, port: int, roots: Roots) -> CymatixProc:
    """The server a port reported, if that pid really is one.

    Whatever listens there picks the pid it reports, so a pid whose command
    line is not a Cymatix server, or can't be read, is never used: it becomes
    pid 0, which ``stop`` refuses.
    """
    cmdline = (command_line(pid) or ()) if pid else ()
    program = cmdline[0] if cmdline else ""
    p = RawProc(pid, None, "" if _FRAMEWORK in program else program, cmdline)
    if classify(p, roots.native_otel) != "server":
        return CymatixProc(0, "server", "unknown", port)
    return CymatixProc(pid, "server", _owner(p, {pid: p}, roots), port, cmdline)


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
    return pid if type(pid) is int and pid > 0 else 0


# ── stopping ──────────────────────────────────────────────────────────


def system_program(name: str) -> str:
    """Full path of a Windows system program, so a file of the same name in
    the current folder is never run instead."""
    import ctypes
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260)
    return os.path.join(buf.value, name)


POWERSHELL = r"WindowsPowerShell\v1.0\powershell.exe"


def _split_windows(line: str) -> Tuple[str, ...]:
    import ctypes
    from ctypes import wintypes
    count = ctypes.c_int()
    split = ctypes.windll.shell32.CommandLineToArgvW
    split.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    split.restype = ctypes.POINTER(wintypes.LPWSTR)
    argv = split(line, ctypes.byref(count))
    if not argv:
        return ()
    try:
        return tuple(argv[i] for i in range(count.value))
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(argv)


def _command_line_without_psutil(pid: int) -> Optional[Tuple[str, ...]]:
    try:
        if sys.platform == "win32":
            done = subprocess.run(
                [system_program(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command",
                 "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                 f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
                 "if ($p) { 'found ' + $p.CommandLine }"],
                capture_output=True, encoding="utf-8", errors="replace", check=True,
                timeout=30, creationflags=_NO_WINDOW)
            line = done.stdout.strip()
            return _split_windows(line[6:]) if line[6:] else (() if line else None)
        if sys.platform.startswith("linux"):
            stat = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
            if stat.rpartition(")")[2].split()[:1] == ["Z"]:
                return None
            raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
            return tuple(os.fsdecode(a) for a in raw.rstrip(b"\0").split(b"\0") if a)
        done = subprocess.run(["/bin/ps", "-ww", "-o", "stat=,command=", "-p", str(int(pid))],
                              capture_output=True, encoding="utf-8", errors="replace",
                              check=False, timeout=30)
        words = done.stdout.split()
        return tuple(words[1:]) if words and not words[0].startswith("Z") else None
    except (FileNotFoundError, ProcessLookupError):
        return None if sys.platform.startswith("linux") else ()
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("could not read the command line of pid %d: %s", pid, exc)
        return ()


def command_line(pid: int) -> Optional[Tuple[str, ...]]:
    """The live command line of *pid*: None when it is gone, () when it is
    there but can't be read."""
    psutil = _psutil()
    if psutil is None:
        return _command_line_without_psutil(pid)
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return tuple(proc.cmdline())
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError):
        return ()


def _helpers(proc, psutil) -> list:
    """The children that belong to a Cymatix process: Python, our commands and
    the Headroom proxy. Not everything below it does. The launcher opens the
    dashboard in a browser, and that browser can end up as its child."""
    out = []
    for child in proc.children():
        try:
            stem = program_stem(child.name())
            if _PYTHON_RE.match(stem) or stem.startswith(("cymatix", "headroom", "uvicorn")):
                out += [child, *_helpers(child, psutil)]
        except psutil.NoSuchProcess:
            continue
    return out


def kill(pid: int) -> None:
    """Stop *pid* and its helpers. Never the whole tree or process group:
    either can hold programs that are not ours."""
    psutil = _psutil()
    if psutil is None:
        if sys.platform == "win32":
            subprocess.run([system_program("taskkill.exe"), "/F", "/PID", str(pid)],
                           capture_output=True, check=False, timeout=30, creationflags=_NO_WINDOW)
        else:
            _kill_one_posix(pid)
        return
    # Process objects remember the start time, so a pid that is reused during
    # the grace period is never signalled.
    try:
        target = psutil.Process(pid)
        procs = [target, *_helpers(target, psutil)]
        for proc in procs:
            try:
                proc.terminate()
            except psutil.NoSuchProcess:
                continue
        _gone, alive = psutil.wait_procs(procs, timeout=_TERM_GRACE_S)
        for proc in alive:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                continue
    except psutil.NoSuchProcess:
        return
    except psutil.Error as exc:
        raise OSError(str(exc)) from exc


def _kill_one_posix(pid: int) -> None:
    before = command_line(pid)
    try:
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + _TERM_GRACE_S
        while time.monotonic() < deadline:
            if command_line(pid) != before:
                return
            time.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


def stop(proc: CymatixProc, *, timeout: float = 10.0) -> Optional[str]:
    """Stop one process. None on success, otherwise why it failed.

    The command line is compared again right before the kill, because a pid
    can be reused after it was listed.
    """
    if proc.pid <= 0:
        return f"could not tell which process serves port {proc.port}"
    if proc.owner == "parent":
        return f"pid {proc.pid} started this command, so it was left alone"
    if not proc.cmdline:
        return f"could not check what pid {proc.pid} is, so it was left alone"
    now = command_line(proc.pid)
    if now == ():
        return f"pid {proc.pid} can no longer be read, so it was left alone"
    if now != proc.cmdline:
        return None
    try:
        kill(proc.pid)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not stop pid {proc.pid}: {exc}"
    deadline = time.monotonic() + timeout
    while command_line(proc.pid) in (proc.cmdline, ()):
        if time.monotonic() >= deadline:
            return f"pid {proc.pid} is still running"
        time.sleep(0.1)
    return None
