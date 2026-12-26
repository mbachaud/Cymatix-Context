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
    (("F:/bin/cymatix-rs.exe", "serve", "--port", "11442"), "server"),
    (("/v/bin/cymatix", "serve"), "server"),
    (("/v/bin/cymatix", "launcher", "--headless"), "launcher"),
    (("/v/bin/cymatix-rs", "launcher", "--no-browser"), "launcher"),
    (("/v/bin/cymatix-rs", "mcp", "serve"), "mcp"),
    (("/v/bin/cymatix-rs", "--version"), None),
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


def owners(roots, procs):
    return {p.pid: p.owner for p in find(roots, [], procs=procs, own_pid=99, health=no_health)}


def test_an_ordinary_parent_from_our_prefix_grants_nothing(tmp_path):
    # `pip install --user`: sys.prefix is /usr, and so is the whole desktop session.
    roots = make_roots(tmp_path)
    procs = [raw(3, roots.prefix / "lib" / "systemd"), raw(4, roots.prefix / "bin" / "code", ppid=3),
             raw(5, tmp_path / "venv2" / "bin" / "python", *SERVER, ppid=4)]
    assert owners(roots, procs) == {5: "other"}


@pytest.mark.parametrize("marker", ["pyvenv.cfg", "conda-meta"])
def test_an_environment_nested_in_ours_is_another_one(tmp_path, marker):
    # Conda base holds envs/work; a checkout can hold .venv folders.
    roots = make_roots(tmp_path)
    for base in (roots.prefix, roots.package_root):
        nested = base / "envs" / "work"
        nested.mkdir(parents=True)
        (nested / marker).mkdir()
        assert owners(roots, [raw(5, nested / "bin" / "python", *SERVER)]) == {5: "other"}


def test_our_own_environment_marker_does_not_disown_us(tmp_path):
    roots = make_roots(tmp_path)
    (roots.prefix / "pyvenv.cfg").touch()
    assert owners(roots, [raw(5, roots.prefix / "bin" / "python", *SERVER)]) == {5: "this"}


FRAMEWORK = "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python"


def test_macos_framework_python(tmp_path):
    # Its command line names Python.app, whichever environment it was started from.
    roots = make_roots(tmp_path)
    cmd = (FRAMEWORK, *SERVER)
    assert owners(roots, [RawProc(5, 1, str(roots.prefix / "bin/python"), cmd),
                          RawProc(6, 1, "", cmd),
                          RawProc(7, 1, str(tmp_path / "venv2/bin/python"), cmd)]) == {
        5: "this", 6: "unknown", 7: "other"}


@pytest.mark.parametrize("env,exe", [({"__PYVENV_LAUNCHER__": "/v/bin/python"}, "/v/bin/python"), ({}, "")])
def test_macos_framework_python_is_read_from_its_environment(env, exe):
    psutil = pytest.importorskip("psutil")

    class Proc:
        def environ(self):
            return env

        def exe(self):
            return FRAMEWORK
    assert processes._started_as(Proc(), psutil, (FRAMEWORK, *SERVER)) == exe


def test_command_stub_of_our_install_is_ours(tmp_path):
    # pipx, uv and pip --user keep the .exe stub outside the environment.
    roots = make_roots(tmp_path)
    stub = tmp_path / "local" / "bin" / "cymatix-launcher.exe"
    procs = [raw(5, stub), raw(6, roots.prefix / "Scripts" / "python.exe", str(stub), ppid=5),
             raw(7, stub), raw(8, tmp_path / "venv2" / "python.exe", str(stub), ppid=7)]
    assert owners(roots, procs) == {5: "this", 6: "this", 7: "other", 8: "other"}


def test_program_we_cannot_place_is_unknown(tmp_path):
    [p] = find(make_roots(tmp_path), [], procs=[raw(5, "python", *SERVER)], own_pid=99, health=no_health)
    assert p.owner == "unknown"


def test_never_offers_itself_or_parents_for_stopping(tmp_path):
    roots = make_roots(tmp_path)
    py = roots.prefix / "bin" / "python"
    procs = [raw(5, py, "-m", "cymatix_context.launcher.app", ppid=7),  # a pid loop must not hang
             raw(6, py, "-m", "cymatix_context.mcp_server", ppid=5),
             raw(7, py, *SERVER, ppid=6),
             raw(8, py, *SERVER)]
    found = find(roots, [11437], procs=procs, own_pid=7, health=lambda _p: 7)
    assert {p.pid: p.owner for p in found} == {5: "parent", 6: "parent", 8: "this"}
    assert "started this command" in stop(found[0])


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
    child = subprocess.Popen([sys.executable, "-c", "import time; print(1, flush=True); time.sleep(60)"],
                             stdout=subprocess.PIPE,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    # macOS framework Python re-executes itself while starting, which changes
    # its command line; stop() would then take it for a reused pid.
    child.stdout.readline()
    threading.Thread(target=child.wait, daemon=True).start()  # reap it, as a shell would
    try:
        cmdline = processes.command_line(child.pid)
        assert cmdline and "time.sleep(60)" in " ".join(cmdline)
        assert stop(CymatixProc(child.pid, "server", "this", cmdline=cmdline)) is None
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
        child.stdout.close()


def test_kill_spares_programs_the_launcher_opened(tmp_path, monkeypatch):
    # The tray opens the dashboard in a browser, which can become its child.
    import shutil
    import subprocess
    import sys
    psutil = pytest.importorskip("psutil")
    if sys.platform == "win32":
        browser = [processes.system_program("ping.exe"), "-n", "60", "127.0.0.1"]
    else:
        browser = [shutil.which("sleep"), "60"]
    worker = [sys.executable, "-c", "import time; time.sleep(60)"]
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess, time\n"
        "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        f"for cmd in ({browser!r}, {worker!r}):\n"
        "    p = subprocess.Popen(cmd, creationflags=flags, stdout=subprocess.DEVNULL)\n"
        "    print(p.pid, flush=True)\n"
        "time.sleep(60)\n", encoding="utf-8")
    parent = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    opened, helper = (psutil.Process(int(parent.stdout.readline())) for _ in range(2))
    try:
        real_kill(parent.pid)
        parent.wait(timeout=10)
        psutil.wait_procs([helper], timeout=5)
        assert not helper.is_running() or helper.status() == psutil.STATUS_ZOMBIE
        assert opened.is_running() and opened.status() != psutil.STATUS_ZOMBIE
    finally:
        for proc in (opened, helper):
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                pass
        if parent.poll() is None:
            parent.kill()
        parent.stdout.close()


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
