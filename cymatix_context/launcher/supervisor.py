"""
Supervisor — manages the cymatix child process lifecycle.

Responsibilities:
    - Start a new cymatix uvicorn process with the user's configured port
    - Stop it gracefully via the restart protocol (announce → kill → wait)
    - Restart (stop + start)
    - Adopt an already-running cymatix from state file (PID + command-line match)
    - Cross-platform process tree kill (taskkill /F /T on Windows, killpg on POSIX)

Never imports cymatix_context.server directly — all communication with the
supervised cymatix is over HTTP at http://127.0.0.1:{port}.
"""

from __future__ import annotations

import logging
import ntpath
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

import httpx

from .state import StateStore

log = logging.getLogger("cymatix.launcher.supervisor")


class SupervisorError(Exception):
    """Base class for supervisor failures."""


class AlreadyRunning(SupervisorError):
    pass


class NotRunning(SupervisorError):
    pass


class StartupTimeout(SupervisorError):
    pass


class ShutdownTimeout(SupervisorError):
    pass


def _is_windows() -> bool:
    return sys.platform == "win32"


def stop_on_quit(supervisor: "CymatixSupervisor", reason: str) -> bool:
    """Launcher-quit stop policy: stop cymatix ONLY if this launcher spawned it.

    Adopted instances (started outside the launcher — a dev shell, a
    service, another launcher) survive Quit; we log what is left running
    instead of surprise-killing it. Same convention the Headroom
    supervisor and the FastAPI lifespan shutdown already enforce via
    ``owns_process()``.

    Returns True iff a stop was issued. Never raises — quit paths must
    not block on a failed stop.
    """
    try:
        if not supervisor.is_running():
            return False
        if not supervisor.owns_process():
            log.info(
                "Quit: leaving adopted cymatix running on port %s (pid=%s — "
                "it was started outside the launcher)",
                supervisor.cymatix_port, supervisor.get_pid(),
            )
            return False
        supervisor.stop(reason=reason)
        return True
    except Exception:
        log.warning("Quit: cymatix stop failed (continuing)", exc_info=True)
        return False


def _port_is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        try:
            s.connect((host, port))
        except (ConnectionRefusedError, OSError):
            return True
        return False


class CymatixSupervisor:
    """Lifecycle manager for one cymatix child process."""

    def __init__(
        self,
        store: StateStore,
        cymatix_host: str = "127.0.0.1",
        cymatix_port: int = 11437,
        python_executable: Optional[str] = None,
        cymatix_log_path: Optional[Path] = None,
        extra_env: Optional[dict] = None,
        cwd: Optional[str] = None,
        command: Optional[List[str]] = None,
    ) -> None:
        self.store = store
        # A lane served by another program (cymatix-rs): its whole command
        # line. None = the Python server.
        self._program_command = command
        # Lane engine tree (a worktree serving another engine build); None =
        # the repo-root default in _cwd().
        self._cwd_override = cwd
        self.cymatix_host = cymatix_host
        self.cymatix_port = cymatix_port
        # v0.7.0 dev-mode: per-instance environment overlay (e.g. the
        # bench supervisor pins CYMATIX_GENOME_PATH to the bench genome
        # without touching the launcher process env that the MAIN cymatix
        # inherits). None = inherit parent env untouched.
        self.extra_env = dict(extra_env) if extra_env else None
        self.python_executable = python_executable or sys.executable
        self.cymatix_log_path = cymatix_log_path or (
            Path.home() / ".cymatix" / "launcher" / "cymatix.log"
        )
        self.cymatix_log_path.parent.mkdir(parents=True, exist_ok=True)
        # Import psutil lazily so the module can be imported even when the
        # [launcher] extra is not installed.
        self._psutil = None
        # Telemetry — stashed by start/stop/restart on failure, cleared on success.
        self._last_error: Optional[str] = None
        self._last_error_at: Optional[float] = None
        self._last_error_operation: Optional[str] = None
        # True iff the most recent start() returned a pid for a process that
        # did not answer /stats within the wait timeout. Read by REST callers
        # (closes #72) so a hung backend doesn't look like "ok pid=42".
        self._last_start_pending: bool = False
        self._owns_cymatix_process = False
        # Tracked Popen handle — used for POSIX zombie reap via poll().
        # Windows reaps through taskkill; POSIX needs a wait() sibling call.
        self._proc: Optional[subprocess.Popen] = None

    def _get_psutil(self):
        if self._psutil is None:
            try:
                import psutil  # type: ignore
                self._psutil = psutil
            except ImportError as e:
                raise SupervisorError(
                    "psutil is required. Install with: pip install cymatix-context[launcher]"
                ) from e
        return self._psutil

    # ── command construction ───────────────────────────────────────

    def _command(self) -> List[str]:
        if getattr(self, "_program_command", None):
            return list(self._program_command)
        return [
            self.python_executable,
            "-m",
            "uvicorn",
            "cymatix_context._asgi:app",
            "--host",
            self.cymatix_host,
            "--port",
            str(self.cymatix_port),
        ]

    def _is_ours(self, cmdline: List[str]) -> bool:
        """Whether this command line is a server this supervisor would run:
        the Python one, or this lane's own program on this lane's port. The
        Rust launcher serves a lane without a program with cymatix-rs."""
        program = getattr(self, "_program_command", None)
        port = ("--port", str(self.cymatix_port))
        if not program:
            name = ntpath.basename(cmdline[0]).lower().removesuffix(".exe") if cmdline else ""
            is_rust = name in ("cymatix", "cymatix-rs") and cmdline[1:2] == ["serve"] and port in zip(cmdline, cmdline[1:])
            return is_rust or any("cymatix_context._asgi:app" in part for part in cmdline)
        return (
            [os.path.normcase(part) for part in cmdline[:2]]
            == [os.path.normcase(part) for part in program[:2]]
            and port in zip(cmdline, cmdline[1:])
        )

    # ── liveness checks ────────────────────────────────────────────

    def is_running(self) -> bool:
        """Return True if a tracked cymatix process is alive and responsive."""
        # POSIX zombie reap: non-blocking poll() retires a dead child so it
        # doesn't accumulate as <defunct> in ps. No-op on a live process.
        if self._proc is not None:
            try:
                self._proc.poll()
            except Exception:
                log.warning("Popen.poll() failed", exc_info=True)
        pid = self.store.state.cymatix_pid
        if pid is None:
            self._owns_cymatix_process = False
            return False
        psutil = self._get_psutil()
        if not psutil.pid_exists(pid):
            log.info("Stored cymatix PID %d is dead; clearing state", pid)
            self.store.clear_cymatix()
            self._owns_cymatix_process = False
            return False
        # PID exists — verify it's actually our uvicorn process.
        try:
            proc = psutil.Process(pid)
            cmdline = proc.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            self.store.clear_cymatix()
            self._owns_cymatix_process = False
            return False
        if not self._is_ours(cmdline):
            log.warning(
                "PID %d exists but command line doesn't match cymatix uvicorn; clearing state",
                pid,
            )
            self.store.clear_cymatix()
            self._owns_cymatix_process = False
            return False
        return True

    def get_pid(self) -> Optional[int]:
        return self.store.state.cymatix_pid if self.is_running() else None

    def get_uptime_s(self) -> Optional[float]:
        if not self.is_running():
            return None
        start = self.store.state.cymatix_start_time
        if start is None:
            return None
        return max(0.0, time.time() - start)

    # ── telemetry ──────────────────────────────────────────────────

    def get_last_error(self) -> Optional[dict]:
        """Return the last failed operation + message, or None if no error.

        Cleared on successful start/stop/restart. Structure:
            {"operation": "start" | "stop" | "restart", "message": str, "at": float}
        """
        if self._last_error is None:
            return None
        return {
            "operation": self._last_error_operation,
            "message": self._last_error,
            "at": self._last_error_at,
        }

    @property
    def last_start_pending(self) -> bool:
        """True iff the most recent ``start()`` returned a pid for a process
        that did not answer ``/stats`` within the wait timeout. PR #68 made
        cold-start /stats timeout non-fatal (the spawned proc is left running
        for the tray's next poll); this flag lets REST callers detect the
        "alive but not ready" state so they don't report success on a hung
        backend (closes #72). Reset to False on the next start() success or
        adoption path."""
        return self._last_start_pending

    def _record_error(self, operation: str, message: str) -> None:
        self._last_error = message
        self._last_error_at = time.time()
        self._last_error_operation = operation

    def _clear_error(self) -> None:
        self._last_error = None
        self._last_error_at = None
        self._last_error_operation = None

    def owns_process(self) -> bool:
        """Return True if this launcher instance spawned the tracked Cymatix."""
        return self._owns_cymatix_process

    # ── orphan detection ───────────────────────────────────────────

    def find_orphan_cymatix(self) -> Optional[int]:
        """Scan for an unmanaged cymatix uvicorn process on the configured port.

        Uses psutil's process-wide connection table to find the listener
        on cymatix_host:cymatix_port, then walks up to the uvicorn parent
        process whose command line matches cymatix_context._asgi:app.

        Returns the uvicorn **parent** PID (the one ``subprocess.Popen``
        would hand us if we'd started cymatix ourselves), or None if no
        matching orphan is found.

        Never raises — returns None on any psutil failure.
        """
        try:
            psutil = self._get_psutil()
        except SupervisorError:
            return None

        # Step 1: find the PID listening on cymatix_port.
        listener_pid: Optional[int] = None
        try:
            for conn in psutil.net_connections(kind="tcp"):
                if (
                    conn.status == "LISTEN"
                    and conn.laddr
                    and conn.laddr.port == self.cymatix_port
                    and conn.pid is not None
                ):
                    listener_pid = conn.pid
                    break
        except (psutil.AccessDenied, PermissionError):
            log.debug("Orphan scan: net_connections denied (need admin?)", exc_info=True)
            return None
        except Exception:
            log.debug("Orphan scan: net_connections failed", exc_info=True)
            return None

        if listener_pid is None:
            return None

        # Step 2: verify the listener is actually a cymatix uvicorn process.
        try:
            listener_proc = psutil.Process(listener_pid)
            listener_cmdline = listener_proc.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None

        if not self._is_ours(listener_cmdline):
            log.debug(
                "Orphan scan: PID %d listens on %d but is not cymatix (%r)",
                listener_pid, self.cymatix_port, listener_cmdline[:3],
            )
            return None

        # Step 3: walk up to the uvicorn parent (matches what subprocess.Popen
        # would hand us for our own spawned cymatix). On Windows the listener
        # is typically the worker (uvicorn spawns a child process); its
        # parent is the top-level uvicorn entrypoint.
        try:
            parent = listener_proc.parent()
            if parent is not None:
                parent_cmdline = parent.cmdline()
                if self._is_ours(parent_cmdline):
                    return parent.pid
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

        # Parent doesn't match (or we couldn't read it) — track the listener itself.
        return listener_pid

    # ── lifecycle ──────────────────────────────────────────────────

    def start(self, wait_ready: bool = True, timeout: float = 90.0) -> int:
        """Spawn a new cymatix uvicorn subprocess, or adopt an existing one.

        If the port is occupied by another cymatix uvicorn process (e.g.
        started outside the launcher by a developer's bash shell), the
        start path adopts that process instead of failing. Only when
        the port is occupied by a *non-cymatix* process does start() raise.
        """
        if self.is_running():
            raise AlreadyRunning(f"cymatix already running (pid={self.get_pid()})")

        if not _port_is_free(self.cymatix_host, self.cymatix_port):
            # Port is busy — check whether it's a cymatix we can adopt.
            orphan_pid = self.find_orphan_cymatix()
            if orphan_pid is not None:
                log.info(
                    "Start: port %d busy with orphan cymatix (pid=%d) — adopting instead",
                    self.cymatix_port, orphan_pid,
                )
                try:
                    psutil = self._get_psutil()
                    proc = psutil.Process(orphan_pid)
                    cmdline = proc.cmdline()
                except Exception:
                    cmdline = self._command()
                self.store.set_cymatix(
                    pid=orphan_pid,
                    command=cmdline,
                    port=self.cymatix_port,
                )
                self._owns_cymatix_process = False
                self._last_start_pending = False
                self._clear_error()
                return orphan_pid

            msg = (
                f"Port {self.cymatix_host}:{self.cymatix_port} is already in use "
                "by a non-cymatix process. Free the port or change --cymatix-port."
            )
            self._record_error("start", msg)
            raise SupervisorError(msg)

        cmd = self._command()
        log.info("Starting cymatix: %s", " ".join(cmd))

        # Per project convention (CLAUDE.md): suppress console window flash on Windows.
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if _is_windows() else 0

        # On POSIX, put the child in a new process group so we can signal
        # the whole tree via killpg.
        preexec_fn = os.setsid if not _is_windows() else None

        # Popen dups the fd internally on both POSIX and Windows, so the
        # parent can close its handle immediately after Popen returns.
        spawn_env = None
        if self.extra_env:
            spawn_env = dict(os.environ)
            spawn_env.update(self.extra_env)
        with open(self.cymatix_log_path, "ab") as log_file:
            proc = subprocess.Popen(
                cmd,
                cwd=self._cwd(),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                preexec_fn=preexec_fn,
                close_fds=True,
                env=spawn_env,
            )

        self._proc = proc
        self.store.set_cymatix(pid=proc.pid, command=cmd, port=self.cymatix_port)
        self._owns_cymatix_process = True

        if wait_ready:
            try:
                self._wait_for_ready(timeout=timeout)
            except StartupTimeout as exc:
                # Cold-start /stats can exceed `timeout` (spaCy + sentence-
                # transformers + 19k-gene genome load on first-boot-of-day).
                # Killing here would force the operator to click Start
                # again from the tray, defeating autostart. Leave the
                # spawned process running and keep state so the tray's
                # periodic is_running()/ping() poll surfaces "starting…"
                # via the disabled Start button until /stats answers.
                log.warning(
                    "Cymatix did not answer /stats within %.0fs (pid=%d still "
                    "running; tray will pick it up on the next refresh): %s",
                    timeout, proc.pid, exc,
                )
                self._record_error("start", str(exc))
                # A Stop during the wait clears the store; reporting "still
                # starting" for a process that is gone would strand the UI.
                self._last_start_pending = self.store.state.cymatix_pid == proc.pid
                return proc.pid

        log.info("Cymatix started (pid=%d)", proc.pid)
        self._last_start_pending = False
        self._clear_error()
        return proc.pid

    def stop(
        self,
        reason: str = "manual stop from launcher",
        announce: bool = True,
        timeout: float = 10.0,
    ) -> None:
        """Announce, wait, kill, wait for port to free up."""
        if not self.is_running():
            self._last_start_pending = False
            raise NotRunning("cymatix is not running")

        pid = self.store.state.cymatix_pid
        assert pid is not None  # narrowed by is_running

        if announce:
            self._announce_restart(reason=reason, expected_downtime_s=int(timeout))
            # Sleep ~750ms so observers see the signal (per restart protocol).
            time.sleep(0.75)

        self.store.record_restart(reason)
        self._kill_tree(pid)

        # Wait for port to free up.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _port_is_free(self.cymatix_host, self.cymatix_port):
                self.store.clear_cymatix()
                self._owns_cymatix_process = False
                self._last_start_pending = False
                log.info("Cymatix stopped (pid=%d)", pid)
                self._clear_error()
                return
            time.sleep(0.2)

        msg = (
            f"Port {self.cymatix_port} did not free up within {timeout}s after kill"
        )
        self._record_error("stop", msg)
        raise ShutdownTimeout(msg)

    def restart(self, reason: str = "manual restart from launcher") -> int:
        try:
            if self.is_running():
                self.stop(reason=reason)
            pid = self.start()
            self._clear_error()
            return pid
        except SupervisorError as exc:
            self._record_error("restart", str(exc))
            raise

    def adopt(self) -> bool:
        """Try to adopt an already-running cymatix.

        Two-stage:
            1. Stored PID in state file → is_running() verifies and returns
            2. Orphan scan → find any cymatix on the configured port and
               adopt it by writing its PID to the state file

        Returns True if a cymatix was adopted by either path, False
        otherwise.
        """
        # Stage 1: stored PID
        if self.is_running():
            # The stored PID may be the child this supervisor just spawned
            # (main() starts cymatix, then the app lifespan re-adopts). That
            # one stays ours, so launcher shutdown still stops it.
            proc = getattr(self, "_proc", None)
            own_child = proc is not None and proc.pid == self.store.state.cymatix_pid
            log.info(
                "%s cymatix via state file (pid=%d, port=%d)",
                "Kept own" if own_child else "Adopted existing",
                self.store.state.cymatix_pid, self.store.state.cymatix_port,
            )
            self._owns_cymatix_process = own_child
            return True

        # Stage 2: orphan scan
        orphan_pid = self.find_orphan_cymatix()
        if orphan_pid is None:
            return False

        # Reconstruct the expected command line so is_running() will
        # validate it. We pull the actual cmdline from psutil rather
        # than synthesizing it — the orphan may have been launched
        # with a slightly different argv order than our _command().
        try:
            psutil = self._get_psutil()
            proc = psutil.Process(orphan_pid)
            cmdline = proc.cmdline()
        except Exception:
            cmdline = self._command()

        self.store.set_cymatix(
            pid=orphan_pid,
            command=cmdline,
            port=self.cymatix_port,
        )
        self._owns_cymatix_process = False
        log.info(
            "Adopted orphan cymatix on %s:%d (pid=%d)",
            self.cymatix_host, self.cymatix_port, orphan_pid,
        )
        return True

    # ── internals ──────────────────────────────────────────────────

    def _cwd(self) -> Optional[str]:
        """Where to run cymatix from — default is the cymatix-context repo root if
        we're inside it, else None (use inherited cwd). A lane's engine tree
        overrides both."""
        override = getattr(self, "_cwd_override", None)
        if override:
            return override
        try:
            here = Path(__file__).resolve()
            # cymatix_context/launcher/supervisor.py → cymatix-context root
            candidate = here.parent.parent.parent
            if (candidate / "pyproject.toml").exists():
                return str(candidate)
        except Exception:
            pass
        return None

    def _announce_restart(self, reason: str, expected_downtime_s: int) -> None:
        """Best-effort announce via cymatix /admin/announce_restart."""
        url = f"http://{self.cymatix_host}:{self.cymatix_port}/admin/announce_restart"
        payload = {
            "actor": "launcher",
            "reason": reason,
            "expected_downtime_s": expected_downtime_s,
        }
        try:
            httpx.post(url, json=payload, timeout=2.0)
        except Exception as exc:
            log.warning("Announce restart failed (continuing anyway): %s", exc)

    def _kill_tree(self, pid: int) -> None:
        """Kill the entire process tree rooted at pid, cross-platform."""
        psutil = self._get_psutil()

        if _is_windows():
            # taskkill /F /T is the reliable path on Windows.
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
            except Exception:
                log.warning("taskkill failed for pid %d", pid, exc_info=True)
            return

        # POSIX: send SIGTERM to the process group, then SIGKILL after grace.
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            log.warning("SIGTERM to pgid failed for pid %d", pid, exc_info=True)

        # Grace period, then SIGKILL if still alive.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not psutil.pid_exists(pid):
                return
            time.sleep(0.1)

        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except ProcessLookupError:
            return
        except Exception:
            log.warning("SIGKILL to pgid failed for pid %d", pid, exc_info=True)

    def _wait_for_ready(self, timeout: float = 30.0) -> None:
        """Poll GET /stats until cymatix responds."""
        url = f"http://{self.cymatix_host}:{self.cymatix_port}/stats"
        deadline = time.monotonic() + timeout
        last_error: Optional[str] = None
        while time.monotonic() < deadline:
            try:
                resp = httpx.get(url, timeout=2.0)
                if resp.status_code == 200:
                    return
                last_error = f"HTTP {resp.status_code}"
            except Exception as exc:
                last_error = str(exc)
            time.sleep(0.5)
        raise StartupTimeout(
            f"cymatix did not become ready within {timeout}s (last_error: {last_error})"
        )
