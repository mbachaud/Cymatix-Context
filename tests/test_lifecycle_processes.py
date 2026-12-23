"""Finding, attributing and stopping Cymatix processes. All processes are fake."""
from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path

import pytest

from cymatix_context.lifecycle import processes
from cymatix_context.lifecycle.processes import CymatixProc, RawProc, classify, find, stop
from tests.lifecycle_helpers import make_roots, no_real_machine  # noqa: F401

SERVER = ("-m", "uvicorn", "cymatix_context._asgi:app", "--port", "11437")
real_iter, real_kill = processes.iter_processes, processes.kill


def no_health(_port):
    return None


def raw(pid, exe, *args, ppid=1):
    return RawProc(pid, ppid, str(exe), (str(exe), *args))


@pytest.mark.parametrize("cmd,kind", [
    (("python", "-m", "uvicorn", "cymatix_context._asgi:app"), "server"),
    (("/v/bin/python3.12", "/v/bin/uvicorn", "cymatix_context._asgi:app"), "server"),
    (("cymatix-engine.exe", "-m", "uvicorn", "cymatix_context._asgi:app"), "server"),
    (("C:/v/Scripts/cymatix-server.exe",), "server"),
    (("/v/bin/python", "/v/bin/cymatix-server"), "server"),
    (("C:/v/Scripts/cymatix-launcher.exe",), "launcher"),
    (("pythonw", "-m", "cymatix_context.launcher.app", "--tray"), "launcher"),
    (("cymatix-engine.exe", "launcher", "--headless"), "launcher"),
    (("python", "-m", "cymatix_context.desktop_entry", "launcher"), "launcher"),
    (("cymatix-engine.exe", "mcp"), "mcp"),
    (("cymatix-engine", "cli", "mcp", "serve", "--http"), "mcp"),
    (("python", "-m", "cymatix_context.mcp_server"), "mcp"),
    (("python", "-m", "cymatix_context.mcp.mcp_server"), "mcp"),
    (("/v/bin/cymatix", "mcp", "serve", "--http"), "mcp"),
    (("/otel/loki/loki", "-config.file=x"), "telemetry"),
    (("/v/bin/cymatix", "uninstall"), None),
    (("cymatix-engine", "cli", "uninstall"), None),
    (("cmd", "/c", "python", "-m", "cymatix_context.mcp_server"), None),
    (("rg", "cymatix_context._asgi:app"), None),
    (("code.exe", "F:/Projects/cymatix-context"), None),
    (("python", "-m", "pytest", "tests/test_cymatix_context.py"), None),
    ((), None),
])
def test_classify(cmd, kind):
    exe = cmd[0] if cmd else ""
    assert classify(RawProc(1, None, exe, cmd), Path("/otel")) == kind


def test_our_server_is_ours(tmp_path):
    roots = make_roots(tmp_path)
    procs = [raw(5, roots.prefix / "bin" / "python", *SERVER)]
    assert find(roots, [], procs=procs, own_pid=99, health=no_health) == [
        CymatixProc(5, "server", "this")]


def test_child_of_our_launcher_is_ours(tmp_path):
    # Windows: the venv's python.exe re-launches the base Python.
    roots = make_roots(tmp_path)
    procs = [raw(5, roots.prefix / "Scripts" / "python.exe", "-m", "cymatix_context.launcher.app"),
             raw(6, tmp_path / "base" / "python.exe", *SERVER, ppid=5)]
    found = {p.pid: (p.kind, p.owner) for p in find(roots, [], procs=procs, own_pid=99, health=no_health)}
    assert found == {5: ("launcher", "this"), 6: ("server", "this")}


def test_other_environment_is_other(tmp_path):
    roots = make_roots(tmp_path)
    editor = raw(4, "/usr/bin/code", str(roots.package_root))
    procs = [editor, raw(5, tmp_path / "venv2" / "bin" / "python", *SERVER, ppid=4)]
    [p] = find(roots, [], procs=procs, own_pid=99, health=no_health)
    assert p.owner == "other"


def test_program_we_cannot_place_is_unknown(tmp_path):
    [p] = find(make_roots(tmp_path), [], procs=[raw(5, "python", *SERVER)], own_pid=99, health=no_health)
    assert p.owner == "unknown"


def test_never_lists_itself_or_parents(tmp_path):
    roots = make_roots(tmp_path)
    py = roots.prefix / "bin" / "python"
    procs = [raw(5, py, "-m", "cymatix_context.launcher.app", ppid=7),  # a pid loop must not hang
             raw(6, py, "-m", "cymatix_context.mcp_server", ppid=5),
             raw(7, py, *SERVER, ppid=6),
             raw(8, py, *SERVER)]
    assert [p.pid for p in find(roots, [11437], procs=procs, own_pid=7, health=lambda _p: 7)] == [8]


def test_without_psutil_uses_health(tmp_path, monkeypatch):
    monkeypatch.setattr(processes, "iter_processes", lambda: None)
    monkeypatch.setattr(processes, "command_line", {42: ("python", *SERVER)}.get)
    [p] = find(make_roots(tmp_path), [11437], own_pid=99, health=lambda p: 42)
    assert p == CymatixProc(42, "server", "unknown")
    assert (p.port, p.cmdline) == (11437, ("python", *SERVER))


@pytest.mark.parametrize("cmdline", [(), None, ("notepad.exe",)])
def test_a_pid_from_the_network_must_really_be_a_server(tmp_path, monkeypatch, cmdline):
    # Whatever answers on the port chooses the pid, so it can name any process.
    monkeypatch.setattr(processes, "command_line", {42: cmdline}.get)
    [p] = find(make_roots(tmp_path), [11437, 11439], procs=[RawProc(42, 1, "", cmdline or ())],
               own_pid=99, health=lambda port: 42 if port == 11437 else None)
    assert (p.pid, p.owner, p.port) == (0, "unknown", 11437)
    assert "11437" in stop(p)


def test_a_listed_server_is_not_repeated_by_its_port(tmp_path):
    roots = make_roots(tmp_path)
    procs = [raw(5, roots.prefix / "bin" / "python", *SERVER)]
    [p] = find(roots, [11437], procs=procs, own_pid=99, health=lambda _p: 5)
    assert (p.owner, p.port) == ("this", 11437)


# -- stopping --------------------------------------------------------------


class Table:
    """A fake process table: pid -> command line."""

    def __init__(self, monkeypatch, rows, on_kill="die"):
        self.rows, self.killed = dict(rows), []

        def kill(pid):
            self.killed.append(pid)
            if on_kill == "die":
                self.rows.pop(pid, None)

        monkeypatch.setattr(processes, "command_line", self.rows.get)
        monkeypatch.setattr(processes, "kill", kill)


def _proc(cmdline=("python", *SERVER), **kw):
    return CymatixProc(5, "server", "this", cmdline=cmdline, **kw)


def test_stop(monkeypatch):
    table = Table(monkeypatch, {5: ("python", *SERVER)})
    assert stop(_proc()) is None
    assert table.killed == [5]


def test_stop_reports_a_survivor(monkeypatch):
    Table(monkeypatch, {5: ("python", *SERVER)}, on_kill="ignore")
    assert "5" in stop(_proc(), timeout=0.2)


def test_stop_of_a_dead_pid_is_success(monkeypatch):
    table = Table(monkeypatch, {})
    assert stop(_proc()) is None
    assert table.killed == []


def test_reused_pid_is_not_killed(monkeypatch):
    table = Table(monkeypatch, {5: ("notepad.exe",)})
    assert stop(_proc()) is None
    assert table.killed == []


def test_without_a_known_command_line_nothing_is_killed(monkeypatch):
    table = Table(monkeypatch, {5: ("anything",)})
    assert "5" in stop(_proc(cmdline=(), port=11437), timeout=0.1)
    assert table.killed == []


@pytest.mark.parametrize("with_psutil", [True, False])
def test_real_kill_stops_a_child_we_started(monkeypatch, with_psutil):
    import subprocess
    import sys
    if with_psutil:
        pytest.importorskip("psutil")
    else:
        monkeypatch.setattr(processes, "_psutil", lambda: None)
    monkeypatch.setattr(processes, "kill", real_kill)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    threading.Thread(target=child.wait, daemon=True).start()  # reap it, as a shell would
    try:
        cmdline = processes.command_line(child.pid)
        assert cmdline and "time.sleep(60)" in " ".join(cmdline)
        assert stop(CymatixProc(child.pid, "server", "this", cmdline=cmdline)) is None
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()


def test_system_programs_are_called_by_full_path():
    import sys
    if sys.platform != "win32":
        pytest.skip("Windows only")
    path = Path(processes.system_program("taskkill.exe"))
    assert path.is_absolute() and path.is_file()


def test_process_we_can_no_longer_read_is_neither_killed_nor_called_gone(monkeypatch):
    table = Table(monkeypatch, {5: ()})
    assert "5" in stop(_proc(), timeout=0.1)
    assert table.killed == []


def test_failing_kill_is_reported(monkeypatch):
    Table(monkeypatch, {5: ("python", *SERVER)})
    monkeypatch.setattr(processes, "kill", lambda pid: (_ for _ in ()).throw(PermissionError("no")))
    assert "no" in stop(_proc(), timeout=0.1)


# -- health ----------------------------------------------------------------


@pytest.mark.parametrize("body,pid", [
    ({"status": "ok", "version": "0.14.2", "pid": 42}, 42),
    ({"status": "ok"}, 0),             # require_auth hides the pid
    ({"hello": "world"}, None),
    ({"status": "ok", "version": "1", "pid": "42"}, 0),
    ({"status": "ok", "version": "1", "pid": True}, 0),
    ([], None),
])
def test_probe_health(body, pid):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        assert processes.probe_health(server.server_port) == pid
    finally:
        server.shutdown()
        server.server_close()


def test_probe_health_with_nothing_listening():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert processes.probe_health(port) is None


def test_iter_processes_sees_this_test_run():
    """Read-only look at the real table: the parsing works on this OS."""
    import os
    pytest.importorskip("psutil")
    rows = {p.pid: p for p in real_iter()}
    assert rows[os.getpid()].cmdline and rows[os.getpid()].exe
