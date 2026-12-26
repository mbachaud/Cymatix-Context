"""The two launchers look after the same servers: either can go on where the other stopped.

What a launcher does with a server is tested in ``rust/cymatix/tests/supervisor.rs``.
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from cymatix_context.launcher.state import StateStore
from cymatix_context.launcher.supervisor import CymatixSupervisor
from scripts.parity import lane_vectors
from scripts.parity.client import NO_WINDOW, Server, clean_env, free_port, wait_ready
from tests.test_rust_ingest_command import BINARY


def test_the_recorded_lanes_are_up_to_date():
    assert lane_vectors.OUT.read_text(encoding="utf-8") == lane_vectors.text(), "run python scripts/parity/lane_vectors.py"


def supervisor(tmp_path, port):
    return CymatixSupervisor(StateStore(tmp_path / "state.json"), cymatix_port=port, cymatix_log_path=tmp_path / "log")


@pytest.mark.parametrize("line, is_ours", [
    (["C:/x/cymatix-rs.exe", "serve", "--store", "s", "--port", "11500"], True),
    (["C:/x/cymatix.exe", "serve", "--port", "11500"], True),
    (["/x/cymatix-rs", "serve", "--port", "11501"], False),
    (["/x/cymatix-rs", "ingest", "--port", "11500"], False),
    (["/x/other", "serve", "--port", "11500"], False),
    (["python", "-m", "uvicorn", "cymatix_context._asgi:app", "--port", "11500"], True),
])
def test_the_python_launcher_knows_both_servers(tmp_path, line, is_ours):
    assert supervisor(tmp_path, 11500)._is_ours(line) is is_ours


@pytest.mark.skipif(BINARY is None, reason="no cymatix-rs program")
def test_the_python_launcher_goes_on_with_a_rust_server(tmp_path):
    port = free_port()
    (tmp_path / "cymatix.toml").write_text("", encoding="utf-8")
    log = tmp_path / "server.log"
    line = [str(BINARY), "serve", "--config", str(tmp_path / "cymatix.toml"), "--store", str(tmp_path / "store.db"), "--port", str(port)]
    with log.open("wb") as out:
        process = subprocess.Popen(line, stdout=out, stderr=out, env=clean_env({}), creationflags=NO_WINDOW)
    with wait_ready(Server(f"http://127.0.0.1:{port}", process, log), 30):
        # As the Rust launcher writes it, with a field of its own.
        state = {"cymatix_pid": process.pid, "cymatix_port": port, "cymatix_command": line, "cymatix_start_time": 1.0, "cymatix_owned": True}
        (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
        launcher = supervisor(tmp_path, port)
        assert launcher.adopt() and launcher.get_pid() == process.pid and not launcher.owns_process()
        if sys.platform == "darwin":
            return  # psutil may not look up who listens on a port there
        # And without a state file, by the port.
        (tmp_path / "state.json").unlink()
        launcher = supervisor(tmp_path, port)
        assert launcher.adopt() and launcher.get_pid() == process.pid
