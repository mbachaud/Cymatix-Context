"""#618: a non-loopback forward-auth MCP listener must not front an open upstream.

With ``CYMATIX_MCP_FORWARD_AUTH=1`` and no ``CYMATIX_MCP_HTTP_TOKEN``, the MCP
layer accepts any non-empty bearer and relies on the upstream cymatix server
to validate it. ``serve_http`` therefore probes the upstream without
credentials before binding a non-loopback address, and starts only when the
upstream answers 401 or 403.
"""
from __future__ import annotations

import io
import urllib.error

import pytest

from cymatix_context.mcp import mcp_server


class _Resp:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def getcode(self) -> int:
        return self.status


def _fake_urlopen(status=None, exc=None, seen=None):
    def _open(req, timeout=None):
        if seen is not None:
            seen.append(req)
        if exc is not None:
            raise exc
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(b""))
        return _Resp(status)

    return _open


@pytest.fixture
def forward_auth_env(monkeypatch):
    monkeypatch.setenv("CYMATIX_MCP_ALLOW_NON_LOOPBACK", "1")
    monkeypatch.setenv("CYMATIX_MCP_FORWARD_AUTH", "1")
    monkeypatch.delenv("CYMATIX_MCP_HTTP_TOKEN", raising=False)
    called: dict = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: called.update(kw))
    monkeypatch.setattr(mcp_server, "_register_with_registry", lambda: None)
    monkeypatch.setattr(mcp_server, "CYMATIX_URL", mcp_server.CYMATIX_URL)
    return called


def test_refuses_open_upstream(monkeypatch, forward_auth_env):
    seen: list = []
    monkeypatch.setattr(mcp_server.urllib.request, "urlopen", _fake_urlopen(200, seen=seen))
    with pytest.raises(ValueError, match="does not require auth"):
        mcp_server.serve_http(11441, host="0.0.0.0", upstream_url="http://upstream:11437")
    assert forward_auth_env == {}
    assert seen, "the upstream was never probed"
    req = seen[0]
    assert req.full_url == "http://upstream:11437/stats"
    assert not req.has_header("Authorization")


def test_refuses_unreachable_upstream(monkeypatch, forward_auth_env):
    monkeypatch.setattr(
        mcp_server.urllib.request, "urlopen",
        _fake_urlopen(exc=urllib.error.URLError("connection refused")),
    )
    with pytest.raises(ValueError, match="could not verify"):
        mcp_server.serve_http(11441, host="0.0.0.0")
    assert forward_auth_env == {}


def test_refuses_unexpected_upstream_status(monkeypatch, forward_auth_env):
    monkeypatch.setattr(mcp_server.urllib.request, "urlopen", _fake_urlopen(404))
    with pytest.raises(ValueError, match="does not require auth"):
        mcp_server.serve_http(11441, host="0.0.0.0")
    assert forward_auth_env == {}


@pytest.mark.parametrize("status", [401, 403])
def test_starts_when_upstream_requires_auth(monkeypatch, forward_auth_env, status):
    monkeypatch.setattr(mcp_server.urllib.request, "urlopen", _fake_urlopen(status))
    mcp_server.serve_http(11442, host="0.0.0.0")
    assert forward_auth_env["host"] == "0.0.0.0"
    assert forward_auth_env["port"] == 11442


def test_no_probe_on_loopback(monkeypatch, forward_auth_env):
    seen: list = []
    monkeypatch.setattr(mcp_server.urllib.request, "urlopen", _fake_urlopen(200, seen=seen))
    mcp_server.serve_http(11443, host="127.0.0.1")
    assert seen == []
    assert forward_auth_env["port"] == 11443


def test_no_probe_when_local_token_gates(monkeypatch, forward_auth_env):
    seen: list = []
    monkeypatch.setenv("CYMATIX_MCP_HTTP_TOKEN", "mcp-secret")
    monkeypatch.setattr(mcp_server.urllib.request, "urlopen", _fake_urlopen(200, seen=seen))
    mcp_server.serve_http(11444, host="0.0.0.0")
    assert seen == []
    assert forward_auth_env["port"] == 11444
