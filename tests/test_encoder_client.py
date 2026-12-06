"""Tests for cymatix_context.backends.encoder_client.

URL resolution, stdlib-urllib transport, readiness probe and the
process-lifetime circuit breaker for the remote cross-encoder rerank seam
(native/rerank-daemon, #602). The Python daemon and its dense/SPLADE/SEMA
routes were removed in #593; this client is rerank-only.

Non-live: no real model, no real subprocess. Real sockets are allowed only
via ephemeral-port stdlib http.server.HTTPServer fixtures in daemon threads.
"""

from __future__ import annotations

import io
import json
import logging
import socket
import threading
import time
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

# ── test isolation ──────────────────────────────────────────────────
#
# Resets encoder_client's module state so "off" tests stay deterministic
# even on a dev machine that exports CYMATIX_ENCODER_URL.


@pytest.fixture(autouse=True)
def _pristine_encoder_client(monkeypatch):
    from cymatix_context.backends import encoder_client

    monkeypatch.delenv("CYMATIX_ENCODER_URL", raising=False)
    encoder_client.reset_for_test()
    yield
    encoder_client.reset_for_test()


def _free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── canned-JSON daemon fixture (endpoint-shape + is_ready) ────────────


class _CannedHandler(BaseHTTPRequestHandler):
    """Serves canned JSON for /encode/rerank and /ready.

    Class attributes are test-controlled state: ``ready`` flips /ready
    between 200/503; ``received`` records (path, parsed-body) tuples for
    request-shape assertions.
    """

    ready = True
    received: list = []
    responses = {
        "/encode/rerank": {"scores": [0.9, 0.1]},
    }

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"_raw": raw.decode("utf-8", errors="replace")}
        type(self).received.append((self.path, body))
        payload = self.responses.get(self.path)
        if payload is None:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path != "/ready":
            self.send_response(404)
            self.end_headers()
            return
        if type(self).ready:
            body = json.dumps({"ready": True, "spawn_token": "tok", "probe_ms": 1.0}).encode()
            self.send_response(200)
        else:
            body = json.dumps({"ready": False, "state": "loading"}).encode()
            self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a, **kw):
        pass


class _MalformedHandler(BaseHTTPRequestHandler):
    """Returns 200 with a body that isn't valid JSON."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        data = b"not json{{{"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a, **kw):
        pass


class _EmptyObjectHandler(BaseHTTPRequestHandler):
    """Returns 200 with a valid but empty JSON object (missing expected keys)."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        data = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a, **kw):
        pass


def _start_server(handler_cls) -> tuple:
    port = _free_port()
    srv = HTTPServer(("127.0.0.1", port), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


@pytest.fixture
def daemon_server():
    _CannedHandler.ready = True
    _CannedHandler.received = []
    srv, port = _start_server(_CannedHandler)
    yield port
    srv.shutdown()


@pytest.fixture
def malformed_server():
    srv, port = _start_server(_MalformedHandler)
    yield port
    srv.shutdown()


@pytest.fixture
def empty_object_server():
    srv, port = _start_server(_EmptyObjectHandler)
    yield port
    srv.shutdown()


# ── manager wiring: [encoder_daemon] url reaches the client ──────────


def test_manager_hands_configured_url_to_the_rerank_client():
    """The manager is the one place that passes cfg.encoder_daemon.url to the
    client (backends never import config); without it a TOML-configured
    rerank server is silently never used."""
    from cymatix_context.backends import encoder_client
    from cymatix_context.config import EncoderDaemonConfig
    from tests.conftest import make_client, make_cymatix_config

    cfg = make_cymatix_config(
        encoder_daemon=EncoderDaemonConfig(url="http://127.0.0.1:11440"),
    )
    make_client(cfg)
    assert encoder_client.configured_url() == "http://127.0.0.1:11440"
    assert encoder_client.active_url() == "http://127.0.0.1:11440"


# ── active_url() precedence ────────────────────────────────────────


def test_active_url_default_is_empty():
    from cymatix_context.backends import encoder_client
    assert encoder_client.active_url() == ""


def test_configured_url_default_is_empty():
    from cymatix_context.backends import encoder_client
    assert encoder_client.configured_url() == ""


def test_configure_sets_configured_and_active_url():
    from cymatix_context.backends import encoder_client
    encoder_client.configure("http://127.0.0.1:9999")
    assert encoder_client.configured_url() == "http://127.0.0.1:9999"
    assert encoder_client.active_url() == "http://127.0.0.1:9999"


def test_active_url_env_wins_over_configured(monkeypatch):
    from cymatix_context.backends import encoder_client
    encoder_client.configure("http://configured:1")
    monkeypatch.setenv("CYMATIX_ENCODER_URL", "http://env:2")
    assert encoder_client.active_url() == "http://env:2"


def test_active_url_empty_env_counts_as_unset(monkeypatch):
    from cymatix_context.backends import encoder_client
    encoder_client.configure("http://configured:1")
    monkeypatch.setenv("CYMATIX_ENCODER_URL", "")
    assert encoder_client.active_url() == "http://configured:1"


def test_active_url_env_value_is_stripped(monkeypatch):
    from cymatix_context.backends import encoder_client
    monkeypatch.setenv("CYMATIX_ENCODER_URL", "  http://env:2  ")
    assert encoder_client.active_url() == "http://env:2"


def test_active_url_whitespace_only_env_counts_as_unset(monkeypatch):
    from cymatix_context.backends import encoder_client
    encoder_client.configure("http://configured:1")
    monkeypatch.setenv("CYMATIX_ENCODER_URL", "   ")
    assert encoder_client.active_url() == "http://configured:1"


def test_configure_whitespace_only_url_normalizes_to_off():
    """Regression: configure("   ") must leave the daemon OFF, not ON.

    Once Task 3 wires configure(cfg.encoder_daemon.url), a whitespace-only
    value reaching this slot (e.g. a stray env/toml round-trip) must not
    make active_url() return a truthy garbage string — that would flip
    every RemoteCodec seam on with no real daemon behind it, violating
    "off means untouched".
    """
    from cymatix_context.backends import encoder_client
    encoder_client.configure("   ")
    assert encoder_client.configured_url() == ""
    assert encoder_client.active_url() == ""


def test_configure_strips_surrounding_whitespace_from_real_url():
    from cymatix_context.backends import encoder_client
    encoder_client.configure("  http://configured:1  ")
    assert encoder_client.configured_url() == "http://configured:1"
    assert encoder_client.active_url() == "http://configured:1"


def test_reset_for_test_clears_configured_slot():
    from cymatix_context.backends import encoder_client
    encoder_client.configure("http://x:1")
    encoder_client.reset_for_test()
    assert encoder_client.configured_url() == ""
    assert encoder_client.active_url() == ""


# ── env-tunable knob constants ──────────────────────────────────────


def test_default_timeout_s_default_is_10():
    from cymatix_context.backends import encoder_client
    assert encoder_client.default_timeout_s() == 10.0


def test_ready_timeout_s_default_is_15():
    from cymatix_context.backends import encoder_client
    assert encoder_client.ready_timeout_s() == 15.0


def test_retry_cooldown_s_default_is_30():
    from cymatix_context.backends import encoder_client
    assert encoder_client.retry_cooldown_s() == 30.0




def test_per_item_timeout_s_default_is_point25():
    from cymatix_context.backends import encoder_client
    assert encoder_client.per_item_timeout_s() == 0.25


def test_batch_timeout_s_is_default_plus_n_times_per_item(monkeypatch):
    """Finding 1: timeout_s = default_timeout_s() + len(texts) * per_item_timeout_s()."""
    from cymatix_context.backends import encoder_client
    assert encoder_client.batch_timeout_s(0) == encoder_client.default_timeout_s()
    assert encoder_client.batch_timeout_s(37) == pytest.approx(
        encoder_client.default_timeout_s() + 37 * encoder_client.per_item_timeout_s()
    )
    monkeypatch.setenv("CYMATIX_ENCODER_PER_ITEM_TIMEOUT_S", "1.0")
    assert encoder_client.batch_timeout_s(37) == pytest.approx(
        encoder_client.default_timeout_s() + 37.0
    )


@pytest.mark.parametrize(
    "env_name,accessor_name,expected_default",
    [
        ("CYMATIX_ENCODER_TIMEOUT_S", "default_timeout_s", 10.0),
        ("CYMATIX_ENCODER_READY_TIMEOUT_S", "ready_timeout_s", 15.0),
        ("CYMATIX_ENCODER_RETRY_COOLDOWN_S", "retry_cooldown_s", 30.0),
        ("CYMATIX_ENCODER_PER_ITEM_TIMEOUT_S", "per_item_timeout_s", 0.25),
    ],
)
def test_env_knob_is_tunable_at_call_time(monkeypatch, env_name, accessor_name, expected_default):
    from cymatix_context.backends import encoder_client
    accessor = getattr(encoder_client, accessor_name)
    assert accessor() == expected_default
    monkeypatch.setenv(env_name, "42.5")
    assert accessor() == 42.5
    monkeypatch.delenv(env_name, raising=False)
    assert accessor() == expected_default


def test_env_knob_malformed_value_falls_back_with_warning(monkeypatch, caplog):
    from cymatix_context.backends import encoder_client
    monkeypatch.setenv("CYMATIX_ENCODER_TIMEOUT_S", "not-a-number")
    with caplog.at_level(logging.WARNING, logger="cymatix.encoder_client"):
        val = encoder_client.default_timeout_s()
    assert val == 10.0
    assert any("not-a-number" in r.message for r in caplog.records)


# ── circuit breaker ──────────────────────────────────────────────────


def test_circuit_starts_closed():
    from cymatix_context.backends import encoder_client
    assert encoder_client.should_attempt() is True


def test_circuit_opens_after_failure_and_blocks(monkeypatch):
    from cymatix_context.backends import encoder_client
    clock = [1_000.0]
    monkeypatch.setattr(encoder_client.time, "monotonic", lambda: clock[0])
    encoder_client.record_failure()
    assert encoder_client.should_attempt() is False


def test_circuit_reopens_after_cooldown(monkeypatch):
    from cymatix_context.backends import encoder_client
    clock = [1_000.0]
    monkeypatch.setattr(encoder_client.time, "monotonic", lambda: clock[0])
    encoder_client.record_failure()
    assert encoder_client.should_attempt() is False
    clock[0] += encoder_client.retry_cooldown_s()
    assert encoder_client.should_attempt() is True


def test_circuit_cooldown_is_env_tunable(monkeypatch):
    from cymatix_context.backends import encoder_client
    clock = [1_000.0]
    monkeypatch.setattr(encoder_client.time, "monotonic", lambda: clock[0])
    monkeypatch.setenv("CYMATIX_ENCODER_RETRY_COOLDOWN_S", "5")
    encoder_client.record_failure()
    clock[0] += 5.0
    assert encoder_client.should_attempt() is True


def test_circuit_record_success_closes_immediately(monkeypatch):
    from cymatix_context.backends import encoder_client
    clock = [1_000.0]
    monkeypatch.setattr(encoder_client.time, "monotonic", lambda: clock[0])
    encoder_client.record_failure()
    assert encoder_client.should_attempt() is False
    encoder_client.record_success()
    assert encoder_client.should_attempt() is True


def test_circuit_warns_exactly_once_across_two_failures(monkeypatch, caplog):
    from cymatix_context.backends import encoder_client
    clock = [1_000.0]
    monkeypatch.setattr(encoder_client.time, "monotonic", lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger="cymatix.encoder_client"):
        encoder_client.record_failure()
        clock[0] += 1.0
        encoder_client.record_failure()
    warnings = [r for r in caplog.records if "unreachable" in r.message]
    assert len(warnings) == 1, f"expected exactly one warn-once record; got {[r.message for r in caplog.records]}"


def test_reset_for_test_clears_warn_once_flag(monkeypatch, caplog):
    from cymatix_context.backends import encoder_client
    clock = [1_000.0]
    monkeypatch.setattr(encoder_client.time, "monotonic", lambda: clock[0])
    encoder_client.record_failure()
    encoder_client.reset_for_test()
    caplog.clear()  # discard the pre-reset warning; only the post-reset one counts here
    with caplog.at_level(logging.WARNING, logger="cymatix.encoder_client"):
        encoder_client.record_failure()
    warnings = [r for r in caplog.records if "unreachable" in r.message]
    assert len(warnings) == 1


def test_reset_for_test_closes_circuit():
    from cymatix_context.backends import encoder_client
    encoder_client.record_failure()
    assert encoder_client.should_attempt() is False
    encoder_client.reset_for_test()
    assert encoder_client.should_attempt() is True


# ── EncoderClient transport: endpoint shape against a real socket ────








def test_encode_rerank_posts_query_and_texts_and_parses_scores(daemon_server):
    from cymatix_context.backends.encoder_client import EncoderClient
    client = EncoderClient(f"http://127.0.0.1:{daemon_server}")
    scores = client.encode_rerank("hello world", ["a", "b"])
    assert scores == [0.9, 0.1]
    path, body = _CannedHandler.received[-1]
    assert path == "/encode/rerank"
    assert body == {"query": "hello world", "texts": ["a", "b"]}






# ── EncoderClient transport: error handling ───────────────────────────






def test_encode_rerank_raises_encoder_client_error_on_malformed_json(malformed_server):
    from cymatix_context.backends.encoder_client import EncoderClient, EncoderClientError
    client = EncoderClient(f"http://127.0.0.1:{malformed_server}")
    with pytest.raises(EncoderClientError):
        client.encode_rerank("hello", ["a"])


def test_encode_rerank_raises_encoder_client_error_on_missing_key(empty_object_server):
    from cymatix_context.backends.encoder_client import EncoderClient, EncoderClientError
    client = EncoderClient(f"http://127.0.0.1:{empty_object_server}")
    with pytest.raises(EncoderClientError):
        client.encode_rerank("hello", ["a"])


def test_encode_rerank_raises_encoder_client_error_when_unreachable():
    from cymatix_context.backends.encoder_client import EncoderClient, EncoderClientError
    port = _free_port()  # nothing bound
    client = EncoderClient(f"http://127.0.0.1:{port}", timeout_s=0.4)
    with pytest.raises(EncoderClientError):
        client.encode_rerank("hello", ["a"])


# ── EncoderClient.is_ready / wait_ready ────────────────────────────────


def test_is_ready_true_when_daemon_reports_ready(daemon_server):
    from cymatix_context.backends.encoder_client import EncoderClient
    client = EncoderClient(f"http://127.0.0.1:{daemon_server}")
    assert client.is_ready(timeout_s=2.0) is True


def test_is_ready_false_when_daemon_reports_not_ready(daemon_server):
    from cymatix_context.backends.encoder_client import EncoderClient
    _CannedHandler.ready = False
    client = EncoderClient(f"http://127.0.0.1:{daemon_server}")
    assert client.is_ready(timeout_s=2.0) is False


def test_is_ready_false_when_unreachable_within_deadline():
    from cymatix_context.backends.encoder_client import EncoderClient
    port = _free_port()  # nothing bound
    client = EncoderClient(f"http://127.0.0.1:{port}")
    t0 = time.monotonic()
    assert client.is_ready(timeout_s=0.4) is False
    elapsed = time.monotonic() - t0
    assert elapsed < 0.4 * 1.5, "is_ready must honor its timeout deadline"


def test_wait_ready_true_when_already_ready(daemon_server):
    from cymatix_context.backends.encoder_client import EncoderClient
    client = EncoderClient(f"http://127.0.0.1:{daemon_server}", timeout_s=1.0)
    assert client.wait_ready(budget_s=2.0, poll_s=0.1) is True


def test_wait_ready_false_within_budget_when_unreachable():
    from cymatix_context.backends.encoder_client import EncoderClient
    port = _free_port()  # nothing bound
    client = EncoderClient(f"http://127.0.0.1:{port}", timeout_s=0.2)
    t0 = time.monotonic()
    assert client.wait_ready(budget_s=0.5, poll_s=0.1) is False
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5 * 1.5, "wait_ready must honor its budget deadline"


# ── transport-level: every request carries an explicit timeout ────────


def test_every_request_carries_explicit_timeout(monkeypatch):
    """No hanging requests — every urlopen call must pass timeout=<not None>."""
    from cymatix_context.backends.encoder_client import EncoderClient

    calls = []

    class _Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _fake_urlopen(req, timeout=None):
        assert timeout is not None, "no hanging requests — timeout required"
        calls.append((req.full_url, timeout))
        if req.full_url.endswith("/ready"):
            return _Resp(json.dumps({"ready": True}).encode())
        return _Resp(json.dumps({"scores": [0.1]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    client = EncoderClient("http://127.0.0.1:1", timeout_s=3.0)
    client.encode_rerank("q", ["a"])
    client.is_ready()

    assert len(calls) == 2
    assert all(t is not None for _, t in calls)


# ── per-call timeout_s override (Finding 1: scaled batch timeouts) ────
#
# encode_rerank must accept an optional timeout_s override so
# rerank_backend.score_pairs can request a timeout scaled to len(texts)
# WITHOUT constructing a new EncoderClient per call. Omitting the override must fall back to the
# client's own constructor-time timeout_s (the flat default for
# single-item calls).


def _capturing_urlopen(monkeypatch, payload):
    calls = []

    class _Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _fake_urlopen(req, timeout=None):
        calls.append(timeout)
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return calls


@pytest.mark.parametrize(
    "method_name,args,kwargs,payload",
    [
        ("encode_rerank", ("q", ["a"]), {}, {"scores": [0.1]}),
    ],
)
def test_batch_methods_accept_timeout_s_override(monkeypatch, method_name, args, kwargs, payload):
    from cymatix_context.backends.encoder_client import EncoderClient

    calls = _capturing_urlopen(monkeypatch, payload)
    client = EncoderClient("http://127.0.0.1:1", timeout_s=3.0)
    method = getattr(client, method_name)
    method(*args, timeout_s=123.5, **kwargs)
    assert calls == [123.5], "explicit timeout_s must reach the transport unchanged"


@pytest.mark.parametrize(
    "method_name,args,kwargs,payload",
    [
        ("encode_rerank", ("q", ["a"]), {}, {"scores": [0.1]}),
    ],
)
def test_batch_methods_default_to_client_timeout_when_no_override(
    monkeypatch, method_name, args, kwargs, payload
):
    from cymatix_context.backends.encoder_client import EncoderClient

    calls = _capturing_urlopen(monkeypatch, payload)
    client = EncoderClient("http://127.0.0.1:1", timeout_s=3.0)
    method = getattr(client, method_name)
    method(*args, **kwargs)
    assert calls == [3.0], "no override -> falls back to the client's own timeout_s"
