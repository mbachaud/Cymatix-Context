"""Tests for cymatix_context.mcp_server helper behavior."""

import io
import json
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import Mock

import pytest

pytest.importorskip(
    "mcp.server.mcpserver",
    reason="mcp SDK extra not installed, or too old to expose "
           "mcp.server.mcpserver (mcp 2.x home of MCPServer — see pyproject floor)",
)

from cymatix_context.mcp_server import (
    _default_ingest_identity,
    _normalize_health_payload,
    _unwrap_context_list,
)


@pytest.fixture
def mock_bridge(monkeypatch):
    class _MockBridge:
        register_participant_calls = []
        announce_calls = []
        _participant_id = "mock-participant-id"

        def __init__(self, *args, **kwargs):
            pass

        def register_participant(self, **kwargs):
            type(self).register_participant_calls.append(kwargs)
            return "mock-participant-id"

        @classmethod
        def announce(cls, model_id, ide_override=None):
            cls.announce_calls.append({
                "model_id": model_id,
                "ide_override": ide_override,
            })
            return True

    monkeypatch.setattr("cymatix_context.bridge.AgentBridge", _MockBridge)
    _MockBridge.register_participant_calls = []  # reset between tests
    _MockBridge.announce_calls = []
    yield _MockBridge


class TestNormalizeHealthPayload:
    def test_unreachable_becomes_unavailable(self):
        payload = {
            "_error": "cymatix unreachable",
            "_detail": "connection refused",
        }
        result = _normalize_health_payload(payload)
        assert result["availability"] == "unavailable"
        assert "cymatix-launcher" in result["next_action"]
        assert result["server"] == payload

    def test_ok_payload_becomes_available(self):
        payload = {
            "status": "ok",
            "genes": 42,
            "ribosome": "mock",
        }
        result = _normalize_health_payload(payload)
        assert result["availability"] == "available"
        assert "cymatix_context" in result["next_action"]

    def test_empty_genome_changes_next_action(self):
        payload = {
            "status": "ok",
            "genes": 0,
            "ribosome": "mock",
        }
        result = _normalize_health_payload(payload)
        assert result["availability"] == "available"
        assert "genome is empty" in result["next_action"]

    def test_http_error_becomes_degraded(self):
        payload = {
            "_error": "HTTP 500",
            "_detail": "boom",
        }
        result = _normalize_health_payload(payload)
        assert result["availability"] == "degraded"
        assert "restart" in result["next_action"].lower()

    def test_degraded_payload_preserves_server_message(self):
        payload = {
            "status": "degraded",
            "message": "Upstream model server is unreachable.",
            "checks": {"upstream_ready": False},
        }
        result = _normalize_health_payload(payload)
        assert result["availability"] == "degraded"
        assert "upstream model server is unreachable" in result["message"].lower()


class TestDefaultIngestIdentity:
    def test_prefers_explicit_full_identity_env(self, monkeypatch):
        monkeypatch.setenv("CYMATIX_ORG", "SwiftWing")
        monkeypatch.setenv("CYMATIX_DEVICE", "Wing-21")
        monkeypatch.setenv("CYMATIX_USER", "Max")
        monkeypatch.setenv("CYMATIX_AGENT", "Laude")
        monkeypatch.setenv("CYMATIX_AGENT_KIND", "Claude-Code")
        monkeypatch.setenv("CYMATIX_MCP_HANDLE", "ignored-session")
        monkeypatch.setenv("CYMATIX_MCP_HOST", "ignored-host")

        result = _default_ingest_identity()

        assert result == {
            "org_id": "swiftwing",
            "party_id": "wing-21",
            "participant_handle": "max",
            "agent_handle": "laude",
            "agent_kind": "claude-code",
        }

    def test_falls_back_to_session_presence_env(self, monkeypatch):
        monkeypatch.delenv("CYMATIX_ORG", raising=False)
        monkeypatch.delenv("CYMATIX_DEVICE", raising=False)
        monkeypatch.delenv("CYMATIX_USER", raising=False)
        monkeypatch.delenv("CYMATIX_AGENT", raising=False)
        monkeypatch.delenv("CYMATIX_AGENT_KIND", raising=False)
        monkeypatch.setenv("CYMATIX_PARTY_ID", "swift_wing21")
        monkeypatch.setenv("CYMATIX_MCP_HANDLE", "laude")
        monkeypatch.setenv("CYMATIX_MCP_HOST", "claude-code")

        result = _default_ingest_identity()

        assert result == {
            "party_id": "swift_wing21",
            "agent_handle": "laude",
            "agent_kind": "claude-code",
        }


class TestRegisterWithRegistry:
    def test_register_with_registry_sends_env_vendor_host(self, monkeypatch, mock_bridge):
        """_register_with_registry reads CYMATIX_AGENT_KIND and CYMATIX_MCP_HOST
        from env and forwards them to AgentBridge.register_participant."""
        monkeypatch.setenv("CYMATIX_MCP_HANDLE", "laude")
        monkeypatch.setenv("CYMATIX_PARTY_ID", "swift_wing21")
        monkeypatch.setenv("CYMATIX_AGENT_KIND", "claude-code")
        monkeypatch.setenv("CYMATIX_MCP_HOST", "vscode")

        from cymatix_context import mcp_server
        mcp_server._register_with_registry()

        call = mock_bridge.register_participant_calls[-1]
        assert call["agent_kind"] == "claude-code"
        assert call["mcp_host"] == "vscode"
        assert call["handle"] == "laude"

    def test_register_with_registry_omits_unset_env(self, monkeypatch, mock_bridge):
        """If CYMATIX_AGENT_KIND is unset, registration sends None (not 'unknown')."""
        monkeypatch.delenv("CYMATIX_AGENT_KIND", raising=False)
        monkeypatch.setenv("CYMATIX_MCP_HOST", "antigravity")
        monkeypatch.setenv("CYMATIX_MCP_HANDLE", "raude")
        monkeypatch.setenv("CYMATIX_PARTY_ID", "party_test")

        from cymatix_context import mcp_server
        mcp_server._register_with_registry()

        call = mock_bridge.register_participant_calls[-1]
        assert call["agent_kind"] is None
        assert call["mcp_host"] == "antigravity"


def test_register_with_registry_calls_detect_ide(monkeypatch, mock_bridge):
    """_register_with_registry calls detect_ide() and forwards both fields."""
    monkeypatch.setenv("CYMATIX_MCP_HANDLE", "laude")
    monkeypatch.setenv("CYMATIX_PARTY_ID", "swift_wing21")
    monkeypatch.delenv("CYMATIX_MCP_HOST", raising=False)
    monkeypatch.setenv("VSCODE_PID", "9999")

    from cymatix_context import mcp_server
    mcp_server._register_with_registry()

    call = mock_bridge.register_participant_calls[-1]
    assert call["ide_detected"] == "vscode"
    assert call["ide_detection_via"] == "env:VSCODE_PID"


def test_register_with_registry_no_match_sends_none(monkeypatch, mock_bridge):
    """When fingerprint chain has no signal, ide_detected is None and via is no_match."""
    monkeypatch.setenv("CYMATIX_MCP_HANDLE", "laude")
    monkeypatch.setenv("CYMATIX_PARTY_ID", "swift_wing21")
    monkeypatch.delenv("CYMATIX_MCP_HOST", raising=False)
    monkeypatch.delenv("VSCODE_PID", raising=False)
    monkeypatch.delenv("CURSOR_TRACE_ID", raising=False)

    from cymatix_context import mcp_server
    mcp_server._register_with_registry()

    call = mock_bridge.register_participant_calls[-1]
    assert call["ide_detected"] is None
    assert call["ide_detection_via"] == "no_match"


class TestUnwrapContextList:
    """The MCP ``cymatix_context`` tool declares ``Dict[str, Any]`` but
    ``POST /context`` returns the Continue HTTP context-provider list
    shape. _unwrap_context_list bridges the two without breaking the
    HTTP layer for Continue IDE."""

    def test_single_entry_list_unwraps_to_dict(self):
        out = _unwrap_context_list(
            [{"name": "cymatix", "description": "...", "content": "x"}]
        )
        assert isinstance(out, dict)
        assert out["name"] == "cymatix"

    def test_error_envelope_dict_passes_through(self):
        envelope = {"_error": "cymatix unreachable", "_detail": "connection refused"}
        assert _unwrap_context_list(envelope) is envelope

    def test_raw_envelope_dict_passes_through(self):
        envelope = {"_raw": "not-json bytes"}
        assert _unwrap_context_list(envelope) is envelope

    def test_unexpected_multi_entry_list_wrapped_with_diagnostic(self):
        out = _unwrap_context_list([{"a": 1}, {"b": 2}])
        assert isinstance(out, dict)
        assert out["items"] == [{"a": 1}, {"b": 2}]
        assert "_note" in out

    def test_empty_list_wrapped_with_diagnostic(self):
        out = _unwrap_context_list([])
        assert isinstance(out, dict)
        assert out["items"] == []


def test_cymatix_context_unwraps_continue_list_shape(monkeypatch):
    """End-to-end: cymatix_context tool returns a flat dict even though
    /context responds with the Continue list shape. This is the failure
    the AI-user feedback hit on origin/master@93deaf2."""
    from cymatix_context import mcp_server

    captured: dict = {}

    def _fake_http(method, path, body=None):
        captured["call"] = (method, path, body)
        # Mirror what the real /context endpoint returns — a single-entry
        # list whose entry is the Continue context-provider dict.
        return [{
            "name": "cymatix",
            "description": "cymatix context",
            "content": "<cymatix>example</cymatix>",
        }]

    monkeypatch.setattr(mcp_server, "_http", _fake_http)
    out = mcp_server.cymatix_context("what does the splice step do?")
    assert isinstance(out, dict), f"expected dict, got {type(out).__name__}: {out!r}"
    assert out["content"] == "<cymatix>example</cymatix>"
    # Verify the call was made with the expected shape so we don't
    # accidentally regress the body payload.
    method, path, body = captured["call"]
    assert (method, path) == ("POST", "/context")
    assert body["query"] == "what does the splice step do?"


def test_context_posts_canonical_model_fields(monkeypatch):
    """Canonical MCP arguments reach /context without a retired alias."""
    from cymatix_context import mcp_server

    captured = {}

    def fake_http(method, path, body=None):
        captured.update({"method": method, "path": path, "body": body})
        return [{"name": "Cymatix Genome Context", "content": "ok"}]

    monkeypatch.setattr(mcp_server, "_http", fake_http)
    mcp_server.cymatix_context(
        "explain routing",
        model="gpt-5",
        caller_model_class="frontier",
    )

    assert captured["body"]["model"] == "gpt-5"
    assert captured["body"]["caller_model_class"] == "frontier"
    assert "downstream_model" not in captured["body"]


def test_explicit_class_overrides_configured_default(monkeypatch):
    """A tool caller, rather than the startup default, chooses its class."""
    from cymatix_context import mcp_server

    sent = {}
    monkeypatch.setattr(mcp_server, "MCP_CALLER_MODEL_CLASS_DEFAULT", "small_moe")
    monkeypatch.setattr(
        mcp_server,
        "_http",
        lambda _method, _path, body=None: sent.update(body or {}) or [],
    )

    mcp_server.cymatix_context("q", caller_model_class="frontier")

    assert sent["caller_model_class"] == "frontier"


def test_explicit_class_overrides_environment_default(monkeypatch):
    """The resolved import-time default cannot override an explicit call."""
    from cymatix_context import mcp_server

    sent = {}
    monkeypatch.setenv("CYMATIX_CALLER_MODEL_CLASS", "small_moe")
    monkeypatch.setattr(mcp_server, "MCP_CALLER_MODEL_CLASS_DEFAULT", "small_moe")
    monkeypatch.setattr(
        mcp_server,
        "_http",
        lambda _method, _path, body=None: sent.update(body or {}) or [],
    )

    mcp_server.cymatix_context("q", caller_model_class="frontier")

    assert sent["caller_model_class"] == "frontier"


@pytest.mark.parametrize("configured", ["generic", "small_moe", "frontier"])
def test_configured_caller_model_class_accepts_supported_values(configured):
    """Each documented startup class is accepted without normalization drift."""
    from cymatix_context import mcp_server

    assert mcp_server._configured_caller_model_class(configured) == configured


def test_configured_caller_model_class_uses_schema_default(monkeypatch):
    """An absent setting preserves the schema-defined generic default."""
    from cymatix_context import mcp_server
    from cymatix_context.schemas import CALLER_MODEL_CLASS_DEFAULT

    monkeypatch.delenv("CYMATIX_CALLER_MODEL_CLASS", raising=False)

    assert mcp_server._configured_caller_model_class(None) == CALLER_MODEL_CLASS_DEFAULT


def test_packet_is_model_independent(monkeypatch):
    """Packet retrieval never sends model-policy knobs to its own route."""
    from cymatix_context import mcp_server

    sent = {}
    monkeypatch.setattr(
        mcp_server,
        "_http",
        lambda _method, _path, body=None: sent.update(body or {}) or {},
    )

    mcp_server.cymatix_context_packet("q")

    assert "model" not in sent
    assert "caller_model_class" not in sent


@pytest.mark.parametrize("tool", [
    "cymatix_context", "cymatix_document_query",
    "cymatix_context_packet", "cymatix_refresh_targets",
    "cymatix_fingerprint", "cymatix_document_fingerprint",
    "cymatix_splice_preview", "cymatix_document_preview",
])
def test_search_tools_send_the_configured_party(monkeypatch, tool):
    """Every search is filtered by party, so these must name the one ingest files under."""
    from cymatix_context import mcp_server

    sent = []

    def _fake_http(_method, path, body=None):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        sent.append(body if body is not None else {k: v[0] for k, v in query.items()})
        return {}

    monkeypatch.setattr(mcp_server, "_http", _fake_http)
    for key in ("CYMATIX_PARTY_ID", "CYMATIX_DEVICE", "CYMATIX_PARTY"):
        monkeypatch.delenv(key, raising=False)

    # Nothing configured: ingest leaves the party to the server, so do these.
    getattr(mcp_server, tool)("q")
    assert "party_id" not in sent[-1]

    # Unescaped, "&" would cut the value short in the preview's query string.
    monkeypatch.setenv("CYMATIX_PARTY_ID", " Alice&Co ")
    getattr(mcp_server, tool)("q")
    assert sent[-1]["query"] == "q"
    assert sent[-1]["party_id"] == "alice&co" == _default_ingest_identity()["party_id"]

    token = mcp_server._identity_headers.set({"party": "bob"})
    try:
        getattr(mcp_server, tool)("q")
    finally:
        mcp_server._identity_headers.reset(token)
    assert sent[-1]["party_id"] == "bob"


_HTTP_ERROR_BODY_MAX_BYTES = 8 * 1024
_HTTP_ERROR_STRING_MAX_CHARS = 512
_HTTP_ERROR_ALLOWED_MAX_ITEMS = 16
_HTTP_ERROR_ALLOWED_ITEM_MAX_CHARS = 128


class _RecordingBody(io.BytesIO):
    """In-memory HTTP error body that records bounded reads."""

    def __init__(self, body: bytes):
        super().__init__(body)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


def _http_error_with_body(body: bytes, *, code: int = 400):
    source = _RecordingBody(body)
    return (
        urllib.error.HTTPError(
            "http://127.0.0.1:11437/context",
            code,
            "Bad Request",
            {},
            source,
        ),
        source,
    )


def test_http_error_preserves_context_validation_payload(monkeypatch):
    """Structured route validation remains actionable to the MCP caller."""
    from cymatix_context import mcp_server

    error, source = _http_error_with_body(
        b'{"error":"Invalid caller_model_class",'
        b'"allowed":["generic","small_moe","frontier"]}'
    )
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=error))

    result = mcp_server._http("POST", "/context", {"query": "q"})

    assert result["_error"] == "HTTP 400"
    assert result["error"] == "Invalid caller_model_class"
    assert result["allowed"] == ["generic", "small_moe", "frontier"]
    assert source.read_sizes == [_HTTP_ERROR_BODY_MAX_BYTES + 1]


def test_http_error_drops_unknown_sensitive_json_fields(monkeypatch):
    """Only documented route errors reach an MCP caller from JSON bodies."""
    from cymatix_context import mcp_server

    body = json.dumps(
        {
            "error": "Invalid caller_model_class",
            "allowed": ["generic", "small_moe", "frontier"],
            "token": "super-secret-token",
            "raw_environment": {"CYMATIX_API_KEY": "super-secret-key"},
            "debug_trace": "sensitive trace",
        }
    ).encode("utf-8")
    error, _source = _http_error_with_body(body)
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=error))

    result = mcp_server._http("POST", "/context", {"query": "q"})

    assert result == {
        "_error": "HTTP 400",
        "error": "Invalid caller_model_class",
        "allowed": ["generic", "small_moe", "frontier"],
    }


def test_http_error_bounds_safe_json_fields(monkeypatch):
    """Approved JSON error values cannot consume an unbounded MCP response."""
    from cymatix_context import mcp_server

    body = json.dumps(
        {
            "error": "e" * (_HTTP_ERROR_STRING_MAX_CHARS + 10),
            "allowed": [
                "a" * (_HTTP_ERROR_ALLOWED_ITEM_MAX_CHARS + 10)
                for _ in range(_HTTP_ERROR_ALLOWED_MAX_ITEMS + 3)
            ],
            "detail": "diagnostic exception text must not be forwarded",
        }
    ).encode("utf-8")
    assert len(body) <= _HTTP_ERROR_BODY_MAX_BYTES
    error, _source = _http_error_with_body(body)
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=error))

    result = mcp_server._http("POST", "/context", {"query": "q"})

    assert len(result["error"]) == _HTTP_ERROR_STRING_MAX_CHARS
    assert len(result["allowed"]) == _HTTP_ERROR_ALLOWED_MAX_ITEMS
    assert all(
        len(item) == _HTTP_ERROR_ALLOWED_ITEM_MAX_CHARS
        for item in result["allowed"]
    )
    assert "detail" not in result


@pytest.mark.parametrize(
    ("body", "body_kind"),
    [
        (
            b'{"error":"' + b"x" * _HTTP_ERROR_BODY_MAX_BYTES + b'"}',
            "json",
        ),
        (b"not-json:" + b"x" * _HTTP_ERROR_BODY_MAX_BYTES, "non-json"),
    ],
    ids=("oversized-json", "oversized-non-json"),
)
def test_http_error_rejects_oversized_bodies_without_echo(
    monkeypatch, body, body_kind
):
    """Overflowing JSON and text error bodies are neither parsed nor echoed."""
    from cymatix_context import mcp_server

    assert len(body) > _HTTP_ERROR_BODY_MAX_BYTES
    error, source = _http_error_with_body(body)
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=error))

    result = mcp_server._http("POST", "/context", {"query": "q"})

    assert result == {
        "_error": "HTTP 400",
        "_detail": "HTTP error response body exceeded 8192-byte safety limit.",
    }
    assert source.read_sizes == [_HTTP_ERROR_BODY_MAX_BYTES + 1], body_kind


def test_http_error_keeps_non_json_detail_bounded(monkeypatch):
    """A normal-size non-JSON error retains the legacy capped detail field."""
    from cymatix_context import mcp_server

    error, _source = _http_error_with_body(b"x" * 700)
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=error))

    result = mcp_server._http("POST", "/context", {"query": "q"})

    assert result == {"_error": "HTTP 400", "_detail": "x" * 500}


def test_cymatix_announce_tool_calls_bridge_announce(monkeypatch, mock_bridge):
    """The cymatix_announce MCP tool delegates to AgentBridge.announce()."""
    from cymatix_context import mcp_server
    # Force the module to think it's registered so cymatix_announce proceeds
    mcp_server._registered_bridge = mock_bridge
    result = mcp_server.cymatix_announce(
        model_id="claude-opus-4-7",
        ide_override=None,
    )
    call = mock_bridge.announce_calls[-1]
    assert call["model_id"] == "claude-opus-4-7"
    assert call["ide_override"] is None


# ── Lean MCP surface profile (issue #219 Slice 3) ────────────────────


def _reload_mcp(monkeypatch, *, full: bool):
    """Reimport the MCP module under the given CYMATIX_MCP_FULL setting."""
    import importlib

    if full:
        monkeypatch.setenv("CYMATIX_MCP_FULL", "1")
    else:
        monkeypatch.delenv("CYMATIX_MCP_FULL", raising=False)
    import cymatix_context.mcp.mcp_server as m

    return importlib.reload(m)


@pytest.fixture
def restore_mcp_profile():
    """Restore the module to its production default (lean) after the test."""
    yield
    import importlib
    import os

    os.environ.pop("CYMATIX_MCP_FULL", None)
    import cymatix_context.mcp.mcp_server as m

    importlib.reload(m)


def test_lean_mcp_profile_is_default(monkeypatch, restore_mcp_profile):
    """Unset CYMATIX_MCP_FULL → only the core tools are registered. After the
    0.8.5 clean break there are no helix_* compat aliases, so the lean surface
    is exactly the 11 canonical cymatix_* core tools: the original 5 (issue
    #219) + cymatix_announce, plus the 5 cymatix_document_* aliases promoted
    into the core set by R4/#87 (Rosetta Tier 2)."""
    m = _reload_mcp(monkeypatch, full=False)
    names = set(m.mcp._tool_manager._tools.keys())
    assert names == set(m._effective_core_tools())
    assert set(m._MCP_CORE_TOOLS) <= names
    assert len(names) == 11


def test_lean_profile_is_exactly_the_core_set():
    """The portable skill and the default MCP surface cannot drift apart."""
    from cymatix_context import mcp_server

    assert mcp_server._effective_core_tools() == {
        "cymatix_context",
        "cymatix_context_packet",
        "cymatix_ingest",
        "cymatix_health",
        "cymatix_sessions_list",
        "cymatix_announce",
        "cymatix_document_get",
        "cymatix_document_query",
        "cymatix_document_preview",
        "cymatix_document_fingerprint",
        "cymatix_document_neighbors",
    }


def test_protocol_namespace_and_context_schema_are_stable():
    """The MCP namespace stays stable while context exposes canonical fields."""
    from cymatix_context import mcp_server

    assert mcp_server.mcp.name == "cymatix"
    schema = mcp_server.mcp._tool_manager._tools["cymatix_context"].parameters
    assert {"model", "caller_model_class"} <= set(schema["properties"])
    assert "downstream_model" not in schema["properties"]


def test_full_mcp_surface_is_opt_in(monkeypatch, restore_mcp_profile):
    """CYMATIX_MCP_FULL=1 → the whole surface is exposed, core included."""
    m = _reload_mcp(monkeypatch, full=True)
    names = set(m.mcp._tool_manager._tools.keys())
    assert set(m._MCP_CORE_TOOLS) <= names
    # Non-core admin/diagnostic/legacy-alias tools return only under the
    # full flag. cymatix_gene_get is the legacy (soft-deprecated, #87 R4)
    # counterpart of the now-core cymatix_document_get.
    assert {"cymatix_stats", "cymatix_swap_db", "cymatix_gene_get"} <= names
    assert len(names) > len(m._MCP_CORE_TOOLS)


def test_apply_mcp_profile_never_prunes_core(monkeypatch, restore_mcp_profile):
    """The prune reports only non-core removals and leaves core intact."""
    m = _reload_mcp(monkeypatch, full=True)  # start from the full surface
    monkeypatch.delenv("CYMATIX_MCP_FULL", raising=False)
    removed = m._apply_mcp_profile()
    assert set(removed).isdisjoint(m._effective_core_tools())
    assert set(m.mcp._tool_manager._tools.keys()) == set(m._effective_core_tools())
    # Idempotent: a second application removes nothing.
    assert m._apply_mcp_profile() == []
