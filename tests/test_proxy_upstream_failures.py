"""What a chat client gets when the model server refuses, is missing or dies.

Over real sockets: a test client that runs the app in-process raises the error
instead of showing what a client on the network receives.
"""
from __future__ import annotations

import http.client
import json
import socket
import sqlite3
import threading
import time
from contextlib import closing

import pytest
import uvicorn

from cymatix_context.config import load_config
from cymatix_context.server import create_app
from scripts.parity.build_fixture import REPO
from scripts.parity.stub_upstream import StubUpstream


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    """``proxy(upstream_url)`` starts a server and returns ``ask`` and its store."""
    # Bench modules that other tests import set it for the whole process.
    monkeypatch.delenv("CYMATIX_DISABLE_LEARN", raising=False)
    running = []

    def start(upstream: str):
        store = tmp_path / f"{len(running)}" / "store.db"
        store.parent.mkdir()
        monkeypatch.setenv("CYMATIX_GENOME_PATH", str(store))
        config = load_config(str(REPO / "cymatix.toml"))
        config.server.upstream = upstream
        app = create_app(config, plugins=[])
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        running.append((server, thread))
        deadline = time.monotonic() + 30
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)

        def ask(question: str, stream: bool, role: str = "user"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            body = {"model": "stub", "stream": stream, "messages": [{"role": role, "content": question}]}
            conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
            reply = conn.getresponse()
            try:
                return reply.status, reply.read()
            except http.client.IncompleteRead as exc:
                return reply.status, exc.partial
            finally:
                conn.close()
        return ask, store

    yield start
    for server, thread in running:
        server.should_exit = True
        thread.join(20)


@pytest.mark.parametrize("stream", [False, True])
def test_a_refusal_keeps_its_status(proxy, stream):
    with StubUpstream() as upstream:
        ask, _ = proxy(upstream.url)
        status, body = ask("no [status 429]", stream)
    assert status == 429
    assert "the stub refuses" in json.loads(body)["detail"]


@pytest.mark.parametrize("stream,role", [(False, "user"), (True, "user"), (False, "system")])
def test_a_missing_model_server_is_a_bad_gateway(proxy, stream, role):
    ask, _ = proxy(f"http://127.0.0.1:{_free_port()}")
    status, body = ask("hello", stream, role)
    assert status == 502
    assert "unreachable" in json.loads(body)["detail"]


def test_a_reply_that_never_comes_is_a_bad_gateway(proxy):
    with StubUpstream() as upstream:
        ask, _ = proxy(upstream.url)
        assert ask("x [cut]", False)[0] == 502


def test_a_line_separator_inside_the_text_does_not_break_the_stream(proxy):
    odd = "one\u2028two\x85three"
    with StubUpstream() as upstream:
        ask, _ = proxy(upstream.url)
        _, body = ask(odd, True)
    data = [line[6:] for line in body.decode("utf-8").split("\n") if line.startswith("data: {")]
    text = "".join(c["delta"].get("content", "") for line in data for c in json.loads(line)["choices"])
    assert odd in text


def test_a_stream_that_breaks_off_is_passed_on_and_not_saved(proxy):
    with StubUpstream() as upstream:
        ask, store = proxy(upstream.url)
        status, body = ask("half [cut]", True)
        assert status == 200
        assert b"answer " in body and b"[DONE]" not in body
        status, body = ask("whole", True)
        assert status == 200 and body.endswith(b"data: [DONE]\n\n")
        deadline = time.monotonic() + 20
        saved = []
        while not saved and time.monotonic() < deadline:
            with closing(sqlite3.connect(store)) as conn:
                saved = [r[0] for r in conn.execute("SELECT content FROM genes")]
            time.sleep(0.05)
    assert len(saved) == 1 and "whole" in saved[0]
