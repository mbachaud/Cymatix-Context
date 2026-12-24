"""
MCP server for cymatix — exposes cymatix as a first-class tool inside MCP hosts.

Thin adapter: stdio JSON-RPC server that declares a handful of tools and
proxies each call to cymatix's HTTP API. Lets Claude Code / Claude Desktop
/ Cursor consume cymatix without any HTTP client boilerplate in the host.

Tools exposed:
    Retrieval / knowledge store:
      cymatix_context         — main retrieval (the big one)
      cymatix_context_packet  — agent-safe packet with freshness labels +
                               refresh plan (per agent-context-index
                               build spec, 2026-04-17)
      cymatix_refresh_targets — just the reread plan for an edit/ops task
      cymatix_stats           — knowledge store health + size
      cymatix_ingest          — add content to the knowledge store
      cymatix_resonance       — four-primitive introspection chart (ΣĒMA +
                               cymatic + harmonic + neighbor set) — new in
                               2026-04-14, see server.py:/debug/resonance
      cymatix_consolidate     — distill the session buffer into
                               consolidated knowledge documents

    Session registry:
      cymatix_sessions_list   — list active participants (filter by party,
                               status, workspace)
      cymatix_session_recent  — documents authored by a handle, chronological

    HITL events:
      cymatix_hitl_emit       — record a Human-In-The-Loop pause event
      cymatix_hitl_recent     — query recent HITL events

    Operational:
      cymatix_health          — compressor / documents / upstream readiness probe
      cymatix_metrics_tokens  — session + lifetime token counters
      cymatix_bridge_status   — federation/bridge inbox + signal state

    Introspection / debugging:
      cymatix_gene_get        — fetch a single document by ID
      cymatix_neighbors       — kept for compatibility; always empty (SEMA removed, #593)
      cymatix_splice_preview  — dry-run retrieval pipeline (skip splice)

    Software-vocabulary aliases (per docs/ROSETTA.md; R4/#87 core-set
    promotion -- these five ship in the lean default surface):
      cymatix_document_get         — alias for cymatix_gene_get
      cymatix_document_query       — alias for cymatix_context
      cymatix_document_preview     — alias for cymatix_splice_preview
      cymatix_document_fingerprint — alias for cymatix_fingerprint
      cymatix_document_neighbors   — alias for cymatix_neighbors
      All five are thin pass-throughs; callers should prefer the
      ``document_*`` names in new code. Legacy names remain valid but
      carry a deprecation nudge in their docstrings -- no removals.

Run (stdio transport — what MCP hosts spawn):
    python -m cymatix_context.mcp_server

Configure in Claude Code .mcp.json:
    {
      "mcpServers": {
        "cymatix-context": {
          "command": "python",
          "args": ["-m", "cymatix_context.mcp_server"],
          "env": {
            "CYMATIX_MCP_URL": "http://127.0.0.1:11437"
          }
        }
      }
    }

Env:
    CYMATIX_MCP_URL        - cymatix HTTP base URL (default http://127.0.0.1:11437)
    CYMATIX_MCP_TIMEOUT    - per-request timeout in seconds (default 30)
    CYMATIX_MCP_HANDLE     - live MCP session handle for registry presence
    CYMATIX_PARTY_ID       - party/device id for session presence; also the
                           ingest default when CYMATIX_DEVICE is unset
    CYMATIX_MCP_HOST       - MCP host/tool family for presence tags
    CYMATIX_ORG            - ingest attribution org id
    CYMATIX_DEVICE         - ingest attribution device/party id override
    CYMATIX_USER           - ingest attribution human participant handle
    CYMATIX_AGENT          - ingest attribution AI agent handle
    CYMATIX_AGENT_KIND     - optional ingest attribution agent kind
                           (defaults to CYMATIX_MCP_HOST when omitted)
    CYMATIX_MCP_FULL       - expose the full 24+-tool surface. Default (unset)
                           serves the lean 11-tool core (cymatix_context,
                           cymatix_context_packet, cymatix_ingest, cymatix_health,
                           cymatix_sessions_list, cymatix_announce, plus the
                           five canonical cymatix_document_* aliases --
                           R4/#87 Tier 2) to cut per-turn schema tokens for
                           agent sessions. Set 1/true/yes/on for the full
                           admin/diagnostic/debug surface, including the
                           legacy bio-named tools cymatix_document_* now
                           fronts.
    CYMATIX_MCP_COMPAT   - historical; unread by current versions.


Composition hook: Headroom already ships `codebase-memory-mcp` (manual
install, off-by-default as of 2026-04-14 per Tejas on Discord). Its
scope is the call graph — `trace_call_path(function_name, direction)`
etc — NOT compression. Composition story:

  1. User-facing: cymatix-mcp spawns codebase-memory-mcp as a child and
     re-exports its tools (`cymatix_trace_calls` etc) — user's .mcp.json
     stays one entry.
  2. Internal: cymatix's /context retrieval becomes a CLIENT of
     codebase-memory-mcp — call-path relevance gets added as a retrieval
     tier, invisible to the MCP host.

See note at bottom of this file for the sketch.
"""

from __future__ import annotations

import contextvars
import hmac
import json
import logging
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

# mcp 2.x home of the ergonomic server API (FastMCP's successor). The class
# is re-exported at ``mcp.server.MCPServer``; we import from the defining
# submodule so the test guards (`importorskip("mcp.server.mcpserver")`) track
# exactly what this module needs. See docs/design/2026-08-16-mcp-2x-migration.md.
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from ..identity.party import env_party_id
from ..schemas import CALLER_MODEL_CLASS_DEFAULT, CallerModelClass

log = logging.getLogger("cymatix.mcp")

# `or`: a host whose URL setting was left blank passes an empty string.
CYMATIX_URL = (os.environ.get("CYMATIX_MCP_URL") or "http://127.0.0.1:11437").rstrip("/")
TIMEOUT_S = float(os.environ.get("CYMATIX_MCP_TIMEOUT", "30"))

# HTTP error bodies originate outside the adapter. Eight KiB easily holds the
# compact validation envelopes returned by Cymatix routes while preventing an
# upstream error page from consuming the MCP caller's context or memory.
_HTTP_ERROR_BODY_MAX_BYTES = 8 * 1024
_HTTP_ERROR_STRING_MAX_CHARS = 512
_HTTP_ERROR_ALLOWED_MAX_ITEMS = 16
_HTTP_ERROR_ALLOWED_ITEM_MAX_CHARS = 128

_CALLER_MODEL_CLASS_ALLOWED = frozenset(item.value for item in CallerModelClass)


def _configured_caller_model_class(value: Optional[str] = None) -> str:
    """Return the validated adapter-wide caller-model-class default."""
    raw = value if value is not None else os.environ.get("CYMATIX_CALLER_MODEL_CLASS")
    if raw is None or not str(raw).strip():
        return CALLER_MODEL_CLASS_DEFAULT
    normalized = str(raw).strip()
    if normalized not in _CALLER_MODEL_CLASS_ALLOWED:
        allowed = ", ".join(sorted(_CALLER_MODEL_CLASS_ALLOWED))
        raise ValueError(
            "Invalid CYMATIX_CALLER_MODEL_CLASS="
            f"{normalized!r}; allowed values: {allowed}"
        )
    return normalized


MCP_CALLER_MODEL_CLASS_DEFAULT = _configured_caller_model_class()


def _bounded_http_error_string(value: Any) -> Optional[str]:
    """Return a route-safe error string with a fixed MCP response bound."""
    if not isinstance(value, str):
        return None
    return value[:_HTTP_ERROR_STRING_MAX_CHARS]


def _safe_http_error_payload(payload: Any) -> Dict[str, Any]:
    """Keep only validation-safe, bounded JSON error fields from an HTTP route."""
    if not isinstance(payload, dict):
        return {}

    result: Dict[str, Any] = {}
    error = _bounded_http_error_string(payload.get("error"))
    if error is not None:
        result["error"] = error

    # /fingerprint currently emits ``detail: str(exc)`` on internal errors,
    # so JSON detail/message fields are not safe to expose over MCP.
    allowed = payload.get("allowed")
    if isinstance(allowed, list):
        result["allowed"] = [
            item[:_HTTP_ERROR_ALLOWED_ITEM_MAX_CHARS]
            for item in allowed[:_HTTP_ERROR_ALLOWED_MAX_ITEMS]
            if isinstance(item, str)
        ]
    return result

# Stable session_id for this MCP subprocess lifetime. Used to attribute
# every `cymatix_context` call from this host to the same row in
# session_delivery_log, so already-delivered documents can be elided with a
# pointer stub on subsequent calls within the same MCP session. Prefer
# CYMATIX_MCP_HANDLE when set (hosts commonly set "laude", "raude", etc);
# otherwise fall back to "mcp-<pid>" which is still stable for one
# subprocess lifetime. Matches the _register_with_registry() handle
# scheme, so the session_id here aligns with the registry participant.
MCP_SESSION_ID = os.environ.get("CYMATIX_MCP_HANDLE", f"mcp-{os.getpid()}")

# Agent label passed to cymatix's per-agent telemetry path. Same handle the
# session registry uses, so dashboards align with attribution. CYMATIX_AGENT
# is the canonical env var; CYMATIX_MCP_HANDLE is the older host-set
# fallback (Claude Code, OpenWebUI, etc. commonly set this).
MCP_AGENT_HANDLE: Optional[str] = (
    os.environ.get("CYMATIX_AGENT") or os.environ.get("CYMATIX_MCP_HANDLE") or None
)  # import-time snapshot, back-compat alias only; call sites use _request_identity()

# Per-request identity from the HTTP transport's X-Cymatix-{Agent,User,Party}
# headers. Only the HTTP ASGI wrapper ever sets it, so stdio never sees it.
_identity_headers: "contextvars.ContextVar[Dict[str, str]]" = contextvars.ContextVar(
    "cymatix_mcp_identity_headers", default={}
)


# True only while the HTTP ASGI wrapper is serving a request.
_http_transport: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "cymatix_mcp_http_transport", default=False
)
_forwarded_auth_header: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "cymatix_mcp_forwarded_auth", default=None
)


def _apply_http_session_policy(body: Dict[str, Any], session_id: Optional[str]) -> None:
    """HTTP transport only: never use the shared process session id.

    The per-process MCP_SESSION_ID would be shared by unrelated remote
    clients, so they would elide each other's documents, and a caller-supplied
    ``session_id`` would let a remote client touch another session's working
    set. Over HTTP any session id is dropped and elision is turned off.
    stdio leaves the body untouched.
    """
    if not _http_transport.get():
        return
    body.pop("session_id", None)
    body["ignore_delivered"] = True


def _header_identity(key: str) -> Optional[str]:
    return _identity_headers.get().get(key) or None


def _request_identity() -> Dict[str, Optional[str]]:
    """Identity for outgoing requests: HTTP headers first, then env, then host.

    Keys ``agent``, ``user``, ``party``. Over stdio the contextvar is never
    set, so this is the env lookup the module used to do at import.
    """
    agent = (
        _header_identity("agent")
        or os.environ.get("CYMATIX_AGENT")
        or os.environ.get("CYMATIX_MCP_HANDLE")
        or None
    )
    user = _header_identity("user") or os.environ.get("CYMATIX_USER") or None
    return {"agent": agent, "user": user, "party": _default_party_id()}

# Set by _register_with_registry on success; consumed by the
# cymatix_announce MCP tool to PATCH the same participant row.
_registered_bridge: Optional[Any] = None


def _default_party_id() -> str:
    """Resolve a party_id without hardcoded project defaults.

    Same resolution as the server's ``_local_attribution_defaults``
    (``identity.party.env_party_id``): CYMATIX_PARTY_ID > CYMATIX_DEVICE
    (unless it is a hardware pin such as ``cpu``) > CYMATIX_PARTY >
    socket.gethostname(). Normalised (trimmed, lowercased) the way the
    server normalises a party_id, so /context finds what /ingest filed.
    Falls back to ``"unknown-host"`` only if the hostname lookup itself
    fails, so the caller always gets a usable string.
    """
    header_party = _normalize_identity_token(_header_identity("party"))
    if header_party:
        return header_party
    env_party = _normalize_identity_token(env_party_id())
    if env_party:
        return env_party
    try:
        return _normalize_identity_token(socket.gethostname()) or "unknown-host"
    except Exception:
        log.warning("socket.gethostname() failed for party_id", exc_info=True)
        return "unknown-host"


mcp = MCPServer("cymatix")


# ── HTTP helper ──────────────────────────────────────────────────────
# Keep it tiny: json-in / json-out, explicit timeout, structured errors
# that the MCP host can render instead of a crashed tool call.

def _request_headers(has_body: bool) -> Dict[str, str]:
    headers = {"Content-Type": "application/json"} if has_body else {}
    forwarded = _forwarded_auth_header.get()
    if forwarded:
        headers["Authorization"] = forwarded
        return headers
    # The server's optional [server] admin_token (or CYMATIX_API_TOKEN) guards
    # protected routes; without it those tools 401 when auth is enabled.
    token = (
        os.environ.get("CYMATIX_API_TOKEN", "").strip()
        or os.environ.get("CYMATIX_ADMIN_TOKEN", "").strip()
    )
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http(method: str, path: str, body: Optional[Dict] = None) -> Dict[str, Any]:
    url = f"{CYMATIX_URL}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers=_request_headers(data is not None),
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"_raw": raw}
    except urllib.error.HTTPError as exc:
        error_body = exc.read(_HTTP_ERROR_BODY_MAX_BYTES + 1)
        if len(error_body) > _HTTP_ERROR_BODY_MAX_BYTES:
            return {
                "_error": f"HTTP {exc.code}",
                "_detail": (
                    "HTTP error response body exceeded "
                    f"{_HTTP_ERROR_BODY_MAX_BYTES}-byte safety limit."
                ),
            }
        raw = error_body.decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            return {**_safe_http_error_payload(payload), "_error": f"HTTP {exc.code}"}
        # Preserved: _normalize_health_payload consumes this structured
        # shape to render a readable status card for the MCP host.
        return {"_error": f"HTTP {exc.code}", "_detail": raw[:500]}
    except urllib.error.URLError as exc:
        # Preserved: _normalize_health_payload branches on the literal
        # "cymatix unreachable" marker to surface a restart hint.
        return {
            "_error": "cymatix unreachable",
            "_detail": f"{exc.reason} at {url}",
            "_hint": (
                "Start `cymatix-launcher` (recommended) or run `cymatix` manually. "
                "If Cymatix is already running elsewhere, check CYMATIX_MCP_URL."
            ),
        }
    except Exception as exc:
        # Unexpected errors surface as real MCP errors (isError=true)
        # so hosts can distinguish them from structured transport
        # failures above. MCPServer wraps raised exceptions for us.
        log.warning(
            "cymatix-mcp _http(%s %s) unexpected failure", method, path, exc_info=True
        )
        raise


def _unwrap_context_list(result: Any) -> Dict[str, Any]:
    """Unwrap the Continue HTTP context-provider list shape into the flat
    dict that MCP tool consumers (and the ``Dict[str, Any]`` return-type
    annotation) expect.

    ``POST /context`` returns ``[response]`` — a single-entry list — to
    stay drop-in compatible with the Continue IDE HTTP context provider
    protocol. MCP hosts validate tool returns against their declared
    schema and reject a list when a dict was declared. This helper:

      * unwraps a single-entry dict list ``[{...}]`` → ``{...}``
      * passes through error envelopes already produced by ``_http``
        (``{_error: ...}``, ``{_raw: ...}``)
      * defensively wraps any unexpected list shape so MCP callers see
        a validatable dict plus a diagnostic note
    """
    if isinstance(result, list):
        if len(result) == 1 and isinstance(result[0], dict):
            return result[0]
        return {"items": result, "_note": "unexpected list shape from /context"}
    return result


def _normalize_health_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Project raw /health or transport errors into a stable status shape."""
    normalized: Dict[str, Any] = {"server": payload}

    if payload.get("_error") == "cymatix unreachable":
        normalized.update({
            "availability": "unavailable",
            "next_action": (
                "Run `cymatix-launcher` to start the canonical supervisor. "
                "If you intentionally run Cymatix elsewhere, update CYMATIX_MCP_URL."
            ),
            "message": payload.get("_detail", "Cymatix is unreachable."),
        })
        return normalized

    if payload.get("_error"):
        normalized.update({
            "availability": "degraded",
            "next_action": (
                "Inspect the server error details, then restart Cymatix with "
                "`cymatix-launcher` if the issue persists."
            ),
            "message": payload.get("_detail") or payload.get("_error"),
        })
        return normalized

    if payload.get("status") == "ok":
        genes = int(payload.get("documents", payload.get("genes", 0)) or 0)
        next_action = "Use `cymatix_context` for repo questions."
        if genes == 0:
            next_action = (
                "Cymatix is up but the genome is empty. Ingest project content "
                "or point Cymatix at the intended database before relying on retrieval."
            )
        normalized.update({
            "availability": "available",
            "next_action": next_action,
            "message": "Cymatix answered /health successfully.",
        })
        return normalized

    if payload.get("status") in {"degraded", "unavailable"}:
        normalized.update({
            "availability": payload.get("status"),
            "next_action": (
                payload.get("message")
                or "Inspect the Cymatix health payload, then restart with `cymatix-launcher` if needed."
            ),
            "message": payload.get("message", "Cymatix reported a degraded health state."),
        })
        return normalized

    normalized.update({
        "availability": "degraded",
        "next_action": (
            "Cymatix responded, but the health payload was unexpected. "
            "Check `/health`, then restart with `cymatix-launcher` if needed."
        ),
        "message": "Unexpected /health payload.",
    })
    return normalized


def _normalize_identity_token(value: Optional[str]) -> Optional[str]:
    """Normalize env-driven identity tokens to Cymatix's local-tier shape."""
    if not value:
        return None
    normalized = str(value).strip().lower()[:64]
    return normalized or None


def _explicit_party_id() -> Optional[str]:
    """The party a header or the env names, else None.

    Unlike ``_default_party_id`` this never guesses the hostname: with nothing
    configured the server picks the party, for ingest and searches alike.
    """
    return _normalize_identity_token(_header_identity("party") or env_party_id())


def _apply_party(body: Dict[str, Any]) -> None:
    """Name the caller's party, so a search finds what this shim ingested."""
    party_id = _explicit_party_id()
    if party_id:
        body["party_id"] = party_id


def _preview_path(query: str, max_genes: int) -> str:
    """The ``/debug/preview`` request both preview tools send."""
    params: Dict[str, Any] = {"query": query, "max_genes": int(max_genes)}
    _apply_party(params)
    return "/debug/preview?" + urllib.parse.urlencode(
        params, quote_via=urllib.parse.quote,
    )


def _document_path(gene_id: str) -> str:
    """The ``/genes/{id}`` request both document-get tools send."""
    params: Dict[str, Any] = {}
    _apply_party(params)
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"/genes/{urllib.parse.quote(gene_id)}" + (f"?{query}" if query else "")


def _default_ingest_identity() -> Dict[str, Any]:
    """Resolve explicit ingest attribution forwarded from the MCP process.

    Unlike registry presence, Cymatix's HTTP /ingest route runs in another
    process and cannot see this MCP process's env vars. We therefore ship
    the resolved identity over the wire so ingests can be attributed to the
    intended org/device/user/agent chain even when Cymatix was launched from
    a different shell.
    """
    org_id = _normalize_identity_token(os.environ.get("CYMATIX_ORG"))
    party_id = _explicit_party_id()
    participant_handle = _normalize_identity_token(
        _header_identity("user") or os.environ.get("CYMATIX_USER")
    )
    agent_handle = _normalize_identity_token(
        _header_identity("agent")
        or os.environ.get("CYMATIX_AGENT")
        or os.environ.get("CYMATIX_MCP_HANDLE")
    )
    agent_kind = _normalize_identity_token(
        os.environ.get("CYMATIX_AGENT_KIND") or os.environ.get("CYMATIX_MCP_HOST")
    )

    payload: Dict[str, Any] = {}
    if org_id:
        payload["org_id"] = org_id
    if party_id:
        payload["party_id"] = party_id
    if participant_handle:
        payload["participant_handle"] = participant_handle
    if agent_handle:
        payload["agent_handle"] = agent_handle
    if agent_kind:
        payload["agent_kind"] = agent_kind
    return payload


_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
# cymatix_context / cymatix_document_query are safe user reads (no delete/write
# intent), but stdio session delivery elision + access telemetry make repeated
# invocations non-idempotent.
_RETRIEVAL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
_WRITE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
_IDEMPOTENT_WRITE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_ADMIN_SWAP_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)


# ── Tool: cymatix_context ──────────────────────────────────────────────
# The main retrieval path — MCP hosts call this to get a compressed
# context window for a query. Returns the same shape as /context,
# minus streaming (MCP tools are one-shot).

@mcp.tool(annotations=_RETRIEVAL_ANNOTATIONS)
def cymatix_context(
    query: str,
    decoder_mode: Optional[str] = None,
    model: Optional[str] = None,
    caller_model_class: Optional[str] = None,
    session_id: Optional[str] = None,
    retrieval_profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a compressed context window for `query` from the cymatix knowledge store.

    decoder_mode: "condensed" (default), "broad", or "dense". Controls
        how documents are unfolded into tokens. "broad" → more documents, less
        per-document detail. "condensed" → fewer documents, more detail each.
    model: hint string so cymatix can size the budget for the
        target model (e.g. "claude-opus-4-6", "gpt-4").
    caller_model_class: retrieval/render policy: "generic", "small_moe",
        or "frontier". Explicit call values are validated by the HTTP server.
    session_id: explicit session id for the working-set register. When
        omitted, defaults to MCP_SESSION_ID (CYMATIX_MCP_HANDLE or
        mcp-<pid>) so every call from this MCP subprocess is attributed
        to the same session. Pass a fresh value to isolate benches.
    retrieval_profile: optional name of a server-side
        ``[retrieval_profiles.<name>]`` bundle of query-time retrieval
        knobs to run THIS search with (e.g. retry a miss under another
        profile). Omit, or pass "default", for the shipped defaults. An
        unknown name returns an error listing the allowed names.
    """
    body: Dict[str, Any] = {
        "query": query,
        "session_id": session_id or MCP_SESSION_ID,
        "caller_model_class": (
            caller_model_class
            if caller_model_class is not None
            else MCP_CALLER_MODEL_CLASS_DEFAULT
        ),
    }
    if decoder_mode:
        body["decoder_mode"] = decoder_mode
    if model is not None:
        body["model"] = model
    if retrieval_profile:
        body["retrieval_profile"] = retrieval_profile
    _apply_http_session_policy(body, session_id)
    _apply_party(body)
    agent_handle = _request_identity()["agent"]
    if agent_handle:
        # Plumb agent identity through so cymatix's per-agent telemetry
        # labels (request rate / latency by agent) reflect THIS shim,
        # not the bare CYMATIX_AGENT env on the cymatix server process.
        body["agent"] = agent_handle
    return _unwrap_context_list(_http("POST", "/context", body))


# ── Tool: cymatix_context_packet ───────────────────────────────────────
# Agent-safe retrieval per docs/specs/2026-04-17-agent-context-index-
# build-spec.md. Returns evidence labeled verified / stale_risk /
# needs_refresh plus explicit refresh_targets, instead of raw content.
# Use this when the agent needs to decide whether to act on retrieved
# evidence OR reread the source first.

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_context_packet(
    query: str,
    task_type: str = "explain",
    max_genes: int = 8,
    retrieval_profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Freshness-labeled evidence packet for agent-safe actions.

    Returns a packet with three evidence buckets and a refresh plan:
        verified         — fresh, authoritative, coordinate-aligned
        stale_risk       — relevant but aging or weakly grounded
        refresh_targets  — concrete sources to reread before action

    task_type: "plan" | "explain" | "review" | "edit" | "debug" | "ops"
        | "quote". Higher-risk types are stricter on freshness and
        coordinate confidence — "edit" and "ops" will flag marginal
        evidence that "explain" would accept.
    max_genes: primary retrieval top-K (1-32). Default 8; use 12 for the companion profile.

    Composition: freshness_score × authority × specificity gives
    live_truth; coordinate_confidence gates for "did we resolve to the
    right place." Notes include coordinate_confidence warnings when
    the retrieval may be off-target.

    retrieval_profile: optional server-side ``[retrieval_profiles.<name>]``
        to run this search with; omit or "default" for the shipped defaults.
    """
    body: Dict[str, Any] = {
        "query": query,
        "task_type": task_type,
        "max_genes": max_genes,
    }
    if retrieval_profile:
        body["retrieval_profile"] = retrieval_profile
    _apply_party(body)
    return _http("POST", "/context/packet", body)


# ── Tool: cymatix_refresh_targets ──────────────────────────────────────

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_refresh_targets(
    query: str,
    task_type: str = "edit",
    max_genes: int = 8,
) -> Dict[str, Any]:
    """Just the reread plan for a high-risk action.

    Returns refresh_targets only — skips the evidence buckets. Use this
    when the caller already has content cached and only needs to know
    which sources are stale enough that rereading is required before
    the action completes.

    Defaults to task_type="edit" because that's the usual caller.
    """
    body: Dict[str, Any] = {
        "query": query,
        "task_type": task_type,
        "max_genes": max_genes,
    }
    _apply_party(body)
    return _http("POST", "/context/refresh-plan", body)


# ── Tool: cymatix_stats ────────────────────────────────────────────────

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_stats() -> Dict[str, Any]:
    """Return knowledge store health + size stats.

    Gives document counts, lifecycle tier distribution, session info, current
    compressor model. Useful as a readiness probe or to confirm the
    knowledge store looks healthy before heavy retrieval work.
    """
    return _http("GET", "/stats")


# ── Tool: cymatix_ingest ───────────────────────────────────────────────

@mcp.tool(annotations=_WRITE_ANNOTATIONS)
def cymatix_ingest(
    content: str,
    content_type: str = "text",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Ingest raw text into the knowledge store.

    content_type: "text" | "markdown" | "python" | "rust" | ... — see
        cymatix's tree_chunker for the full list. Affects how content is
        split into documents.
    metadata: optional dict stamped onto every created document. Include
        "source_id" to make re-ingests idempotent.

    Attribution defaults come from this MCP process's env vars and are
    forwarded explicitly to Cymatix's 4-layer federation:
        CYMATIX_ORG -> org_id
        CYMATIX_DEVICE or CYMATIX_PARTY_ID -> party_id
        CYMATIX_USER -> participant_handle
        CYMATIX_AGENT or CYMATIX_MCP_HANDLE -> agent_handle
        CYMATIX_AGENT_KIND or CYMATIX_MCP_HOST -> agent_kind

    This keeps ingests correctly attributed even when the Cymatix HTTP
    server was launched from a different shell. See docs/FEDERATION_LOCAL.md.
    """
    body: Dict[str, Any] = {"content": content, "content_type": content_type}
    if metadata:
        body["metadata"] = metadata
    body.update(_default_ingest_identity())
    return _http("POST", "/ingest", body)


# ── Tool: cymatix_resonance ────────────────────────────────────────────

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_resonance(query: str, k: int = 10, downsample: int = 64) -> Dict[str, Any]:
    """Four-primitive introspection view for `query`.

    Returns the cymatic spectrum (256 -> `downsample` bins). The SEMA prime
    vector, the top-k SEMA neighbors and the
    co-activation edges (legacy: harmonic_links) among them were removed
    with SEMA in #593: those fields stay in the response, always null/empty.
    Read-only; safe to call anytime without affecting retrieval state.

    Use this when you want to debug *why* a query is retrieving what it
    does, or to visualize the knowledge store's local structure around a concept.
    """
    path = f"/debug/resonance?query={urllib.request.quote(query)}&k={k}&downsample={downsample}"
    return _http("GET", path)


# ── Tool: cymatix_hitl_emit ────────────────────────────────────────────
# Record a Human-In-The-Loop pause event from an MCP host. Storage and
# DAL shipped earlier (hitl_events table + registry.emit_hitl_event);
# this surface lets Claude Code / Desktop / Antigravity emit events
# without HTTP client boilerplate on their side.

@mcp.tool(annotations=_WRITE_ANNOTATIONS)
def cymatix_hitl_emit(
    pause_type: str,
    task_context: Optional[str] = None,
    resolved_without_operator: bool = False,
    tone_uncertainty: Optional[float] = None,
    risk_keywords: Optional[List[str]] = None,
    recoverability: Optional[str] = None,
    participant_id: Optional[str] = None,
    party_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a HITL (Human-In-The-Loop) pause event in the session registry.

    pause_type: one of "permission_request", "uncertainty_check",
        "rollback_confirm", "other". Unknown values coerce to "other".

    Chat-channel signals (optional — populate when the client's scorer
    infrastructure can compute them):
        tone_uncertainty: 0-1 proxy score of operator tone
        risk_keywords: list of trigger keywords spotted in the session
        recoverability: "recoverable" | "uncertain" | "lost"

    Participant resolution (pick the most specific you have):
        participant_id: explicit participant UUID (from /sessions/register)
        party_id: explicit party (if no participant)
        If neither is given, the party_id is derived from CYMATIX_PARTY_ID
        (or CYMATIX_DEVICE / CYMATIX_PARTY), falling back to
        socket.gethostname(). This ensures events always land somewhere
        rather than dropping silently.

    Returns {event_id, ok: true} on success, {error: str} on failure.
    Does not mutate knowledge store state; only writes to hitl_events.
    """
    body: Dict[str, Any] = {"pause_type": pause_type}

    if task_context:
        body["task_context"] = task_context
    if resolved_without_operator:
        body["resolved_without_operator"] = True

    chat_signals: Dict[str, Any] = {}
    if tone_uncertainty is not None:
        chat_signals["tone_uncertainty"] = tone_uncertainty
    if risk_keywords:
        chat_signals["risk_keywords"] = list(risk_keywords)
    if recoverability:
        chat_signals["recoverability"] = recoverability
    if chat_signals:
        body["chat_signals"] = chat_signals

    if participant_id:
        body["participant_id"] = participant_id

    # Default party from env (or hostname) so events don't drop when no
    # participant registration happened (e.g., MCP host didn't run
    # _register_with_registry or the registration failed silently).
    if not participant_id and not party_id:
        party_id = _default_party_id()
    if party_id:
        body["party_id"] = party_id

    return _http("POST", "/hitl/emit", body)


# ── Tool: cymatix_hitl_recent ──────────────────────────────────────────
# Query recent HITL events -- the inverse of cymatix_hitl_emit. Lets
# clients ask "has this operator been flagging events recently?"
# without a separate HTTP client.

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_hitl_recent(
    party_id: Optional[str] = None,
    pause_type: Optional[str] = None,
    since_ts: Optional[float] = None,
    limit: int = 20,
) -> Dict[str, Any]:
    """List recent HITL pause events, newest first.

    party_id: defaults to CYMATIX_PARTY_ID (or CYMATIX_DEVICE / CYMATIX_PARTY),
        then socket.gethostname(), so calls without args scope to this
        session's party. Pass an explicit party_id to override.
    pause_type: filter to one of "permission_request", "uncertainty_check",
        "rollback_confirm", "other".
    since_ts: Unix timestamp lower-bound filter.
    limit: max events to return (server caps at 500).

    Returns {events: [...], count: int}.
    """
    if party_id is None:
        party_id = _default_party_id()

    qs_parts = [f"party_id={urllib.request.quote(party_id)}"]
    if pause_type:
        qs_parts.append(f"pause_type={urllib.request.quote(pause_type)}")
    if since_ts is not None:
        qs_parts.append(f"since={since_ts}")
    qs_parts.append(f"limit={int(limit)}")

    return _http("GET", f"/hitl/recent?{'&'.join(qs_parts)}")


# ── Tool: cymatix_sessions_list ────────────────────────────────────────
# List active participants in the session registry. Lets MCP clients
# see peers -- "who else is working under this party right now?"

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_sessions_list(
    party_id: Optional[str] = None,
    status: str = "active",
    workspace: Optional[str] = None,
) -> Dict[str, Any]:
    """List participants from the session registry.

    party_id: scope to one party (default: all parties)
    status: "active" (default) | "stale" | "all" -- filters by last_heartbeat
    workspace: prefix match on participant workspace path

    Returns {participants: [...], count: int}. Useful for discovering
    other sibling sessions under the same party (laude, raude, gemini,
    batman, etc) without the caller needing the /sessions HTTP path.
    """
    qs_parts = []
    if party_id:
        qs_parts.append(f"party_id={urllib.request.quote(party_id)}")
    if status:
        qs_parts.append(f"status={urllib.request.quote(status)}")
    if workspace:
        qs_parts.append(f"workspace={urllib.request.quote(workspace)}")
    path = "/sessions" + (f"?{'&'.join(qs_parts)}" if qs_parts else "")
    return _http("GET", path)


# ── Tool: cymatix_session_recent ───────────────────────────────────────
# Documents authored by a specific handle, chronological. This is the
# reliable broadcast channel -- short notes surface here regardless of
# how much code/spec material lives in the knowledge store.

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_session_recent(
    handle: str,
    limit: int = 10,
    party_id: Optional[str] = None,
    since_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Recent documents authored by `handle`, newest first. No BM25 scoring.

    handle: session handle (e.g. "laude", "raude", "gemini", "batman")
    limit: max documents to return (default 10)
    party_id: optional scope -- narrows to a single party if a handle
        is reused across parties (uncommon).
    since_ts: optional Unix timestamp lower bound.

    Ideal for "what did raude just check in?" style peer awareness.
    """
    qs_parts = [f"limit={int(limit)}"]
    if party_id:
        qs_parts.append(f"party_id={urllib.request.quote(party_id)}")
    if since_ts is not None:
        qs_parts.append(f"since={since_ts}")
    path = f"/sessions/{urllib.request.quote(handle)}/recent?{'&'.join(qs_parts)}"
    return _http("GET", path)


# ── Tool: cymatix_consolidate ──────────────────────────────────────────
# Trigger session memory consolidation. Distills the session buffer
# into consolidated knowledge documents.

@mcp.tool(annotations=_WRITE_ANNOTATIONS)
def cymatix_consolidate() -> Dict[str, Any]:
    """Consolidate the current session buffer into long-term knowledge documents.

    Extracts only new facts, decisions, and discoveries from the
    buffered exchange stream, packing them as documents in the knowledge store.
    Cheap but non-idempotent -- call at natural checkpoints (end of
    task, before handoff) not on every turn.

    Returns {facts_extracted: int, gene_ids: [...]}.
    """
    return _http("POST", "/consolidate")


# ── Tool: cymatix_health ───────────────────────────────────────────────
# Lightweight readiness probe. Separate from cymatix_stats (which is
# heavier) -- useful for "is the server reachable / compressor configured?"
# checks without pulling full knowledge store aggregates.

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_health() -> Dict[str, Any]:
    """Compressor model, document count, upstream URL, and overall status.

    Cheaper than cymatix_stats -- returns just the readiness signals
    (status, compressor backend, total documents, upstream). Use this for
    connectivity probes; use cymatix_stats for detailed knowledge store health.
    """
    return _normalize_health_payload(_http("GET", "/health"))


# ── Tool: cymatix_swap_db ─────────────────────────────────────────────
# Hot-swap the knowledge store .db file without restarting the server.
# Useful for bench runs and multi-tenant exploration.

@mcp.tool(annotations=_ADMIN_SWAP_ANNOTATIONS)
def cymatix_swap_db(
    path: str,
    read_only: bool = False,
) -> Dict[str, Any]:
    """Hot-swap the knowledge store .db file without restarting the server.

    Switches the active knowledge store to a different SQLite database.
    Useful for bench runs, multi-tenant exploration, or A/B comparisons
    between different corpora.

    Args:
        path: Filesystem path to the .db file to swap in.
        read_only: If true, the new store rejects writes (upsert, link,
            touch, log_health) so bench runs cannot pollute the target.

    Returns:
        Swap result with old_path, new_path, gene count, and elapsed_ms.
    """
    return _http("POST", "/admin/swap-db", {
        "path": path,
        "read_only": read_only,
    })


# ── Tool: cymatix_announce ─────────────────────────────────────────────
# Self-report model identity + optional IDE override. Call once per
# session after cymatix_health so the dashboard can display the model
# in the agent badge tooltip.

@mcp.tool(annotations=_IDEMPOTENT_WRITE_ANNOTATIONS)
def cymatix_announce(
    model_id: str,
    ide_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Self-report the agent's model identity and (optionally) override
    the auto-detected IDE.

    Call this once per session, after your first ``cymatix_health`` call,
    so the dashboard can display your model in the agent badge tooltip.

    Args:
        model_id: Free-form model identifier. Examples:
            "claude-opus-4-7", "claude-sonnet-4-6", "gpt-5",
            "gemini-2-5-pro". The dashboard pretty-maps known IDs to
            display names; unknown IDs render verbatim.
        ide_override: Optional. Replaces the adapter's auto-detected
            IDE. Use only when env-var detection got it wrong.

    Returns:
        {"ok": True} on success, {"ok": False, "error": "..."} on
        failure. Failures are non-fatal — the rest of the session
        continues to work.
    """
    if _registered_bridge is None:
        return {
            "ok": False,
            "error": "Not yet registered with cymatix; announce skipped.",
        }
    success = _registered_bridge.announce(
        model_id=model_id,
        ide_override=ide_override,
    )
    return {"ok": success}


# ── Tool: cymatix_metrics_tokens ───────────────────────────────────────
# Session + lifetime token counters, exact-from-upstream when possible,
# char-estimate fallback. Surfaces cymatix's cost/savings story.

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_metrics_tokens() -> Dict[str, Any]:
    """Token counters for the current session and lifetime.

    Returns exact counts from upstream `usage` fields when available
    and char-count estimates otherwise, split into exact vs estimated
    buckets. Useful for answering "how much budget am I burning
    through /v1/chat/completions right now?".
    """
    return _http("GET", "/metrics/tokens")


# ── Tool: cymatix_bridge_status ────────────────────────────────────────
# Federation bridge state -- shared-dir location, signal list, inbox
# count. Pairs with the /bridge/collect + /bridge/signal endpoints
# which remain server-side only (writes are better done via cymatix_ingest
# or direct HTTP from a privileged client).

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_bridge_status() -> Dict[str, Any]:
    """Federation bridge status: shared_dir, inbox count, signal list.

    The bridge is cymatix's multi-instance handoff channel (laude ↔ raude
    ↔ batman etc). This tool is read-only; use it to check whether
    inbox items are waiting to be collected, or which signals are in
    flight between instances.
    """
    return _http("GET", "/bridge/status")


# ── Tool: cymatix_gene_get ─────────────────────────────────────────────
# Fetch a single document by ID. Indispensable for debugging retrieval
# results -- "what were this document's tags? what's the content?"

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_gene_get(gene_id: str) -> Dict[str, Any]:
    """Fetch a single document by ID (legacy name — prefer cymatix_document_get).

    Returns the full document model as JSON -- content, tags
    (domains, entities, intent, summary), signals (access_rate,
    co_activated_with), fragments, lifecycle tier, embedding vector.

    Use when investigating a specific retrieval result: "document X ranked
    #3, let me see what its tags were."

    Returns {error: str} if the gene_id is unknown.
    """
    return _http("GET", _document_path(gene_id))


# ── Tool: cymatix_neighbors ────────────────────────────────────────────
# Was a lightweight top-k SEMA neighbor search; SEMA was removed in #593.

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_neighbors(query: str, k: int = 10) -> Dict[str, Any]:
    """Kept for compatibility: always returns no neighbors (legacy name — prefer cymatix_document_neighbors).

    This was a top-k SEMA vector search. SEMA was removed in #593, so the
    response is {query, k, neighbors: [], count: 0, note}. Use
    cymatix_context or cymatix_document_preview to find related documents.
    """
    path = f"/debug/neighbors?query={urllib.request.quote(query)}&k={int(k)}"
    return _http("GET", path)


# ── Tool: cymatix_splice_preview ───────────────────────────────────────
# Dry-run the retrieval pipeline: extract -> retrieve -> candidates,
# SKIPS the expensive splice step. Answers "what WOULD be in the context
# window?" without paying full /context cost (no compressor calls).

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_splice_preview(query: str, max_genes: int = 12) -> Dict[str, Any]:
    """Preview which documents WOULD be selected for a query's context window (legacy name — prefer cymatix_document_preview).

    Runs the cheap half of the /context pipeline: query keyword
    extraction + multi-tier retrieve (tags, FTS,
    harmonic boost, TCM tiebreaker, access-rate tiebreaker), then
    STOPS before the splice step.

    Returns {query, extracted: {domains, entities}, candidates:
    [{rank, gene_id, score, preview, path, domains, entities,
    lifecycle tier}], count}.

    Much cheaper than a full /context call -- no compressor calls
    at all. Use for "why isn't query X surfacing document Y?" debugging
    without burning model quota on splice.
    """
    return _http("GET", _preview_path(query, max_genes))


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_fingerprint(
    query: str,
    max_results: Optional[int] = None,
    profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Return navigation-first retrieval fingerprints, not assembled content."""
    body: Dict[str, Any] = {"query": query}
    if max_results is not None:
        body["max_results"] = int(max_results)
    if profile:
        body["profile"] = profile
    _apply_party(body)
    return _http("POST", "/fingerprint", body)


# ── Software-vocabulary aliases (per docs/ROSETTA.md) ────────────────
# Pass-through tools registered under canonical software names. Body
# delegates to the legacy implementation -- same network call, same
# response shape, same behavior. Adding aliases instead of renaming
# keeps existing MCP clients working unchanged.
#
# Lexicon: see docs/ROSETTA.md for the full biology<->software map.

@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_document_get(document_id: str) -> Dict[str, Any]:
    """Fetch a single document by ID. Canonical alias for ``cymatix_gene_get``.

    Returns the full document model (content, tags, signals, fragments,
    lifecycle tier, embedding). 404 if unknown.

    Identical behavior to ``cymatix_gene_get`` -- prefer this name in
    new code.
    """
    return _http("GET", _document_path(document_id))


@mcp.tool(annotations=_RETRIEVAL_ANNOTATIONS)
def cymatix_document_query(
    query: str,
    decoder_mode: Optional[str] = None,
    model: Optional[str] = None,
    caller_model_class: Optional[str] = None,
    session_id: Optional[str] = None,
    retrieval_profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a compressed context window for ``query``. Canonical alias
    for ``cymatix_context``.

    Identical behavior and identical signature. Prefer this name in new
    code.

    model: hint string so cymatix can size the budget for the target
        model (e.g. "claude-opus-4-6", "gpt-4").
    caller_model_class: retrieval/render policy: "generic", "small_moe",
        or "frontier". Explicit call values are validated by the HTTP server.
    session_id: explicit session id for the working-set register. When
        omitted, defaults to MCP_SESSION_ID so repeated calls within
        this MCP subprocess elide already-delivered documents.
    retrieval_profile: optional server-side ``[retrieval_profiles.<name>]``
        to run this search with; omit or "default" for the shipped defaults.
        Deliveries under a named profile are elided only against that
        profile's earlier deliveries, so a retry is not hidden.
    """
    body: Dict[str, Any] = {
        "query": query,
        "session_id": session_id or MCP_SESSION_ID,
        "caller_model_class": (
            caller_model_class
            if caller_model_class is not None
            else MCP_CALLER_MODEL_CLASS_DEFAULT
        ),
    }
    if decoder_mode:
        body["decoder_mode"] = decoder_mode
    if model is not None:
        body["model"] = model
    if retrieval_profile:
        body["retrieval_profile"] = retrieval_profile
    _apply_http_session_policy(body, session_id)
    _apply_party(body)
    agent_handle = _request_identity()["agent"]
    if agent_handle:
        # Plumb agent identity through so cymatix's per-agent telemetry
        # labels (request rate / latency by agent) reflect THIS shim,
        # not the bare CYMATIX_AGENT env on the cymatix server process.
        body["agent"] = agent_handle
    return _unwrap_context_list(_http("POST", "/context", body))


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_document_preview(query: str, max_docs: int = 12) -> Dict[str, Any]:
    """Preview which documents WOULD be selected for a query. Canonical
    alias for ``cymatix_splice_preview``.

    Runs the retrieval pipeline through candidate selection, skips the
    final compression step. Cheap; no compressor calls. Prefer this
    name in new code.

    max_docs: forwarded to the underlying ``/debug/preview`` endpoint as
        ``max_genes`` -- same cap, canonical parameter name.
    """
    return _http("GET", _preview_path(query, max_docs))


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_document_fingerprint(
    query: str,
    max_results: Optional[int] = None,
    profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Canonical alias for ``cymatix_fingerprint``."""
    body: Dict[str, Any] = {"query": query}
    if max_results is not None:
        body["max_results"] = int(max_results)
    if profile:
        body["profile"] = profile
    _apply_party(body)
    return _http("POST", "/fingerprint", body)


@mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
def cymatix_document_neighbors(query: str, k: int = 10) -> Dict[str, Any]:
    """Kept for compatibility: always returns no neighbors. Canonical alias
    for ``cymatix_neighbors``.

    This was a top-k SEMA vector search; SEMA was removed in #593. The
    response is {query, k, neighbors: [], count: 0, note}. Use
    cymatix_context or cymatix_document_preview to find related documents.
    """
    path = f"/debug/neighbors?query={urllib.request.quote(query)}&k={int(k)}"
    return _http("GET", path)


# ── Future: codebase-memory-mcp composition ──────────────────────────
# Headroom's `codebase-memory-mcp` is a call-graph MCP (exists today,
# manual install only, still in testing per Tejas 2026-04-14). Two
# composition patterns:
#
#  A. Re-export (user sees 1 entry, gets both toolsets):
#     CYMATIX_EMBED_CODEGRAPH=1  → cymatix-mcp spawns codebase-memory-mcp
#                                as a stdio child, relays its tools
#                                under `cymatix_trace_calls` etc
#     CYMATIX_CODEGRAPH_PATH=...  → override binary path if not on PATH
#
#  B. Retrieval enrichment (invisible to host):
#     cymatix's /context internally queries codebase-memory-mcp for
#     call-path distance from query target, adds as a scoring tier.
#     No new MCP tools exposed — just smarter retrieval.
#
# Pattern A is the "reduce MCP count" story — useful once the user
# actually installs codebase-memory-mcp. Pattern B is the bigger long-
# term win: cymatix document scoring gains structural signal. Both deferred
# until codebase-memory-mcp stabilizes (currently off-by-default). Hook
# points: this file for A, cymatix_context/context_manager.py for B.


# ── MCP surface profile (per-turn token cost) ────────────────────────
# Every registered tool's name + description + JSON input schema is injected
# into the host's context on EVERY turn. The full 24+-tool surface costs
# ~4-5K tokens per agent session before any retrieval runs. Default to a lean
# core set (the agent loop: retrieve, agent-safe packet, ingest, health,
# sibling-agent awareness, model/session announce -- plus the five canonical
# document_* aliases, per R4/#87 soft-deprecation of the legacy bio-named
# tools); expose the full admin / diagnostic / debug surface (including the
# legacy bio-named tools that document_* now fronts) only when the operator
# opts in with CYMATIX_MCP_FULL=1. Lean-set growth is issue #219 Slice 3
# (original 5) + cymatix_announce + #87 Tier 2 (document_* promoted into
# core, 11 total); see
# docs/design/2026-07-05-efficiency-cost-reduction.md for the original
# rationale -- since superseded by the Rosetta Tier 2 canonical-name push.
_MCP_CORE_TOOLS = frozenset({
    "cymatix_context",         # primary retrieval — the big one
    "cymatix_context_packet",  # agent-safe bundle (know/miss + refresh plan)
    "cymatix_ingest",          # contribute to the knowledge store
    "cymatix_health",          # readiness probe
    "cymatix_sessions_list",   # sibling-agent awareness (identity contract)
    "cymatix_announce",        # descriptive model/session registration
    # Canonical software-vocabulary aliases (docs/ROSETTA.md, #87 R4) —
    # promoted into the lean default surface; their legacy bio-named
    # counterparts (cymatix_gene_get, cymatix_splice_preview,
    # cymatix_neighbors) stay registered under CYMATIX_MCP_FULL=1 only,
    # soft-deprecated via a docstring nudge -- no removals.
    "cymatix_document_get",
    "cymatix_document_query",
    "cymatix_document_preview",
    "cymatix_document_fingerprint",
    "cymatix_document_neighbors",
})

_TRUTHY = frozenset({"1", "true", "yes", "on"})

def _effective_core_tools() -> frozenset:
    """Lean-profile keep-set: the canonical cymatix_* core tools."""
    return _MCP_CORE_TOOLS


def _mcp_full_surface() -> bool:
    """True when the operator opts into the full tool surface (CYMATIX_MCP_FULL)."""
    return os.environ.get("CYMATIX_MCP_FULL", "").strip().lower() in _TRUTHY


# Read-only retrieval surface for remote clients over the HTTP transport: no
# ingest, no session mutation, no announce.
_REMOTE_READ_TOOLS = frozenset({
    "cymatix_context",
    "cymatix_context_packet",
    "cymatix_health",
    "cymatix_document_get",
    "cymatix_document_query",
    "cymatix_document_preview",
    "cymatix_document_fingerprint",
    "cymatix_document_neighbors",
})


def _apply_mcp_profile(
    server: MCPServer = mcp, profile: Optional[str] = None
) -> List[str]:
    """Prune tools from ``server`` according to ``profile``.

    ``None`` keeps the legacy behaviour (lean core set unless CYMATIX_MCP_FULL
    opts into the full surface); an explicit ``"lean"`` is the core set
    regardless of the environment, ``"full"`` removes nothing, ``"remote-read"``
    keeps only ``_REMOTE_READ_TOOLS``.

    Returns the names removed (empty list when the full surface is active).
    Uses MCPServer's public ``remove_tool``. For the legacy and lean profiles a
    failure is non-fatal and leaves the surface exposed (correctness over token
    savings); ``remote-read`` fails CLOSED: any failure raises, and the exposed
    names must be a subset of ``_REMOTE_READ_TOOLS`` afterwards.
    """
    strict = profile == "remote-read"
    if profile == "full" or (profile is None and _mcp_full_surface()):
        return []
    try:
        names = list(server._tool_manager._tools.keys())
    except Exception as exc:
        if strict:
            raise RuntimeError("could not enumerate MCP tools for remote-read") from exc
        log.warning("could not enumerate MCP tools; exposing full surface")
        return []
    keep = _REMOTE_READ_TOOLS if strict else _effective_core_tools()
    removed: List[str] = []
    for name in names:
        if name in keep:
            continue
        try:
            server.remove_tool(name)
            removed.append(name)
        except Exception as exc:
            if strict:
                raise RuntimeError(f"could not prune MCP tool {name} for remote-read") from exc
            log.warning("could not prune MCP tool %s; leaving it exposed", name)
    if strict:
        exposed = set(server._tool_manager._tools.keys())
        extra = exposed - _REMOTE_READ_TOOLS
        if extra:
            raise RuntimeError(f"remote-read exposes unexpected tools: {sorted(extra)}")
    if removed:
        log.info(
            "lean MCP profile: %d core tools exposed, %d hidden "
            "(set CYMATIX_MCP_FULL=1 for the full surface)",
            len(_MCP_CORE_TOOLS), len(removed),
        )
    return removed


# Prune to the lean core surface unless the operator opts into the full set.
_apply_mcp_profile()


def _register_with_registry() -> None:
    """Register this MCP process as a participant in the session registry.

    Closes the gap where MCP-host sessions (Claude Code, Claude Desktop,
    Antigravity, Cursor) did not appear in ``GET /sessions`` alongside
    laude/raude/taude. Each host spawns its own mcp_server process, so
    each gets its own participant_id under the configured party.

    Env vars (all optional — sensible defaults):
        CYMATIX_MCP_HANDLE   Handle for this session (default: mcp-<pid>).
                           Hosts SHOULD set this: "laude", "gemini", etc.
        CYMATIX_PARTY_ID     Party this participant belongs to. Falls
                           back to CYMATIX_DEVICE, CYMATIX_PARTY, then
                           socket.gethostname() — no hardcoded default.
        CYMATIX_MCP_HOST     MCP host name — used as a capability tag so
                           ``GET /sessions`` can tell which IDE spawned
                           this process. E.g. "claude-code",
                           "antigravity", "cursor". Default: "unknown".
                           The literal "unknown" default is normalised to
                           None at the wire level so the column is not
                           polluted with a sentinel string.
        CYMATIX_AGENT_KIND   Agent implementation flavour — e.g.
                           "claude-code", "gemini-cli", "codex". If
                           unset, None is passed to the bridge (no
                           default fallback).

    Registration failure is non-fatal — tool calls still proxy to the
    HTTP API. Logged as a warning so the user can diagnose.
    """
    try:
        from cymatix_context.bridge import AgentBridge
        from cymatix_context.launcher.ide_fingerprint import detect_ide
    except Exception as exc:
        log.warning("Registry bridge import failed, skipping registration: %s", exc)
        return

    handle = os.environ.get("CYMATIX_MCP_HANDLE", f"mcp-{os.getpid()}")
    party_id = _default_party_id()
    mcp_host_env = os.environ.get("CYMATIX_MCP_HOST", "unknown")
    agent_kind_env = os.environ.get("CYMATIX_AGENT_KIND")  # no default — None means "unset"
    # Normalize the literal "unknown" sentinel to None at the wire level
    # so the column doesn't get polluted with the env default.
    mcp_host = None if mcp_host_env == "unknown" else mcp_host_env
    workspace: Optional[str]
    try:
        workspace = os.getcwd()
    except Exception:
        workspace = None

    # Capability tags let GET /sessions consumers filter by host/role.
    # Use mcp_host_env (raw env value) to preserve backward compat with
    # older dashboard parsers that expect the "host:<x>" capability tag.
    capabilities = ["mcp_tools", f"host:{mcp_host_env}"]

    # IDE auto-detect via env-var fingerprint chain. Falls back to
    # (None, "no_match") when no signal — agent can later override via
    # cymatix_announce(ide_override=...).
    ide_detected, ide_detection_via = detect_ide()

    bridge = AgentBridge(cymatix_base_url=CYMATIX_URL)
    participant_id = bridge.register_participant(
        party_id=party_id,
        handle=handle,
        workspace=workspace,
        capabilities=capabilities,
        agent_kind=agent_kind_env,
        mcp_host=mcp_host,
        ide_detected=ide_detected,
        ide_detection_via=ide_detection_via,
        start_auto_heartbeat=True,
    )
    # Stash the bridge for the cymatix_announce tool to use later.
    if participant_id:
        global _registered_bridge
        _registered_bridge = bridge
        log.info(
            "Registered as %s (party=%s, kind=%s, host=%s, ide=%s/%s, pid=%d)",
            handle, party_id, agent_kind_env, mcp_host,
            ide_detected, ide_detection_via, os.getpid(),
        )
    else:
        log.warning(
            "Session registration failed (is cymatix running at %s?) "
            "— tool calls will still work",
            CYMATIX_URL,
        )


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("CYMATIX_MCP_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log.info("cymatix-mcp starting — proxying to %s (timeout=%.1fs)",
             CYMATIX_URL, TIMEOUT_S)

    # Registry handshake is best-effort: if cymatix is unreachable or the
    # bridge raises during register_participant() (auto-heartbeat thread
    # init, etc.), we must NOT propagate the failure — it kills the MCP
    # subprocess before mcp.run() enters the stdio handshake, which the
    # MCP host then reports as "Connection closed" after ~2s. See the
    # 2026-05-20 bench-debug session: every claude -p MCP attempt crashed
    # this way on Windows even with cymatix alive, because AgentBridge's
    # auto-heartbeat startup raised at registration time. Tool calls
    # themselves still proxy to the HTTP API independently — registry is
    # only used by cymatix_announce + dashboards.
    try:
        _register_with_registry()
    except Exception:
        log.exception(
            "Registry handshake failed — continuing without registration. "
            "Tool calls will still proxy to %s.", CYMATIX_URL,
        )

    mcp.run()


_IDENTITY_HEADER_NAMES = {
    b"x-cymatix-agent": "agent",
    b"x-cymatix-user": "user",
    b"x-cymatix-party": "party",
}


_IDENTITY_VALUE_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,64}$")
_warned_identity_headers: set = set()


def _parse_identity_headers(raw_headers) -> Dict[str, str]:
    """Pull the three identity headers out of ASGI headers.

    Values are stripped; empty means unset. A value that does not match
    ``^[A-Za-z0-9._:@-]{1,64}$`` is ignored (treated as unset, never
    truncated) and logged once per header name. The headers are self-asserted
    labels, not authentication.
    """
    found: Dict[str, str] = {}
    for name, value in raw_headers:
        lname = bytes(name).lower()
        key = _IDENTITY_HEADER_NAMES.get(lname)
        if key is None:
            continue
        text = bytes(value).decode("latin-1").strip()
        if not text:
            continue
        if not _IDENTITY_VALUE_RE.match(text):
            if lname not in _warned_identity_headers:
                _warned_identity_headers.add(lname)
                log.warning("ignoring invalid %s header value", lname.decode())
            continue
        found[key] = text
    return found


async def _send_status(send, status: int, body: bytes) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


class _IdentityASGI:
    """ASGI wrapper: optional bearer-token gate, and per-request identity."""

    def __init__(self, inner: Any, token: Optional[str] = None, forward_auth: bool = False) -> None:
        self.inner = inner
        self._token = token
        self._forward_auth = forward_auth

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _authorized(self, scope) -> bool:
        if not self._token and not self._forward_auth:
            return True
        for name, value in scope.get("headers", []):
            if bytes(name).lower() == b"authorization":
                parts = bytes(value).decode("latin-1").split(None, 1)
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    if self._token:
                        return hmac.compare_digest(
                            parts[1].strip().encode("utf-8"), self._token.encode("utf-8")
                        )
                    return bool(parts[1].strip())
        return False

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.inner(scope, receive, send)
            return
        if not self._authorized(scope):
            await _send_status(send, 401, b'{"error": "unauthorized"}')
            return
        token = _identity_headers.set(_parse_identity_headers(scope.get("headers", [])))
        flag = _http_transport.set(True)
        fwd_token = None
        if os.environ.get("CYMATIX_MCP_FORWARD_AUTH", "").strip().lower() in ("1", "true", "yes", "on"):
            for name, value in scope.get("headers", []):
                if bytes(name).lower() == b"authorization":
                    fwd_token = _forwarded_auth_header.set(bytes(value).decode("latin-1"))
                    break
        try:
            await self.inner(scope, receive, send)
        finally:
            if fwd_token is not None:
                _forwarded_auth_header.reset(fwd_token)
            _http_transport.reset(flag)
            _identity_headers.reset(token)


def build_http_app() -> Any:
    """Streamable-HTTP ASGI app for the current tool surface (stateless)."""
    from mcp.server.transport_security import TransportSecuritySettings

    allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    allowed_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    extra_hosts = os.environ.get("CYMATIX_MCP_ALLOWED_HOSTS", "").strip()
    if extra_hosts:
        allowed_hosts.extend(h.strip() for h in extra_hosts.split(",") if h.strip())
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    inner = mcp.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security
    )
    token = os.environ.get("CYMATIX_MCP_HTTP_TOKEN", "").strip() or None
    forward_auth = os.environ.get("CYMATIX_MCP_FORWARD_AUTH", "").strip().lower() in (
        "1", "true", "yes", "on"
    )
    return _IdentityASGI(inner, token, forward_auth=forward_auth)


def _check_upstream_requires_auth(base_url: str) -> None:
    """Refuse to start unless the upstream rejects an unauthenticated request (#618).

    A forward-auth listener with no local token accepts any non-empty bearer
    and leaves validation to the upstream cymatix server. ``GET /stats``
    without credentials must come back 401 or 403; anything else (2xx, another
    status, or no answer) means the access gate cannot be confirmed, so the
    listener does not bind.
    """
    url = f"{base_url}/stats"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.getcode()
    except urllib.error.HTTPError as exc:
        status = exc.code
    except (urllib.error.URLError, OSError) as exc:
        raise ValueError(
            f"could not verify that the upstream at {base_url} requires auth "
            f"({exc}); a non-loopback CYMATIX_MCP_FORWARD_AUTH listener without "
            "CYMATIX_MCP_HTTP_TOKEN starts only once the upstream answers 401/403 "
            "to an unauthenticated GET /stats"
        ) from exc
    if status in (401, 403):
        log.info("forward-auth: upstream %s requires auth (unauthenticated /stats -> %d)",
                 base_url, status)
        return
    raise ValueError(
        f"the upstream at {base_url} does not require auth (unauthenticated GET /stats "
        f"-> {status}); a non-loopback CYMATIX_MCP_FORWARD_AUTH listener without "
        "CYMATIX_MCP_HTTP_TOKEN would accept any bearer. Enable auth on the upstream "
        "([server] require_auth = true) or set CYMATIX_MCP_HTTP_TOKEN"
    )


def serve_http(
    port: int,
    profile: str = "lean",
    *,
    host: str = "127.0.0.1",
    upstream_url: Optional[str] = None,
) -> None:
    """Serve the MCP tools over streamable HTTP (loopback by default)."""
    global CYMATIX_URL
    probe_upstream = False
    if host not in ("127.0.0.1", "localhost", "::1"):
        allow_non_loopback = os.environ.get("CYMATIX_MCP_ALLOW_NON_LOOPBACK", "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        http_token = os.environ.get("CYMATIX_MCP_HTTP_TOKEN", "").strip()
        forward_auth = os.environ.get("CYMATIX_MCP_FORWARD_AUTH", "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        if not allow_non_loopback or (not http_token and not forward_auth):
            raise ValueError(
                "non-loopback MCP HTTP binds require CYMATIX_MCP_ALLOW_NON_LOOPBACK=1 "
                "and CYMATIX_MCP_HTTP_TOKEN or CYMATIX_MCP_FORWARD_AUTH=1"
            )
        # Without a local token, forward-auth makes the upstream the only gate.
        probe_upstream = forward_auth and not http_token
    import uvicorn

    logging.basicConfig(
        level=os.environ.get("CYMATIX_MCP_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if upstream_url:
        CYMATIX_URL = upstream_url.rstrip("/")
    if probe_upstream:
        _check_upstream_requires_auth(CYMATIX_URL)
    _apply_mcp_profile(mcp, profile)
    log.info("cymatix-mcp HTTP on %s:%d, profile=%s, proxying to %s",
             host, port, profile, CYMATIX_URL)
    log.info("exposed tools: %s", sorted(mcp._tool_manager._tools.keys()))
    try:
        _register_with_registry()
    except Exception:
        log.exception("Registry handshake failed — continuing without registration.")
    uvicorn.run(build_http_app(), host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
