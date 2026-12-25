"""Shared helpers for the Cymatix Context server package.

Contains module-level utility functions, background tasks, and proxy
helpers that are used across multiple route modules.  Extracted from the
monolithic ``server.py`` -- NO logic changes, pure code motion.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import getpass
import hmac
import logging
import os
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import clock
from ..accel import json_loads
from ..config import CymatixConfig
from ..context_manager import CymatixContextManager
from ..identity.party import env_party_id
from ..scoring.know_calibration import (
    calibration_from_config,
    load_calibration_and_inputs,
    producible_inputs,
)
from ..scoring.know_decision import (
    _agree_or_unknown,
    decide_know_or_miss,
    _is_code_shaped,
)
from ..schemas import KnowBlock, MissBlock

log = logging.getLogger("cymatix.server")

_LEARN_DISABLED_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _learn_disabled() -> bool:
    """True when Stage-6 persistence is turned off for this serve.

    Set ``CYMATIX_DISABLE_LEARN=1`` for read-only / ephemeral serving —
    benchmarks, evaluation harnesses, air-gapped read-only deploys — so that
    answering a query never mutates the knowledge store. By default every
    ``/v1/chat/completions`` call fires ``cymatix.learn`` -> ``genome.upsert_doc``
    in the background, persisting the query+response exchange as a new gene;
    during a bench that self-contaminates the served corpus with
    ``"User query: …"`` echo genes that later rank as perfect-lexical
    distractors (see docs/benchmarks/2026-07-05-sike-bedsweep-issue-resolutions.md,
    gap A2).
    """
    return os.environ.get("CYMATIX_DISABLE_LEARN", "").strip().lower() in _LEARN_DISABLED_TRUTHY


_CHECKPOINT_INTERVAL = 60  # seconds between background WAL checkpoints
_REGISTRY_SWEEP_INTERVAL = 60  # seconds between session registry status sweeps
_WAL_GAUGE_INTERVAL = 30  # seconds between WAL-size gauge emissions

# Module-level stash for paused compressor backends. Maps id(backend) ->
# original complete() method. Not persisted -- lost on server restart,
# which is fine because restart defaults to un-paused.
_paused_ribosomes: Dict[int, object] = {}

# Cardinality cap for the `agent` telemetry label. The known-agents
# allowlist below covers our shipped MCP-host handles; anything else gets
# folded into "other" to prevent a label-cardinality blow-up if a caller
# starts shipping per-pid handles or freeform strings. Operators who
# really want a custom label can extend this set via CYMATIX_AGENT_ALLOW.
_KNOWN_AGENTS_DEFAULT = frozenset({
    "laude", "raude", "taude", "gemini", "codex", "claude", "manual",
})


# ── Admin-surface auth (opt-in, 2026-08-08 audit) ────────────────────


# Store work for the routes. Bounded and persistent, because each thread that
# reads a store keeps its own reader connection open. Separate from asyncio's
# default pool, which /health uses: requests waiting for the store's write lock
# can fill this pool, and /health must still get a thread.
_STORE_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="cymatix-route")


async def run_store_call(fn, /, *args, **kwargs):
    """Run blocking store work for a route without blocking the event loop.

    Anything that can wait on the store's write lock, or scan a table, belongs
    here: one such call made directly in an ``async def`` route stops every
    other request, /health included, until it returns. Context variables carry
    over, as with ``asyncio.to_thread``.
    """
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_STORE_POOL, call)


def store_route(fn):
    """Make a plain ``def`` route handler run through :func:`run_store_call`.

    Not left to FastAPI's own handling of ``def`` routes: those threads exit
    when idle, and each would leave its reader connection behind.
    """
    @functools.wraps(fn)
    async def endpoint(*args, **kwargs):
        return await run_store_call(fn, *args, **kwargs)

    return endpoint


def build_admin_auth(config: CymatixConfig, *, org_scoped: bool = False):
    """Bearer-token guard for the admin surface (``/admin/*``, ``/ingest``,
    ``/consolidate``).

    Returns a FastAPI dependency. With the default ``[server]
    admin_token = ""`` the dependency returns immediately — no header is
    read, so untouched configs behave byte-identically. When a token is
    set, routes carrying this dependency demand ``Authorization: Bearer
    <token>`` and 401 otherwise. The token is read off *config* at request
    time and compared constant-time. Note the loopback default bind is
    not auth — any same-host process can reach the port.

    A verified plugin principal skips the token when an authz plugin decides
    access, or when it holds the global ``admin`` role. ``org_admin`` skips it
    only on ``org_scoped`` routes (``/ingest``, ``/trace/*``), whose handlers
    bound it to its own org; global operations (``/admin/*``, ``/consolidate``)
    stay closed to it.
    """
    bypass_roles = ("admin", "org_admin") if org_scoped else ("admin",)

    async def _require_admin_token(request: Request) -> None:
        sec = getattr(getattr(request.app, "state", None), "security", None)
        principal = getattr(request.state, "principal", None)
        if principal is not None and sec is not None:
            roles = getattr(principal, "roles", ()) or ()
            if getattr(sec, "authz_plugins", None) or any(r in roles for r in bypass_roles):
                return
        token = config.server.admin_token
        if not token:
            return
        supplied = request.headers.get("authorization", "")
        expected = f"Bearer {token}"
        if not hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="admin token required")

    return _require_admin_token


# ── Identity / attribution helpers ──────────────────────────────────


def _local_timezone() -> Optional[str]:
    """Resolve the local IANA timezone name for attribution.

    Order of precedence:
      1. ``CYMATIX_TZ`` env var (e.g., 'America/Los_Angeles', 'Europe/Berlin')
         -- the only path that guarantees an IANA name on Windows, where
         the OS exposes display names like 'Pacific Standard Time'.
      2. ``tzlocal.get_localzone_name()`` if the package is installed.
         Cross-platform, always returns IANA. Soft-import so we don't
         add a hard dependency.
      3. Stdlib ``datetime.now().astimezone().tzname()`` -- returns
         abbreviation on Linux/Mac (e.g., 'PDT') and display name on
         Windows ('Pacific Daylight Time'). Not IANA, but better than
         nothing for forensic value.
      4. ``time.tzname[time.daylight]`` -- last-ditch from the time module.
      5. ``'UTC'`` -- final fallback so attribution writes don't fail.

    Returns the resolved name as a string. Caller can normalize at
    query time if needed (Windows display names map cleanly to IANA via
    a small lookup table).

    The IANA name is a label for a DST rule set, NOT a location. It
    tells us the longitude band + DST policy the device is on, not the
    user's city or actual coordinates. See docs/FEDERATION_LOCAL.md
    "What timezone capture actually tells us" for the honest framing.
    """
    if tz := os.environ.get("CYMATIX_TZ"):
        return tz.strip()[:64] or None
    try:
        from tzlocal import get_localzone_name  # type: ignore
        name = get_localzone_name()
        if name:
            return str(name)[:64]
    except Exception:
        pass
    try:
        import datetime as _dt
        name = _dt.datetime.now().astimezone().tzname()
        if name:
            return name[:64]
    except Exception:
        pass
    try:
        import time as _time
        name = _time.tzname[1 if _time.daylight else 0]
        if name:
            return name[:64]
    except Exception:
        pass
    return "UTC"


def _local_attribution_defaults() -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Resolve OS-level 4-layer identity for trust-on-first-use attribution.

    Returns (user_handle, device, org, agent_handle):

        org           CYMATIX_ORG env       || 'local'
        device        CYMATIX_PARTY_ID env  || CYMATIX_DEVICE env (unless it
                                             holds a hardware device name
                                             such as ``cpu``: that is a
                                             hardware pin, not a party)
                                          || CYMATIX_PARTY env (legacy)
                                          || socket.gethostname()
                      (``identity.party.env_party_id``)
        user_handle   CYMATIX_USER env      || CYMATIX_AGENT env (legacy fallback
                                             -- when only CYMATIX_AGENT is set,
                                             treat it as the human handle so
                                             pre-4-layer setups don't break)
                                          || getpass.getuser()
        agent_handle  CYMATIX_AGENT env     || None (no AI agent -- manual ingest)

    The legacy/back-compat note: pre-4-layer code overloaded CYMATIX_AGENT
    as the "handle" of whoever was acting (could be human or AI). When
    CYMATIX_USER is now also set, we honor the new split. When only
    CYMATIX_AGENT is set without CYMATIX_USER, we keep treating it as the
    handle (preserves the prior commit's behaviour) AND also surface it
    as agent_handle so the agents table picks it up.

    Any field may be None -- /ingest tolerates None on every axis and
    falls through to writing whichever subset resolved cleanly.

    See docs/FEDERATION_LOCAL.md for the full design.
    """
    # Org (top layer)
    org = os.environ.get("CYMATIX_ORG") or "local"

    # Device (PC) -- the party name from the environment, then hostname.
    try:
        device = env_party_id() or socket.gethostname()
    except Exception:
        device = None

    # Agent (AI persona) -- explicit only. None means "manual / no agent".
    agent_handle = os.environ.get("CYMATIX_AGENT") or None

    # User (human) -- CYMATIX_USER wins; otherwise we have to pick one of
    # CYMATIX_AGENT (legacy back-compat) or OS user. Logic: if CYMATIX_USER
    # is set, use it. Else if CYMATIX_AGENT is set AND CYMATIX_USER is not,
    # the user must be the OS account that started the process (we can't
    # tell from env alone). Use OS user.
    try:
        user_handle = os.environ.get("CYMATIX_USER") or getpass.getuser()
    except Exception:
        user_handle = None

    # Normalize: lowercase, strip whitespace, sanity-cap length
    def _norm(v):
        if not v:
            return None
        s = str(v).strip().lower()[:64]
        return s or None

    return _norm(user_handle), _norm(device), _norm(org), _norm(agent_handle)


def _normalize_identity_token(value: Optional[str]) -> Optional[str]:
    """Normalize request-supplied identity tokens to local-tier shape."""
    if not value:
        return None
    normalized = str(value).strip().lower()[:64]
    return normalized or None


# ``[session] default_party_id`` value that means "not configured": the
# anonymous party is then the local device, as /ingest has always attributed it.
_UNSET_DEFAULT_PARTY = frozenset({"", "default"})


def _anonymous_party_id(config: Any) -> Optional[str]:
    """The party an anonymous request that names none acts as.

    One answer for /ingest (attribution) and /context, /fingerprint
    (retrieval filter), so a caller that never passes ``party_id`` finds the
    documents it ingested. ``[session] default_party_id`` wins when set to
    anything but ``"default"``; otherwise the local device party from
    ``_local_attribution_defaults`` (CYMATIX_DEVICE / CYMATIX_PARTY /
    hostname). Before 2026-12-21 /context used the literal ``"default"``
    while /ingest used the device, so anonymous documents were invisible to
    anonymous queries.
    """
    session = getattr(config, "session", None)
    configured = _normalize_identity_token(getattr(session, "default_party_id", None))
    if configured and configured not in _UNSET_DEFAULT_PARTY:
        return configured
    return _local_attribution_defaults()[1]


def _is_local_operator(principal: Any) -> bool:
    """Whether a signed-in caller is whoever runs this server: it proved that
    with ``[server] admin_token``. It acts as the anonymous party, because that
    is who it is once sign-in is switched off again."""
    return getattr(principal, "auth_method", None) == "bearer_admin"


def _request_party_id(principal: Any, data: dict, config: Any) -> Optional[str]:
    """The party a retrieval request acts as; it finds that party's documents
    and the ones nobody owns.

    In order: a verified principal's party, the body's ``party_id``, the
    anonymous party (anonymous callers and the admin token), ``[session]
    default_party_id``.
    Normalised as /ingest does, so a party finds what was filed under it
    whatever its case.
    """
    is_authed = (
        principal is not None
        and getattr(principal, "auth_method", "anonymous") != "anonymous"
    )
    if is_authed and getattr(principal, "party_id", None):
        party_id = _normalize_identity_token(principal.party_id)
    else:
        party_id = _normalize_identity_token(data.get("party_id"))
    if party_id is None:
        party_id = (
            None if is_authed and not _is_local_operator(principal) else _anonymous_party_id(config)
        ) or config.session.default_party_id
    return party_id


def _agent_allowlist() -> frozenset[str]:
    extra = os.environ.get("CYMATIX_AGENT_ALLOW", "")
    if not extra:
        return _KNOWN_AGENTS_DEFAULT
    extra_set = {
        t for t in (s.strip().lower() for s in extra.split(","))
        if t and t != "other" and t != "unknown"
    }
    return _KNOWN_AGENTS_DEFAULT | extra_set


def _resolve_caller_agent(request, data: dict) -> str:
    """Pick the agent label for a /context request.

    Precedence:
      1. body ``agent`` field -- explicit caller-provided handle
      2. header ``X-Cymatix-Agent`` -- for callers that can't shape the body
      3. env ``CYMATIX_AGENT`` -- per-process default set by the host bat /
         shim (start-cymatix-tray.bat, MCP shim, etc.)
      4. ``"unknown"`` -- last-resort label so the metric always carries
         a value (avoiding NULL-style gaps that confuse stacked-area
         dashboards).

    Returns a normalized lowercase handle. Unknown handles outside the
    allowlist collapse to ``"other"`` to keep Prometheus label
    cardinality bounded.
    """
    candidates = (
        data.get("agent") if isinstance(data, dict) else None,
        request.headers.get("x-cymatix-agent") if request is not None else None,
        os.environ.get("CYMATIX_AGENT"),
    )
    handle = None
    for c in candidates:
        normalized = _normalize_identity_token(c)
        if normalized:
            handle = normalized
            break
    if handle is None:
        return "unknown"
    return handle if handle in _agent_allowlist() else "other"


# ── Retrieval decision helpers ──────────────────────────────────────


def _compute_know_or_miss_block(
    *,
    cymatix: "CymatixContextManager",
    window,  # ContextWindow
    query: str,
    query_scope=None,
    party_id: Optional[str] = None,
):
    """Run the Stage 6 know/miss discriminator for a finished /context turn.

    Pulls together the four discriminator inputs from the manager and
    the knowledge store's per-call state, then defers the actual decision to
    ``decide_know_or_miss``. Returns ``KnowBlock | MissBlock | None`` --
    None only on hard-failure paths (the route falls back gracefully
    instead of bubbling).

    Stage 7 (2026-05-08) hooks the freshness pipeline here:
      * top-1 mtime revalidation via ``freshness.revalidate_and_mark``
      * Path-A supersession check via ``freshness.check_superseded``
      * ``health.freshness_min`` plumbed through to ``compute_confidence``
        for the beta5 contribution.

    ``party_id`` is the asking party and ``query_scope`` the request's limit:
    a miss names a newer document only if both allow it. Everything else read
    here is a document already delivered, or scores the search already
    filtered.
    """
    # Pull retrieval scores. Issue #350 (W1.6b): prefer the request-scoped
    # snapshot the pipeline attached to the window — the genome-global
    # ``last_query_scores`` may already hold a CONCURRENT request's
    # publication by the time this runs, so reading it here reported the
    # wrong request's confidence. The genome-global map stays as the
    # fallback for windows that predate the snapshot (e.g. packet-path
    # callers that never ran build_context).
    _win_scores = getattr(window, "retrieval_scores", None)
    raw_scores = (
        _win_scores if _win_scores is not None
        else (cymatix.genome.last_query_scores or {})
    )
    if raw_scores:
        sorted_scores = sorted(raw_scores.values(), reverse=True)
        top_score = float(sorted_scores[0])
        score_gap = float(sorted_scores[0] - sorted_scores[1]) if len(sorted_scores) > 1 else float(sorted_scores[0])
        # Score ratio (top1 / 2nd) used by MissBlock for downstream
        # debugging -- falls back to top_score for the singleton case.
        ratio = float(sorted_scores[0] / sorted_scores[1]) if len(sorted_scores) > 1 and sorted_scores[1] > 0 else float(sorted_scores[0])
    else:
        top_score = 0.0
        score_gap = 0.0
        ratio = 0.0

    # Lexical-dense agreement from per-tier contribution map. #350: same
    # window-first read as raw_scores above.
    _win_contrib = getattr(window, "tier_contributions", None)
    tier_contrib = (
        _win_contrib if _win_contrib is not None
        else (getattr(cymatix.genome, "last_tier_contributions", {}) or {})
    )
    # #482: None (unknown) when no dense lane ran, not False.
    lex_dense_agree = _agree_or_unknown(tier_contrib, k=3)

    # Coordinate confidence -- promoted to first-class in Stage 6 (section 9).
    # Lazy-import to avoid a server -> context_packet -> server cycle.
    from ..context_packet import _coordinate_confidence
    from ..genome import Gene as _GeneType  # for type discipline below

    # Re-fetch the retrieved documents by id via the polymorphic citation
    # lookup so we can run path-grain coverage. Cheap (documents are 1-row
    # reads). Uses ``get_citation_rows`` so sharded mode resolves through
    # fingerprint_index instead of the empty main.db genes table — see
    # issue #104.
    gene_ids = list(window.expressed_gene_ids or [])
    genes: list = []
    top_gene = None
    if gene_ids:
        try:
            row_map = cymatix.genome.get_citation_rows(gene_ids)
            # Preserve the response order (same as expressed_gene_ids).
            for gid in gene_ids:
                r = row_map.get(gid)
                if r is None:
                    continue
                # Build a tiny Document-like proxy object -- _coordinate_confidence
                # and the beacon both only need ``source_id``.
                class _GeneProxy:
                    __slots__ = ("gene_id", "source_id")
                    def __init__(self, gid, sid):
                        self.gene_id = gid
                        self.source_id = sid
                genes.append(_GeneProxy(gid, r["source_id"]))
            if genes:
                top_gene = genes[0]
        except Exception:
            log.debug("Stage-6 gene fetch for coordinate_confidence failed", exc_info=True)

    # #482: nothing delivered = coordinate unknown, not "wrong location".
    coord_conf = _coordinate_confidence(query, genes) if genes else None

    # Calibration -- prefer the manager's already-loaded config ([know] is
    # a first-class config section since the 2026-06-12 default-honesty
    # pass); fall back to the disk shim for stub managers without .config.
    _live_cfg = getattr(cymatix, "config", None)
    if _live_cfg is not None and getattr(_live_cfg, "know", None) is not None:
        cal = calibration_from_config(_live_cfg.know)
        # #482: inputs the enabled lanes can produce -- toggling a lane is
        # picked up here, no calibration edit needed.
        live_inputs = producible_inputs(_live_cfg)
    else:
        cal, live_inputs = load_calibration_and_inputs()

    # Stage 7 (spec section 3) -- freshness_min from the rebuilt _compute_health.
    # ``ContextHealth.freshness_min`` is Optional[float]; None falls
    # through to compute_confidence as "freshness unknown" (neutral).
    freshness_min = getattr(window.context_health, "freshness_min", None)

    # Stage 7 (spec section 5) -- top-1 source revalidation. Need a real Document
    # (not just the source-id proxy used for the beacon) to read
    # ``last_verified_at``. Fetch only top-1 to keep latency bounded
    # (~3 stat calls warm = sub-millisecond per spec section 5).
    freshness_status: Optional[str] = None
    successor_source_id: Optional[str] = None
    if top_gene is not None and gene_ids:
        try:
            from ..retrieval.freshness import (
                apply_freshness_basis,
                check_superseded,
                revalidate_and_mark,
            )

            top_gid = gene_ids[0]
            # Polymorphic single-doc fetch so sharded mode opens the
            # right shard via fingerprint_index instead of reading the
            # empty main.db genes table (issue #104). Returns a full
            # Gene; the freshness helpers only read source_id,
            # last_verified_at, epigenetics, supersedes.
            top_gene_obj = cymatix.genome.get_doc(top_gid)
            if top_gene_obj is not None:
                # Build a minimal Document-shaped object the freshness
                # helpers can read. We forward only the fields they
                # touch so a bare Gene with extra unset attributes
                # doesn't drift into the freshness code paths.
                class _FreshGeneProxy:
                    __slots__ = (
                        "gene_id", "source_id",
                        "last_verified_at", "epigenetics", "supersedes",
                    )
                    def __init__(self, gid, sid, lva, epi, sup):
                        self.gene_id = gid
                        self.source_id = sid
                        self.last_verified_at = lva
                        self.epigenetics = epi
                        self.supersedes = sup

                top_proxy = _FreshGeneProxy(
                    top_gene_obj.gene_id,
                    getattr(top_gene_obj, "source_id", None),
                    getattr(top_gene_obj, "last_verified_at", None),
                    getattr(top_gene_obj, "epigenetics", None),
                    getattr(top_gene_obj, "supersedes", None),
                )

                now_ts = clock.now()
                # Read-only contract -- /context is a read endpoint, so
                # mark_verified is a no-op here. The cache MAY still
                # update (in-memory; not a knowledge store write).
                try:
                    freshness_status = revalidate_and_mark(
                        cymatix.genome,
                        top_proxy,
                        mtime_cache=cymatix._mtime_cache,
                        now_ts=now_ts,
                        read_only=True,
                    )
                except Exception:
                    log.debug("Stage-7 revalidate failed", exc_info=True)
                    freshness_status = None
                # #482: [context] freshness_basis="source" reads a source
                # this machine cannot find as unknown, not stale.
                _ctx_cfg = getattr(_live_cfg, "context", None)
                freshness_status = apply_freshness_basis(
                    freshness_status,
                    getattr(_ctx_cfg, "freshness_basis", "clock"),
                )

                try:
                    successor_source_id = check_superseded(
                        cymatix.genome, top_proxy,
                        party_id=party_id, query_scope=query_scope,
                    )
                except Exception:
                    log.debug("Stage-7 supersession check failed", exc_info=True)
                    successor_source_id = None
        except Exception:
            log.debug("Stage-7 top-1 fetch failed", exc_info=True)

    # The Stage-7 cold-tier peek (MissBlock reason "cold") searched by SEMA
    # vector and was removed with SEMA in #593.

    # #482: [know] model = "lanes" -- dense-free confidence over what this
    # query actually produced (scoring/know_lanes.py). Any failure falls back
    # to the legacy logistic rather than breaking the route.
    confidence_override = None
    _know_cfg = getattr(_live_cfg, "know", None)
    _lanes = getattr(_know_cfg, "model", "legacy") == "lanes"
    if _lanes and raw_scores:
        try:
            from ..scoring.know_lanes import fused_order, model_from_know, served_lanes_confidence

            reader = getattr(cymatix.genome, "read_conn", None)

            def _text_of(gid):
                if reader is None:
                    return None
                hit = reader.execute("SELECT content FROM genes WHERE gene_id = ?", (gid,)).fetchone()
                return hit[0] if hit and isinstance(hit[0], str) else None

            order = fused_order(raw_scores)
            confidence_override = served_lanes_confidence(
                model_from_know(_know_cfg),
                scores=raw_scores, tier_contributions=tier_contrib, query=query,
                top1_text=_text_of(order[0]) if order else None, coordinate_confidence=coord_conf,
                text_of=_text_of,
            )
        except Exception:  # noqa: BLE001 -- intentional recovery boundary
            log.warning("know lanes model failed; using the legacy logistic", exc_info=True)
            confidence_override = None

    return decide_know_or_miss(
        window=window,
        query=query,
        top_score=top_score,
        score_gap=score_gap,
        lexical_dense_agree=lex_dense_agree,
        coordinate_confidence=coord_conf,
        top_gene=top_gene,
        ratio=ratio,
        calibration=cal,
        freshness_min=freshness_min,
        freshness_status=freshness_status,
        successor_source_id=successor_source_id,
        live_inputs=live_inputs,
        confidence_override=confidence_override,
        store_calibrated=True if _lanes else None,
    )


def _compute_plr_confidence(
    cymatix: "CymatixContextManager",
    config: CymatixConfig,
    query: str,
    *,
    now_ts: Optional[float] = None,
    retrieval_scores: Optional[dict] = None,
    tier_contributions: Optional[dict] = None,
) -> Optional[dict]:
    """Score the just-completed retrieval with the PLR query-quality head.

    Called after ``build_context_packet``. Issue #350 (W1.6b):
    ``retrieval_scores`` / ``tier_contributions`` are the request-scoped
    snapshot the packet builder captured under the store lock right after
    its retrieval (``packet.retrieval_scores`` / ``packet.tier_contributions``)
    — prefer them, because the genome-global ``last_query_scores`` /
    ``last_tier_contributions`` may already hold a CONCURRENT request's
    publication by the time this runs. ``None`` (legacy direct callers)
    falls back to the genome-global read. Returns a dict suitable for JSON
    serialization (prob_B, logit, score_A, high_risk, artifact_label_set)
    or None when the fuser can't be loaded / scored.

    This is a **query-level** head. Every candidate in a given retrieval has
    the same feature vector, so callers should treat ``plr_confidence`` as a
    query-quality signal, not a per-document ranking input. See
    ``cymatix_context/fusion_plr.py`` docstring for the trade-off.
    """
    try:
        from ..retrieval import fusion_plr
    except ImportError:
        return None
    # #219 slice 5: thread [plr] expected_sha256 through — a configured pin
    # now actually verifies (empty "" -> None keeps the sidecar-.sha256 path
    # byte-identical to the pre-wiring default). getattr: duck-typed test
    # configs (SimpleNamespace plr stubs) predate the field.
    fuser = fusion_plr.get_fuser(
        config.plr.model_path,
        expected_sha256=getattr(config.plr, "expected_sha256", "") or None,
    )
    if fuser is None:
        return None

    # 1. Aggregate tier_totals across all documents in the current retrieval.
    #    Mirrors the CWoLa-logger aggregation at server.py ~line 898.
    #    #350: snapshot-first read (see docstring).
    tier_contrib_all = (
        tier_contributions
        if tier_contributions is not None
        else (getattr(cymatix.genome, "last_tier_contributions", {}) or {})
    )
    tier_totals: dict[str, float] = {}
    for contribs in tier_contrib_all.values():
        for tier, score in contribs.items():
            tier_totals[tier] = tier_totals.get(tier, 0.0) + score

    # 2. Window features -- skip when no session context is available; the
    #    fuser treats missing window entries as zero, same as training.
    window_features: Optional[dict] = None
    try:
        from ..identity import cwola
        # /context/packet doesn't currently thread a session_id through the
        # call, so we can't ask for sliding-window correlations. Leaving
        # window_features empty is the honest move; the classifier trains
        # on rows where the window extractor also degrades gracefully.
        _ = cwola  # keep the import available for future session threading
    except ImportError:
        pass

    # 3. cos(query_sema, top_candidate_sema) needed the SEMA codec, removed
    #    in #593. The fuser takes None as "unavailable", which is what it
    #    always got at defaults (SEMA off since 2026-08-19).
    cos_qc: Optional[float] = None

    out = fuser.query_confidence(tier_totals, window_features, cos_qc)
    out["high_risk"] = out["prob_B"] > config.plr.high_risk_threshold
    out["artifact_label_set"] = fuser.meta.get("label_set")
    return out


def _merge_tier_contributions(base: dict, extra: dict) -> dict:
    """Merge per-document tier contributions without mutating inputs."""
    merged = {gid: dict(contribs) for gid, contribs in (base or {}).items()}
    for gid, contribs in (extra or {}).items():
        row = merged.setdefault(gid, {})
        for tier, score in contribs.items():
            row[tier] = row.get(tier, 0.0) + score
    return merged


def _probe_upstream(upstream_url: str, timeout_s: float = 1.0) -> Dict[str, object]:
    """Best-effort readiness probe for the configured upstream model server.

    Cymatix most often fronts Ollama, but we tolerate any OpenAI-compatible
    upstream by probing a few common endpoints and treating any non-5xx
    response as "reachable". This avoids false greens when the model server
    is entirely down while still handling auth-gated upstreams honestly.
    """
    base_url = (upstream_url or "").rstrip("/")
    if not base_url:
        return {
            "reachable": False,
            "detail": "No upstream URL configured.",
        }

    probes = ("/api/tags", "/v1/models", "/health")
    last_error: Optional[str] = None

    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=True) as client:
            for probe in probes:
                try:
                    resp = client.get(f"{base_url}{probe}")
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    continue

                if resp.status_code < 500:
                    return {
                        "reachable": True,
                        "probe": probe,
                        "status_code": resp.status_code,
                    }
                last_error = f"HTTP {resp.status_code} on {probe}"
    except Exception as exc:
        last_error = f"{type(exc).__name__}: {exc}"

    return {
        "reachable": False,
        "detail": last_error or "No upstream probe succeeded.",
    }


# ── Background tasks ────────────────────────────────────────────────


async def _background_checkpoint(cymatix: CymatixContextManager) -> None:
    """Periodically flush WAL to main database file."""
    # Read the interval from the package __init__ each iteration so
    # monkeypatch in tests can override the value at runtime.
    import cymatix_context.server as _srv
    while True:
        await asyncio.sleep(getattr(_srv, "_CHECKPOINT_INTERVAL", _CHECKPOINT_INTERVAL))
        try:
            # W2.5 (background-loop half): checkpoint() is blocking SQLite
            # (and now waits on the store's _write_lock, which it acquires
            # internally) — run it off the event loop so a busy writer
            # can't stall every request coroutine for the duration.
            await asyncio.to_thread(cymatix.genome.checkpoint, "PASSIVE")
        except Exception:
            log.warning("Background WAL checkpoint failed", exc_info=True)


async def _background_wal_gauge(cymatix: CymatixContextManager) -> None:
    """Emit cymatix_genome_wal_size_bytes every _WAL_GAUGE_INTERVAL seconds.

    Best-effort: failures are ignored so the gauge never affects uptime.
    No-op when OTel is disabled (noop instruments silently drop the call).
    """
    import cymatix_context.server as _srv
    while True:
        await asyncio.sleep(getattr(_srv, "_WAL_GAUGE_INTERVAL", _WAL_GAUGE_INTERVAL))
        try:
            # W2.5 (background-loop half): the gauge body does filesystem
            # stat() calls — blocking I/O off the event loop.
            await asyncio.to_thread(cymatix.genome.emit_wal_health_gauges)
        except Exception:
            pass  # diagnostic path; never block the event loop


# First delta-sync pass waits this long after startup so it does not
# compete with server boot (module attribute so tests can shorten it).
_SYNC_STARTUP_DELAY = 5.0


async def _background_sync(worker) -> None:
    """Run a delta-sync pass every ``[sync] interval_s`` seconds.

    The pass itself is blocking file + SQLite work, so it runs in a thread.
    A failed pass is logged and retried on the next tick; it never stops the
    loop.
    """
    await asyncio.sleep(min(_SYNC_STARTUP_DELAY, worker.config.interval_s))
    while True:
        try:
            await asyncio.to_thread(worker.run_pass)
        except Exception:
            log.warning("delta-sync pass failed; retrying next interval", exc_info=True)
        await asyncio.sleep(worker.config.interval_s)


async def _background_registry_sweep(registry_obj) -> None:
    """Periodically sweep session registry status.

    Updates the persisted ``status`` column on participants based on
    ``last_heartbeat`` age, transitioning active -> idle -> stale -> gone
    on schedule. Hard-deletes participants whose ``gone`` state has aged
    past 7 days, NULLing their gene_attribution.participant_id while
    preserving party_id.

    The sweep is non-destructive for live data -- observers can call
    list_participants() at any time and get correct status regardless
    of when the sweep last ran (live status is recomputed from
    last_heartbeat). The sweep exists so the persisted column stays
    consistent for any code that filters by it directly.
    """
    # Read from the package module so tests can monkeypatch the interval.
    import cymatix_context.server as _srv
    while True:
        await asyncio.sleep(getattr(_srv, "_REGISTRY_SWEEP_INTERVAL", _REGISTRY_SWEEP_INTERVAL))
        try:
            # W2.5 (background-loop half): sweep() is blocking SQLite on the
            # shared writer — run it off the event loop. The write-lock half
            # lives inside Registry.sweep() itself (W2.3 Phase A), which
            # acquires the owning store's _write_lock around its
            # SELECT→UPDATE/DELETE→commit transaction.
            counts = await asyncio.to_thread(registry_obj.sweep)
            # Only log when something interesting happened
            if counts.get("hard_deleted", 0) > 0 or counts.get("gone", 0) > 0:
                log.info("Registry sweep: %s", counts)
        except Exception:
            log.warning("Background registry sweep failed", exc_info=True)


# ── Pydantic models ─────────────────────────────────────────────────


class _TraceBody(BaseModel):
    request_id: str
    trigger_reason: str
    total_latency_ms: int
    health_status: str
    stage_timing_ms: dict
    fingerprint_route: str
    foveated_ranks: str
    final_genes: list


# ── Proxy helpers (used by /v1/chat/completions) ────────────────────


def _munge_messages(
    messages: list[dict],
    expressed_context: str,
    ribosome_prompt: str,
    total_genes: int,
    cold_start_threshold: int,
) -> list[dict]:
    """
    Inject retrieved context into the system message.
    Apply history stripping based on knowledge store maturity (Fix 3).

    Fix 3 (cold-start bootstrap):
        If total_genes < threshold, retain the last 2 conversation turns
        alongside the current turn. Once the knowledge store matures, strip all
        prior turns -- the knowledge store covers them.
    """
    if not messages:
        return messages

    # Find or create system message
    system_msg = None
    other_messages = []
    for msg in messages:
        if msg.get("role") == "system" and system_msg is None:
            system_msg = dict(msg)  # copy
        else:
            other_messages.append(msg)

    if system_msg is None:
        system_msg = {"role": "system", "content": ""}

    # Append context to system message (never overwrite user's custom prompts)
    system_msg["content"] = (
        f"{system_msg['content']}\n\n{ribosome_prompt}\n\n{expressed_context}"
        if system_msg["content"].strip()
        else f"{ribosome_prompt}\n\n{expressed_context}"
    )

    result = [system_msg]

    # Current user message (always keep)
    current_turn = other_messages[-1] if other_messages else None

    if total_genes < cold_start_threshold:
        # Cold start: keep last 2 turns + current for continuity
        history_window = other_messages[-3:-1] if len(other_messages) > 2 else other_messages[:-1]
        result.extend(history_window)
    # else: strip all history -- knowledge store covers it

    if current_turn:
        result.append(current_turn)

    return result


def _emit_genai_proxy_telemetry(
    *,
    body: dict,
    config: CymatixConfig,
    user_query: str,
    usage: Optional[dict],
    response_id: Optional[str] = None,
    response_model: Optional[str] = None,
    finish_reason: Optional[str] = None,
    ttft_s: Optional[float] = None,
    total_s: float = 0.0,
    streamed: bool = False,
    error: Optional[str] = None,
) -> None:
    """Emit OTel GenAI telemetry for one /v1/chat/completions proxy call.

    One GenAI client span (``chat <model>``), the ``cymatix_genai_*``
    metrics (token usage, TTFT, cost, finish reasons), and the
    structured-JSON ``cymatix.proxy`` log line — see
    ``cymatix_context/telemetry/genai_telemetry.py`` (#209).

    Called *after* the upstream exchange completes. On the streaming
    path the response has already been forwarded chunk-by-chunk, so the
    span wraps only this emission (its duration is NOT the upstream
    latency — that lives in ``total_ms`` on the log line and in the
    TTFT histogram); on the non-streaming paths the caller measures
    ``total_s`` around the actual upstream call for the same reason.
    Best-effort: never raises into the proxy path.

    Gated on ``setup_telemetry()`` having initialised the OTel SDK
    ([telemetry] enabled / CYMATIX_OTEL_ENABLED=1): spans and metrics
    would be no-ops anyway, and the structured ``cymatix.proxy`` log
    line must not start appearing on stdout for deployments that never
    opted into telemetry — default behavior stays byte-identical.
    """
    try:
        from ..telemetry import otel as _otel

        if not getattr(_otel, "_initialised", False):
            return

        from ..telemetry.genai_telemetry import (
            emit_proxy_log_line,
            estimate_cost_usd,
            extract_openai_usage,
            infer_provider,
            llm_span,
            prompt_hash,
            record_response,
        )

        model = str(body.get("model") or "unknown")
        provider = infer_provider(config.server.upstream)
        tokens = extract_openai_usage(usage)
        trace_id = None
        with llm_span(
            operation="chat",
            provider=provider,
            model=model,
            request_attributes={
                "temperature": body.get("temperature"),
                "max_tokens": body.get("max_tokens"),
                "stream": streamed,
            },
            cymatix_attributes={"cymatix.pipeline.stage": "proxy"},
        ) as span:
            record_response(
                span,
                response_model=response_model or model,
                response_id=response_id,
                finish_reasons=[finish_reason] if finish_reason else (
                    ["error"] if error else None
                ),
                input_tokens=tokens["input_tokens"],
                output_tokens=tokens["output_tokens"],
                cached_input_tokens=tokens["cached_input_tokens"],
                reasoning_output_tokens=tokens["reasoning_output_tokens"],
                time_to_first_chunk_s=ttft_s,
                provider=provider,
                request_model=model,
                operation="chat",
            )
            ctx = getattr(span, "get_span_context", lambda: None)()
            if ctx is not None and getattr(ctx, "trace_id", 0):
                trace_id = f"{ctx.trace_id:032x}"

        emit_proxy_log_line(
            request_id=str(response_id or ""),
            trace_id=trace_id,
            model=model,
            provider=provider,
            prompt_hash_value=prompt_hash(user_query),
            tokens_in=tokens["input_tokens"],
            tokens_out=tokens["output_tokens"],
            tokens_cached=tokens["cached_input_tokens"],
            tokens_reasoning=tokens["reasoning_output_tokens"],
            ttft_ms=ttft_s * 1000.0 if ttft_s is not None else None,
            total_ms=round(total_s * 1000.0, 3),
            finish_reason=finish_reason,
            cost_usd_estimate=estimate_cost_usd(
                provider=provider,
                model=model,
                input_tokens=tokens["input_tokens"],
                output_tokens=tokens["output_tokens"],
                cached_input_tokens=tokens["cached_input_tokens"],
                reasoning_output_tokens=tokens["reasoning_output_tokens"],
            ),
            error=error,
        )
    except Exception:
        log.debug("GenAI proxy telemetry emission failed", exc_info=True)


def _unreachable(exc: Exception) -> HTTPException:
    """The answer for a model server that is missing, too slow, or hangs up."""
    log.warning("Upstream chat backend failed: %r", exc)
    return HTTPException(
        status_code=502, detail=f"Upstream chat backend unreachable: {exc}")


async def _open_stream(body: dict, config: CymatixConfig):
    """``(client, response)`` once the upstream has agreed to stream.

    Before the reply to our own client begins: after that its status is sent
    and an upstream error could only show as a broken stream.
    """
    client = httpx.AsyncClient(timeout=config.server.upstream_timeout)
    try:
        resp = await client.send(
            client.build_request("POST", f"{config.server.upstream}/v1/chat/completions", json=body),
            stream=True,
        )
        if resp.status_code >= 400:
            detail = (await resp.aread()).decode("utf-8", errors="replace")[:2000]
            raise HTTPException(status_code=resp.status_code, detail=detail)
    except BaseException as exc:
        await client.aclose()
        if isinstance(exc, httpx.TransportError):
            raise _unreachable(exc) from exc
        raise
    return client, resp


_LINE_END = re.compile(r"\r\n|\n|\r(?!\Z)")


async def _sse_lines(resp: httpx.Response):
    """The lines of an event stream, without their ends.

    ``aiter_lines`` also splits at characters like U+2028 and U+0085, which
    may stand inside the JSON of one line.
    """
    rest = ""
    async for text in resp.aiter_text():
        *lines, rest = _LINE_END.split(rest + text)
        for line in lines:
            yield line
    if rest:
        yield rest.rstrip("\r")


async def _stream_and_tee(
    upstream,
    body: dict,
    config: CymatixConfig,
    cymatix: CymatixContextManager,
    user_query: str,
    background_tasks,
    allow_learn: bool = True,
    party_id: Optional[str] = None,
):
    """
    Stream chunks from upstream to client while accumulating the
    full response for background persistence. ``upstream`` is what
    ``_open_stream`` returned; it is closed here.
    """
    client, resp = upstream
    accumulated: list[str] = []
    captured_usage: Optional[dict] = None
    # GenAI telemetry capture (#209) — timing + response identity.
    _t0 = time.monotonic()
    _ttft_s: Optional[float] = None
    _resp_id: Optional[str] = None
    _resp_model: Optional[str] = None
    _finish_reason: Optional[str] = None

    async with contextlib.aclosing(client):
        async with contextlib.aclosing(resp):
            async for line in _sse_lines(resp):
                if not line:
                    yield "\n"
                    continue

                # Forward to client immediately
                yield f"{line}\n"

                # Parse SSE data for accumulation (orjson when available)
                if line.startswith("data: "):
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        continue
                    try:
                        chunk = json_loads(data_str)
                        choices = chunk.get("choices", [])
                        if choices:
                            delta = choices[0].get("delta", {})
                            content = delta.get("content", "")
                            if content:
                                accumulated.append(content)
                                if _ttft_s is None:
                                    _ttft_s = time.monotonic() - _t0
                            fr = choices[0].get("finish_reason")
                            if fr:
                                _finish_reason = str(fr)
                        if _resp_id is None and chunk.get("id"):
                            _resp_id = str(chunk["id"])
                        if _resp_model is None and chunk.get("model"):
                            _resp_model = str(chunk["model"])
                        # Capture usage from any chunk that includes it
                        # (modern Ollama / OpenAI with stream_options.include_usage=true).
                        chunk_usage = chunk.get("usage")
                        if isinstance(chunk_usage, dict):
                            captured_usage = chunk_usage
                    except (ValueError, TypeError):
                        pass

    # Stream is complete -- fire background persistence
    full_response = "".join(accumulated)
    if full_response and allow_learn and not _learn_disabled():
        background_tasks.add_task(cymatix.learn, user_query, full_response, party_id=party_id)

    # Token accounting -- prefer authoritative usage if upstream provided it,
    # else estimate from the user query + accumulated response.
    try:
        if not cymatix.token_counter.add_from_usage(captured_usage):
            from ..telemetry.metrics import estimate_tokens
            cymatix.token_counter.add(
                prompt_tokens=estimate_tokens(user_query),
                completion_tokens=estimate_tokens(full_response),
                estimated=True,
            )
    except Exception:
        log.debug("Token counter update failed (stream)", exc_info=True)

    _emit_genai_proxy_telemetry(
        body=body,
        config=config,
        user_query=user_query,
        usage=captured_usage,
        response_id=_resp_id,
        response_model=_resp_model,
        finish_reason=_finish_reason,
        ttft_s=_ttft_s,
        total_s=time.monotonic() - _t0,
        streamed=True,
    )


async def _forward_and_replicate(
    body: dict,
    config: CymatixConfig,
    cymatix: CymatixContextManager,
    user_query: str,
    background_tasks,
    allow_learn: bool = True,
    party_id: Optional[str] = None,
):
    """Forward non-streaming request, then persist."""
    _t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=config.server.upstream_timeout) as client:
        try:
            resp = await client.post(
                f"{config.server.upstream}/v1/chat/completions",
                json=body,
            )
        except httpx.TransportError as exc:
            raise _unreachable(exc) from exc
        if resp.status_code >= 400:
            # Propagate upstream status + body instead of forwarding
            # the error payload as HTTP 200 to the caller.
            try:
                err_detail = resp.text[:2000]
            except Exception:
                log.warning(
                    "Upstream error body decode failed",
                    exc_info=True,
                )
                err_detail = f"Upstream returned HTTP {resp.status_code}"
            raise HTTPException(
                status_code=resp.status_code,
                detail=err_detail,
            )
        data = resp.json()

    choices = data.get("choices", [])
    content = ""
    if choices:
        content = choices[0].get("message", {}).get("content", "")
        if content and allow_learn and not _learn_disabled():
            background_tasks.add_task(cymatix.learn, user_query, content, party_id=party_id)

    # Token accounting -- exact if usage was provided, else estimated.
    try:
        if not cymatix.token_counter.add_from_usage(data.get("usage")):
            from ..telemetry.metrics import estimate_tokens
            cymatix.token_counter.add(
                prompt_tokens=estimate_tokens(user_query),
                completion_tokens=estimate_tokens(content),
                estimated=True,
            )
    except Exception:
        log.debug("Token counter update failed (non-stream)", exc_info=True)

    _emit_genai_proxy_telemetry(
        body=body,
        config=config,
        user_query=user_query,
        usage=data.get("usage"),
        response_id=data.get("id"),
        response_model=data.get("model"),
        finish_reason=(choices[0].get("finish_reason") if choices else None),
        total_s=time.monotonic() - _t0,
    )

    return JSONResponse(data)


async def _forward_raw(body: dict, config: CymatixConfig, cymatix: Optional[CymatixContextManager] = None):
    """Pass request through to upstream without context injection."""
    _t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=config.server.upstream_timeout) as client:
            resp = await client.post(
                f"{config.server.upstream}/v1/chat/completions",
                json=body,
            )
    except httpx.TransportError as exc:
        raise _unreachable(exc) from exc

    try:
        if resp.status_code >= 400:
            # Mirror the guard in _forward_and_replicate: surface upstream
            # error status/body instead of forwarding an error JSON as HTTP
            # 200, and avoid raising on .json() when the body is non-JSON.
            try:
                err_detail = resp.text[:2000]
            except Exception:
                log.warning(
                    "Upstream error body decode failed (raw)",
                    exc_info=True,
                )
                err_detail = f"Upstream returned HTTP {resp.status_code}"
            log.warning(
                "Upstream /v1/chat/completions returned %d: %s",
                resp.status_code,
                err_detail,
            )
            raise HTTPException(
                status_code=resp.status_code,
                detail=err_detail,
            )
        data = resp.json()
    except ValueError as exc:
        log.warning("Upstream raw passthrough returned non-JSON", exc_info=True)
        raise HTTPException(
            status_code=502,
            detail="Upstream chat backend returned a non-JSON response.",
        ) from exc

    # Token accounting if cymatix is wired in.
    if cymatix is not None:
        try:
            cymatix.token_counter.add_from_usage(data.get("usage"))
        except Exception:
            log.debug("Token counter update failed (raw)", exc_info=True)

    _raw_query = ""
    for _msg in reversed(body.get("messages", []) or []):
        if isinstance(_msg, dict) and _msg.get("role") == "user":
            _raw_query = str(_msg.get("content", "") or "")
            break
    _choices = data.get("choices", [])
    _emit_genai_proxy_telemetry(
        body=body,
        config=config,
        user_query=_raw_query,
        usage=data.get("usage"),
        response_id=data.get("id"),
        response_model=data.get("model"),
        finish_reason=(_choices[0].get("finish_reason") if _choices else None),
        total_s=time.monotonic() - _t0,
    )

    return JSONResponse(data)


# ── Vault route registration ────────────────────────────────────────


def _register_vault_routes(app: "FastAPI") -> None:
    """Register vault endpoints on the given FastAPI app instance."""
    import re
    import time as _time

    @app.post("/export/obsidian")
    async def post_export_obsidian(request: Request):
        body = await request.json()
        full = bool(body.get("full", False))
        vault = request.app.state.vault
        # Exports walk the whole genome and write files synchronously —
        # run them in a worker thread so the event loop (health checks,
        # shutdown) stays responsive on large corpora. Safe to thread:
        # the writers serialize on VaultLock and the vault pruner thread
        # already calls the same writer module off-loop.
        if full:
            return await asyncio.to_thread(vault.full_export)
        return await asyncio.to_thread(vault.incremental_export)

    @app.get("/vault/status")
    async def get_vault_status(request: Request):
        return request.app.state.vault.status()

    @app.post("/vault/trace")
    async def post_vault_trace(body: _TraceBody, request: Request):
        vault = request.app.state.vault
        if not vault._started:
            return {"ok": False, "error": "vault disabled"}
        path = vault.trace_export(**body.model_dump())
        return {"path": str(path), "request_id": body.request_id}

    @app.post("/vault/traces/{request_id}/pin")
    async def post_pin_trace(request_id: str, request: Request):
        vault = request.app.state.vault
        if not vault._started:
            return {"ok": False, "error": "vault disabled"}
        traces_dir = vault.vault_root / "_traces"
        pinned_dir = vault.vault_root / "_traces-pinned"
        pinned_dir.mkdir(exist_ok=True, mode=0o700)
        matches = list(traces_dir.glob(f"*_{request_id}_exp*.md"))
        if not matches:
            return {"ok": False, "error": f"trace {request_id} not found in _traces/"}
        src = matches[0]
        new_name = re.sub(r"_exp\d+\.md$", ".md", src.name)
        dst = pinned_dir / new_name
        src.replace(dst)
        return {"ok": True, "pinned_path": str(dst)}

    @app.post("/vault/traces/{request_id}/unpin")
    async def post_unpin_trace(request_id: str, request: Request):
        vault = request.app.state.vault
        if not vault._started:
            return {"ok": False, "error": "vault disabled"}
        pinned_dir = vault.vault_root / "_traces-pinned"
        traces_dir = vault.vault_root / "_traces"
        matches = list(pinned_dir.glob(f"*_{request_id}.md"))
        if not matches:
            return {"ok": False, "error": f"trace {request_id} not found in _traces-pinned/"}
        src = matches[0]
        retention_hours = vault.config.vault.traces.retention_hours
        expires_unix = int(_time.time() + retention_hours * 3600)
        new_name = src.stem + f"_exp{expires_unix}.md"
        dst = traces_dir / new_name
        src.replace(dst)
        return {"ok": True, "unpinned_path": str(dst)}
