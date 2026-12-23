"""Context retrieval routes: /context, /context/packet, /context/refresh-plan,
/v1/chat/completions, /fingerprint.

Extracted from the monolithic server.py -- NO logic changes.
"""

from __future__ import annotations

import contextlib
import logging
import os
import types
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .security import NO_ORG_SENTINEL, caller_org_constraint
from .helpers import (
    _anonymous_party_id,
    _compute_know_or_miss_block,
    _compute_plr_confidence,
    _forward_raw,
    _merge_tier_contributions,
    _munge_messages,
    _normalize_identity_token,
    _resolve_caller_agent,
    _stream_and_tee,
    _forward_and_replicate,
    run_store_call,
)
from .. import clock
from ..request_scoped import own_last
from ..retrieval.stage_dump import current_dump, dump_stages
from ..schemas import KnowBlock, MissBlock
from ..telemetry import trace_chunks as _trace_chunks

log = logging.getLogger("cymatix.server")


def setup_context_routes(app: FastAPI, cymatix, config, registry, **_kw) -> None:
    """Register context retrieval routes on *app*.

    Routes are defined as closures so they capture *cymatix*, *config*, and
    *registry* without requiring global state.
    """
    from ..context_packet import build_context_packet, get_refresh_targets
    from ..scoring.know_calibration import load_calibration_from_toml

    # -- Proxy endpoint (primary integration) --------------------------

    @app.post("/v1/chat/completions")
    async def chat_proxy(request: Request, background_tasks: BackgroundTasks):
        body = await request.json()
        messages = body.get("messages", [])

        if not messages:
            return JSONResponse({"error": "No messages provided"}, status_code=400)

        user_query = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                user_query = msg.get("content", "")
                break

        if not user_query:
            # No user message -- pass through unmodified
            return await _forward_raw(body, config, cymatix)

        # Step 1-5: Retrieval pipeline
        downstream_model = body.get("model")
        # Budget-zone signal: sum all message content tokens so the
        # pipeline can see how full the caller's window already is.
        # Computed here (not in context_manager) because messages[] is
        # a proxy-layer concept. No-op unless CYMATIX_BUDGET_ZONE=1.
        try:
            from ..telemetry.metrics import estimate_tokens as _est_tokens
            _prompt_tokens = sum(
                _est_tokens(m.get("content", "") or "") for m in messages
            )
        except Exception:
            _prompt_tokens = None
        # Stage 5 (2026-05-08): /v1/chat/completions proxies whatever
        # caller_model_class the body specifies, defaulting to "generic"
        # which preserves today's behavior for Continue and other Continue-
        # compatible callers. Spec section 3.
        from ..schemas import CallerModelClass, CALLER_MODEL_CLASS_DEFAULT
        _proxy_cmc_raw = body.get("caller_model_class")
        if _proxy_cmc_raw is None:
            _proxy_caller_model_class = CALLER_MODEL_CLASS_DEFAULT
        else:
            try:
                _proxy_caller_model_class = CallerModelClass(str(_proxy_cmc_raw)).value
            except ValueError:
                _proxy_caller_model_class = CALLER_MODEL_CLASS_DEFAULT
        _proxy_principal = getattr(request.state, "principal", None)
        _proxy_scope = getattr(request.state, "query_scope", None)
        _proxy_party = (
            _normalize_identity_token(getattr(_proxy_principal, "party_id", None))
            if _proxy_principal is not None and getattr(_proxy_principal, "auth_method", "anonymous") != "anonymous"
            else None
        )
        context_window = await cymatix.build_context_async(
            user_query,
            downstream_model=downstream_model,
            party_id=_proxy_party,
            prompt_tokens_hint=_prompt_tokens,
            caller_model_class=_proxy_caller_model_class,
            query_scope=_proxy_scope,
        )
        request.state.audit_resource_ids = tuple(context_window.expressed_gene_ids or ())

        # Delta-epsilon health signal
        health = context_window.context_health
        log.info(
            "Context health: status=%s ellipticity=%.3f coverage=%.2f "
            "density=%.2f freshness=%.2f genes=%d/%d",
            health.status, health.ellipticity, health.coverage,
            health.density, health.freshness,
            health.genes_expressed, health.genes_available,
        )

        # Munge messages: inject context, apply history stripping
        body["messages"] = _munge_messages(
            messages=messages,
            expressed_context=context_window.expressed_context,
            ribosome_prompt=context_window.ribosome_prompt,
            total_genes=cymatix.genome.total_genes(),
            cold_start_threshold=config.genome.cold_start_threshold,
        )

        # Suppress think mode for small models -- their reasoning loops
        # consume the entire output budget without producing answers.
        # Extends to qwen3:4b for extraction-heavy workloads (benchmarks,
        # agent tool-calls) where think tokens add cost without accuracy.
        downstream_model_name = body.get("model", "").lower()
        suppress_think = (
            context_window.metadata.get("moe_mode")
            or downstream_model_name.startswith("qwen3:4b")
            or downstream_model_name.startswith("qwen3:1.7b")
            or downstream_model_name.startswith("qwen3:0.6b")
        )
        if suppress_think:
            body["temperature"] = 0
            # Inject /no_think into user message for Qwen3 think suppression
            for msg in reversed(body["messages"]):
                if msg.get("role") == "user":
                    if not msg["content"].startswith("/no_think"):
                        msg["content"] = "/no_think " + msg["content"]
                    break

        _proxy_sec = getattr(getattr(request.app, "state", None), "security", None)
        _proxy_sec_active = bool(
            _proxy_sec is not None
            and (getattr(config.server, "require_auth", False) or getattr(_proxy_sec, "scope_plugins", None))
        )
        _allow_learn = not _proxy_sec_active

        if body.get("stream", False):
            return StreamingResponse(
                _stream_and_tee(
                    body, config, cymatix, user_query, background_tasks,
                    allow_learn=_allow_learn,
                ),
                media_type="text/event-stream",
            )
        else:
            return await _forward_and_replicate(
                body, config, cymatix, user_query, background_tasks,
                allow_learn=_allow_learn,
            )

    # -- Context endpoint (Continue HTTP context provider format) -------

    def _request_read_only(data: dict) -> bool:
        explicit = data.get("read_only")
        if explicit is not None:
            return bool(explicit)
        # Synthetic benches already use clean=true to mean "isolate this
        # query from prior benchmark state". Treating that as read-only by
        # default also prevents query-time graph writeback from polluting
        # later rows in the same run.
        return bool(data.get("clean", False))

    # -- Per-request retrieval profile -----------------------------------

    def _profile_base_config():
        """The manager's configured (un-overlaid) config, else the app's."""
        return getattr(cymatix, "_base_config", None) or getattr(cymatix, "config", config)

    def _request_profile(data: dict):
        """``(override_or_None, error_response_or_None)`` for ``retrieval_profile``."""
        from ..retrieval.profiles import ProfileError, resolve_profile
        try:
            return resolve_profile(_profile_base_config(), data.get("retrieval_profile")), None
        except ProfileError as exc:
            return None, JSONResponse(
                {"error": str(exc), "allowed": list(exc.allowed or ())},
                status_code=400,
            )

    # -- Packet trace (opt-in, issue #493) -------------------------------

    def _begin_packet(request: Request, fastapi_response: Response):
        """Mint the packet_id (always, traced or not), expose it as a header
        and on the active OTel span, and parse an inbound traceparent."""
        from ..telemetry import trace as _trace
        packet_id = _trace.new_packet_id()
        fastapi_response.headers["X-Cymatix-Packet-Id"] = packet_id
        _trace.stamp_span(packet_id)
        return packet_id, _trace.parse_traceparent(request.headers.get("traceparent"))

    def _verdict_of(kmblock) -> dict:
        return _trace_chunks.verdict_of(kmblock)

    def _window_chunks(window) -> list:
        return _trace_chunks.window_chunks(window, cymatix.genome)

    def _packet_chunks(packet) -> list:
        items = [*packet.verified, *packet.stale_risk]
        return [
            {"gene_id": it.gene_id, "text": it.content, "rank": n,
             "score": it.relevance_score, "source_kind": it.source_kind}
            for n, it in enumerate(items, 1) if it.gene_id
        ]

    def _emit_trace(request: Request, *, packet_id, traceparent, query, session_id,
                    chunks_fn, kmblock, t0, t_wall, pipeline_request_id=None,
                    window=None) -> None:
        """Record the packet event; never raises into the request."""
        import time as _time
        try:
            tracer = request.app.state.packet_tracer
            if not tracer.sampled():
                return
            timing_kw = (
                _trace_chunks.window_timing(window) if window is not None else {}
            )
            # Stamp the org of an org-bounded caller; trace reads match it
            # exactly rather than trusting the session_id string.
            org = caller_org_constraint(getattr(request.state, "principal", None))
            if org is not None and org != NO_ORG_SENTINEL:
                timing_kw["org_id"] = org
            tracer.emit(
                **timing_kw,
                genome=cymatix.genome, config=config,
                packet_id=packet_id, pipeline_request_id=pipeline_request_id,
                session_id=session_id, query=str(query), chunks=chunks_fn(),
                verdict=_verdict_of(kmblock),
                timing_ms={"total": round((_time.time() - t_wall) * 1000, 1)},
                traceparent=traceparent, ts=t0,
            )
        except Exception:
            log.warning("packet trace emit failed", exc_info=True)

    # -- Stage dump (engine comparison only) ------------------------------

    async def _with_stage_dump(request: Request, answer):
        """Run ``answer()``, adding ``stage_dump`` when this request may have one.

        A dump holds document ids, scores and text hashes for the whole
        candidate pool, so it takes both ``CYMATIX_STAGE_DUMP=1`` and a
        ``stage_dump`` field (``true`` or a list of stage names), and a server
        that controls access in any way never returns one.
        """
        if (
            os.environ.get("CYMATIX_STAGE_DUMP", "").strip() != "1"
            or app.state.security.controls_access
            or getattr(request.state, "principal", None) is not None
            or getattr(request.state, "query_scope", None) is not None
        ):
            return await answer()  # before the body is read: the normal path is untouched
        data = await request.json()
        asked = data.get("stage_dump") if isinstance(data, dict) else None
        if asked is not True and not (isinstance(asked, list) and asked):
            return await answer()
        only = [str(s) for s in asked] if isinstance(asked, list) else None
        with dump_stages(only) as dump:
            result = await answer()
        target = result[0] if isinstance(result, list) and result else result
        if isinstance(target, dict):
            target["stage_dump"] = dump.as_dict()
        return result

    @app.post("/context")
    async def context_endpoint(request: Request, fastapi_response: Response):
        return await _with_stage_dump(request, lambda: _context_answer(request, fastapi_response))

    async def _context_answer(request: Request, fastapi_response: Response):
        import time as _time
        t_wall = _time.time()
        t0 = clock.now()
        cymatix._last_activity_ts = t_wall
        packet_id, traceparent = _begin_packet(request, fastapi_response)

        data = await request.json()
        downstream_model = (
            data.get("model")
            if "model" in data
            else data.get("downstream_model")
        )
        query = data.get("query", "")
        response_mode = str(
            data.get("response_mode", data.get("format", "continue"))
        ).strip().lower()
        decoder_override = data.get("decoder_mode")
        verbose = data.get("verbose", False)  # Agent-mode: include document citations
        # include_cold is still accepted in the body and ignored: the cold
        # tier was removed with SEMA (#593).

        # session_context: optional dict carrying the caller's working
        # context (active_project, active_files). Its path tokens join the
        # query's entity list, so the lexical tiers can match the project
        # even when the user's natural query doesn't restate its name.
        session_context = data.get("session_context")
        if session_context is not None and not isinstance(session_context, dict):
            session_context = None  # ignore malformed input

        # Explicit caller session_id isolates delivery elision and TCM per
        # agent/subagent. Synthetic IP-bucketed session_ids are used ONLY for
        # CWoLa query-log bucketing, never for delivery elision or TCM drift —
        # otherwise concurrent agents on 127.0.0.1 without explicit session_ids
        # would elide each other's documents and share TCM state.
        principal = getattr(request.state, "principal", None)
        query_scope = getattr(request.state, "query_scope", None)
        is_authed = principal is not None and getattr(principal, "auth_method", "anonymous") != "anonymous"

        explicit_session_id = data.get("session_id")
        if isinstance(explicit_session_id, str):
            explicit_session_id = explicit_session_id.strip() or None
        else:
            explicit_session_id = None
        if explicit_session_id is not None and is_authed:
            explicit_session_id = f"{principal.org_id or 'default'}:{principal.subject}:{explicit_session_id}"
        cwola_session_id = explicit_session_id
        # Normalised (trimmed, lowercased) as /ingest normalises it, so a
        # party_id finds the documents filed under it whatever its case.
        if is_authed and getattr(principal, "party_id", None):
            cwola_party_id = _normalize_identity_token(principal.party_id)
        else:
            cwola_party_id = _normalize_identity_token(data.get("party_id"))
        if cwola_session_id is None and config.session.synthetic_session_enabled:
            import hashlib as _hashlib
            client_ip = request.client.host if request.client else "unknown"
            window_s = max(1, config.session.synthetic_session_window_s)
            bucket_ts = int(t0 // window_s) * window_s
            cwola_session_id = "syn_" + _hashlib.sha1(
                f"{client_ip}:{bucket_ts}".encode("utf-8")
            ).hexdigest()[:12]
        if cwola_party_id is None:
            # Anonymous: the party /ingest attributes an anonymous document to.
            cwola_party_id = (
                None if is_authed else _anonymous_party_id(config)
            ) or config.session.default_party_id

        # clean=true: scope reset to caller's session_id when provided so one
        # agent never wipes another concurrent agent's TCM state. When
        # authenticated without an explicit session_id, never wipe global state.
        if data.get("clean", False):
            try:
                if explicit_session_id is not None:
                    try:
                        cymatix.reset_session_state(session_id=explicit_session_id)
                    except TypeError:
                        if not is_authed:
                            cymatix.reset_session_state()
                elif not is_authed:
                    cymatix.reset_session_state()
            except Exception:
                log.debug("reset_session_state failed", exc_info=True)
        read_only = _request_read_only(data)

        if not query:
            return JSONResponse({"error": "No query provided"}, status_code=400)
        if response_mode not in {"continue", "packet"}:
            return JSONResponse(
                {"error": "Invalid response_mode", "allowed": ["continue", "packet"]},
                status_code=400,
            )
        profile, profile_error = _request_profile(data)
        if profile_error is not None:
            return profile_error

        if response_mode == "packet":
            from ..retrieval.profiles import use_retrieval_profile
            _budget = profile.overlay(config).budget if profile is not None else config.budget
            try:
                max_genes = int(data.get("max_genes", _budget.max_genes_per_turn))
            except (TypeError, ValueError):
                max_genes = _budget.max_genes_per_turn
            max_genes = max(1, min(max_genes, 32))
            with use_retrieval_profile(profile):
                packet = build_context_packet(
                    str(query),
                    task_type=str(data.get("task_type", "explain") or "explain"),
                    genome=cymatix.genome,
                    max_genes=max_genes,
                    now_ts=t0,
                    read_only=read_only,
                    budget_config=_budget,
                    freshness_basis=config.context.freshness_basis,
                    query_scope=query_scope,
                )
            request.state.audit_resource_ids = tuple(
                item.gene_id
                for item in (*packet.verified, *packet.stale_risk, *packet.companions)
                if getattr(item, "gene_id", None)
            )
            payload = packet.model_dump()
            payload["response_mode"] = "packet"
            payload["packet_id"] = packet_id
            if profile is not None:
                payload["retrieval_profile"] = profile.name
            _emit_trace(
                request, packet_id=packet_id, traceparent=traceparent,
                query=query, session_id=cwola_session_id,
                chunks_fn=lambda: _packet_chunks(packet),
                kmblock=packet.know or packet.miss, t0=t0, t_wall=t_wall,
            )
            return payload

        # Per-request decoder mode override
        _decoder_override = (
            decoder_override
            if decoder_override in ("full", "condensed", "minimal", "none")
            else None
        )

        # Stage 5 (2026-05-08): caller_model_class opt-in render branch.
        from ..schemas import CallerModelClass, CALLER_MODEL_CLASS_DEFAULT
        _caller_model_class_raw = data.get("caller_model_class")
        if _caller_model_class_raw is None:
            caller_model_class = CALLER_MODEL_CLASS_DEFAULT
        else:
            try:
                caller_model_class = CallerModelClass(str(_caller_model_class_raw)).value
            except ValueError:
                return JSONResponse(
                    {
                        "error": "Invalid caller_model_class",
                        "allowed": [c.value for c in CallerModelClass],
                    },
                    status_code=400,
                )

        # Budget-zone signal
        _prompt_tokens_hint = data.get("prompt_tokens")
        if _prompt_tokens_hint is not None:
            try:
                _prompt_tokens_hint = int(_prompt_tokens_hint)
            except (TypeError, ValueError):
                _prompt_tokens_hint = None

        # Sprint 2 session working-set
        _ignore_delivered = bool(data.get("ignore_delivered", False))

        # Semantic-wiring arm (PRD 2026-06-02): optional per-call query_type,
        # mirroring the /fingerprint thread. The bench injects the needle's
        # ground-truth type so the fixed pipeline can be A/B'd on /context
        # (delivery), not just /fingerprint (recall). Production callers omit
        # it; only "semantic" + CYMATIX_SEMANTIC_ARM=1 changes retrieval — any
        # other value (or arm off) is inert / byte-identical.
        query_type = (str(data.get("query_type", "")).strip().lower() or None)

        window = await cymatix.build_context_async(
            query,
            downstream_model=downstream_model,
            session_context=session_context,
            party_id=cwola_party_id,
            prompt_tokens_hint=_prompt_tokens_hint,
            session_id=explicit_session_id,
            ignore_delivered=_ignore_delivered,
            read_only=read_only,
            decoder_override=_decoder_override,
            caller_model_class=caller_model_class,
            query_type=query_type,
            query_scope=query_scope,
            # Only when named: test doubles and older managers keep working.
            **({"retrieval_profile": profile} if profile is not None else {}),
        )
        request.state.audit_resource_ids = tuple(window.expressed_gene_ids or ())

        # Stage 5 section 3: echo caller_model_class on response.metadata
        if window.metadata is not None:
            window.metadata["caller_model_class"] = caller_model_class
            if profile is not None:
                window.metadata["retrieval_profile"] = profile.name

        health = window.context_health
        latency_ms = round((_time.time() - t_wall) * 1000, 1)

        # Stage 6: machine-tagged know/miss block
        try:
            kmblock = await run_store_call(
                _compute_know_or_miss_block,
                cymatix=cymatix,
                window=window,
                query=str(query),
                query_scope=query_scope,
            )
        except Exception:
            log.warning("Stage-6 know/miss decision failed", exc_info=True)
            kmblock = None

        _dump = current_dump()
        if _dump is not None:
            _dump.put("know", None if kmblock is None else kmblock.model_dump())

        # Build base response (Continue-compatible).
        response = {}
        if isinstance(kmblock, KnowBlock):
            response["know"] = kmblock.model_dump()
        elif isinstance(kmblock, MissBlock):
            response["miss"] = kmblock.model_dump()

        response.update({
            "packet_id": packet_id,
            "name": "Cymatix Genome Context",
            "description": (
                f"{health.genes_expressed} genes expressed, "
                f"{window.compression_ratio:.1f}x compression, "
                f"health={health.status} (Δε={health.ellipticity:.2f})"
            ),
            "content": window.expressed_context,
            "context_health": health.model_dump(),
        })

        # Phase 0.1/0.5 (2026-08-12 refinement campaign): serve the
        # pipeline's delivery-visibility block — delivered ids in final
        # order + which constraint (assembly cap vs token budget)
        # truncated delivery. Additive key; absent on paths that never
        # reach assembly (e.g. abstain windows).
        _delivery_meta = (window.metadata or {}).get("delivery")
        if _delivery_meta is not None:
            response["delivery"] = _delivery_meta

        # Agent-mode fields: structured metadata for programmatic use
        try:
            # Issue #350 (W1.6b): prefer the request-scoped snapshot the
            # pipeline attached to the window — the genome-global map may
            # already hold a concurrent request's publication. Locked
            # genome-global read stays as the legacy fallback.
            if getattr(window, "retrieval_scores", None) is not None:
                scores = dict(window.retrieval_scores)
            else:
                _lock = getattr(cymatix.genome, "_last_query_scores_lock", None)
                if _lock is not None:
                    with _lock:
                        scores = dict(cymatix.genome.last_query_scores or {})
                else:
                    scores = dict(cymatix.genome.last_query_scores or {})
            # Fetch source_id for retrieved documents for citation
            gene_ids = window.expressed_gene_ids or []
            citations = []
            if gene_ids:
                # Polymorphic citation lookup so blob and sharded backends
                # both work. Sharded mode resolves source_id + tags from
                # main.db's fingerprint_index (the genes table on main.db is
                # empty under CYMATIX_USE_SHARDS=1, so the prior direct SQL
                # silently returned zero rows — see issue #104).
                try:
                    row_map = await run_store_call(
                        cymatix.genome.get_citation_rows, gene_ids, query_scope=query_scope)
                except TypeError:
                    if query_scope is not None and not getattr(query_scope, "is_unrestricted", True):
                        raise
                    row_map = await run_store_call(cymatix.genome.get_citation_rows, gene_ids)

                # Session registry citation enrichment
                attribution_map: dict = {}
                try:
                    attribution_map = await run_store_call(
                        registry.get_attributions_for_genes, gene_ids)
                except Exception:
                    log.debug("Citation attribution lookup failed", exc_info=True)

                for gid in gene_ids:
                    r = row_map.get(gid)
                    if r is None:
                        continue
                    citation = {
                        "gene_id": gid,
                        "source": r["source_id"],
                        "score": round(scores.get(gid, 0.0), 3),
                    }
                    attribution = attribution_map.get(gid)
                    if attribution:
                        citation["authored_by_party"] = attribution.get("party_id")
                        if attribution.get("handle"):
                            citation["authored_by_handle"] = attribution["handle"]
                    if verbose:
                        if r["domains"]:
                            citation["domains"] = r["domains"][:5]
                        if r["entities"]:
                            citation["entities"] = r["entities"][:5]
                    citations.append(citation)

            # Actionable recommendation for the agent.
            if isinstance(kmblock, MissBlock):
                if kmblock.reason in ("stale", "cold", "superseded"):
                    recommendation = "refresh"
                    targets_preview = ", ".join(
                        kmblock.refresh_targets[:3]
                    ) or "(none)"
                    hint = (
                        f"Genome has a {kmblock.reason} candidate. Do "
                        f"not answer from genome. Re-read "
                        f"refresh_targets and re-call /context: "
                        f"{targets_preview}"
                    )
                else:
                    recommendation = "escalate"
                    hint = (
                        "Genome has no usable signal for query. Do not "
                        "answer from genome. Use a tool from "
                        f"escalate_to: {kmblock.escalate_to}"
                    )
            elif isinstance(kmblock, KnowBlock) and getattr(kmblock, "soft_stale", False):
                recommendation = "refresh"
                hint = (
                    "Top-1 is fresh; supporting context is stale. "
                    "Answer is safe to use, plan a refresh of "
                    "lower-ranked supporting genes."
                )
            elif health.status == "aligned":
                recommendation = "trust"
                hint = "Context is well-grounded. Use directly."
            elif health.status == "sparse":
                recommendation = "verify"
                hint = "Context has gaps. Verify specific values before acting on them."
            elif health.status == "stale":
                recommendation = "refresh"
                hint = "Expressed genes are outdated. Re-ingest source files or verify from disk."
            else:  # denatured
                recommendation = "reread_raw"
                hint = "Context is unreliable. Read raw files instead of trusting the genome."

            # Stage 4 (spec section 9, issue #63) -- calibration staleness surface.
            try:
                from ..scoring.know_calibration import (
                    calibration_age_days as _cal_age_days,
                    is_calibration_stale as _is_cal_stale,
                )
                _cal_for_warn = load_calibration_from_toml()
                _cal_age = _cal_age_days(_cal_for_warn.calibrated_at)
                _cal_stale = _is_cal_stale(
                    _cal_age, _cal_for_warn.stale_after_days,
                )
            except Exception:
                log.debug(
                    "Stage 4 section 9 calibration staleness compute failed",
                    exc_info=True,
                )
                _cal_age = None
                _cal_stale = False

            _warnings: list[str] = []
            if _cal_stale:
                _warnings.append("calibration_stale")
            # #482: the calibration's fit profile vs the inputs the enabled
            # lanes can produce (e.g. fit with dense on, served with it off).
            try:
                from ..scoring.know_calibration import (
                    know_profile_warnings as _know_profile_warnings,
                    producible_inputs as _producible_inputs,
                )
                _warnings += _know_profile_warnings(_cal_for_warn, _producible_inputs(config))
            except Exception:
                log.debug("know input-profile warning compute failed", exc_info=True)

            response["agent"] = {
                "caller_model_class": caller_model_class,
                "recommendation": recommendation,
                "hint": hint,
                "citations": citations,
                "latency_ms": latency_ms,
                "total_tokens_est": window.total_estimated_tokens,
                "compression_ratio": round(window.compression_ratio, 2),
                "moe_mode": window.metadata.get("moe_mode", False),
                "budget_tier": window.metadata.get("budget_tier", "broad"),
                "budget_tokens_est": window.metadata.get("budget_tokens_est", 15000),
                # Deprecated fields, frozen: the cold tier was removed with
                # SEMA (#593). Kept so the agent block keeps its shape.
                "cold_tier_used": False,
                "cold_tier_count": 0,
                # Stage 4 (2026-05-08): calibration provenance. Deprecated
                # field, frozen at its last default — the ANN threshold was
                # removed with BGE-M3 dense retrieval (#593).
                "ann_threshold_mode": "absolute",
                "abstain_mode": config.abstain.mode,
                # Stage 4 section 9 (issue #63) -- calibration staleness fields.
                "calibration_age_days": _cal_age,
                "calibration_stale": _cal_stale,
                "warnings": _warnings,
            }

            # Activation profile: per-tier score breakdown
            if verbose:
                try:
                    # #350: window-first read (see the scores snapshot above).
                    tier_contrib = (
                        window.tier_contributions
                        if getattr(window, "tier_contributions", None) is not None
                        else (getattr(cymatix.genome, "last_tier_contributions", {}) or {})
                    )
                    expressed_ids = set(window.expressed_gene_ids or [])
                    activation = {
                        gid: contribs
                        for gid, contribs in tier_contrib.items()
                        if gid in expressed_ids
                    }
                    tier_totals: dict = {}
                    for contribs in activation.values():
                        for tier, score in contribs.items():
                            tier_totals[tier] = tier_totals.get(tier, 0.0) + score
                    response["agent"]["tier_contributions"] = activation
                    response["agent"]["tier_totals"] = {
                        k: round(v, 3) for k, v in tier_totals.items()
                    }
                except Exception:
                    log.debug("Tier contribution surfacing failed", exc_info=True)
        except Exception:
            log.debug("Agent metadata enrichment failed", exc_info=True)

        # CWoLa label logger (STATISTICAL_FUSION sect C2)
        # Perf slice 1 (W0.2): this block runs SQLite writes synchronously
        # on the /context hot path (campaign
        # serialization point; W2.4 moves the sweep off-path). Ring it as
        # its own stage, correlated to the pipeline's request id —
        # build_context ran on an executor thread, so the id must be
        # re-imported into this coroutine's context from window.metadata.
        from ..context_manager import _pipeline_request_id, _stage_timer
        _rid_token = None
        try:
            _rid = (window.metadata or {}).get("pipeline_request_id", "")
            if _rid:
                _rid_token = _pipeline_request_id.set(_rid)
        except Exception:
            _rid_token = None
        try:
            with _stage_timer("cwola"):
                from ..identity import cwola
                # Perf slice 2 interim: cwola writes on the shared writer
                # connection with no lock — under concurrent requests it
                # races log_health for the implicit transaction (same
                # unlocked-committer class). Serialize via the store's
                # write lock until W2.3-A / W2.4 move it properly.
                _wl = getattr(cymatix.genome, "_write_lock", None)
                # #350: window-first read (see the scores snapshot above).
                tier_contrib_all = (
                    window.tier_contributions
                    if getattr(window, "tier_contributions", None) is not None
                    else (getattr(cymatix.genome, "last_tier_contributions", {}) or {})
                )
                cwola_tier_totals: dict = {}
                for contribs in tier_contrib_all.values():
                    for tier, score in contribs.items():
                        cwola_tier_totals[tier] = cwola_tier_totals.get(tier, 0.0) + score
                expressed = window.expressed_gene_ids or []
                top_gene = expressed[0] if expressed else None

                # The PWPC Phase 1 SEMA enrichment (query_sema /
                # top_candidate_sema) went with SEMA in #593; the columns
                # stay and are written NULL.
                import contextlib as _contextlib

                def _log_label() -> None:
                    with (_wl if _wl is not None else _contextlib.nullcontext()):
                        cwola.log_query(
                            cymatix.genome.conn,
                            session_id=cwola_session_id,
                            party_id=cwola_party_id,
                            query=query,
                            tier_totals=cwola_tier_totals,
                            top_gene_id=top_gene,
                            ts=t0,
                        )
                        cwola.sweep_buckets(cymatix.genome.conn, now=clock.now())

                await run_store_call(_log_label)
        except Exception:
            log.debug("CWoLa log_query/sweep failed", exc_info=True)
        finally:
            if _rid_token is not None:
                try:
                    _pipeline_request_id.reset(_rid_token)
                except Exception:
                    pass

        # OTel latency histogram
        try:
            from ..telemetry import (
                context_latency_histogram,
                context_calls_by_class_counter,
                redact_query,
            )
            agent_label = _resolve_caller_agent(request, data)
            context_latency_histogram().record(
                _time.time() - t_wall,
                {
                    "health": health.status,
                    "budget_tier": window.metadata.get("budget_tier", "broad"),
                    "cold_tier_used": "False",  # frozen: cold tier removed (#593)
                    "class": caller_model_class,
                    "agent": agent_label,
                },
            )
            context_calls_by_class_counter().add(
                1, {"class": caller_model_class, "agent": agent_label},
            )
        except Exception:
            log.warning("OTel /context latency emit failed", exc_info=True)

        _emit_trace(
            request, packet_id=packet_id, traceparent=traceparent,
            query=query, session_id=cwola_session_id,
            chunks_fn=lambda: _window_chunks(window), kmblock=kmblock, t0=t0, t_wall=t_wall,
            pipeline_request_id=(window.metadata or {}).get("pipeline_request_id"),
            window=window,
        )
        return [response]

    @app.post("/context/packet")
    async def context_packet_endpoint(request: Request, fastapi_response: Response):
        """Freshness-labeled evidence packet for agent-safe actions."""
        return await _with_stage_dump(request, lambda: _packet_answer(request, fastapi_response))

    async def _packet_answer(request: Request, fastapi_response: Response):
        import time as _time

        t_wall = _time.time()
        t0 = clock.now()
        cymatix._last_activity_ts = t_wall
        packet_id, traceparent = _begin_packet(request, fastapi_response)

        data = await request.json()
        query = data.get("query", "")
        task_type = data.get("task_type", "explain")
        max_genes = data.get("max_genes", 8)
        include_raw = bool(data.get("include_raw", False))
        raw_max = data.get("max_item_chars")
        try:
            max_item_chars = int(raw_max) if raw_max is not None else None
        except (TypeError, ValueError):
            max_item_chars = None
        _pkt_principal = getattr(request.state, "principal", None)
        _pkt_authed = (
            _pkt_principal is not None
            and getattr(_pkt_principal, "auth_method", "anonymous") != "anonymous"
        )
        _pkt_sid = data.get("session_id")
        _pkt_sid = _pkt_sid.strip() if isinstance(_pkt_sid, str) and _pkt_sid.strip() else None
        if _pkt_sid is not None and _pkt_authed:
            _pkt_sid = f"{getattr(_pkt_principal, 'org_id', None) or 'default'}:{_pkt_principal.subject}:{_pkt_sid}"
        if data.get("clean", False):
            try:
                if _pkt_sid is not None:
                    try:
                        cymatix.reset_session_state(session_id=_pkt_sid)
                    except TypeError:
                        if not _pkt_authed:
                            cymatix.reset_session_state()
                elif not _pkt_authed:
                    cymatix.reset_session_state()
            except Exception:
                log.debug("reset_session_state failed", exc_info=True)
        read_only = _request_read_only(data)

        if not query or not str(query).strip():
            return JSONResponse({"error": "No query provided"}, status_code=400)

        try:
            max_genes = int(max_genes)
        except (TypeError, ValueError):
            max_genes = 8
        max_genes = max(1, min(max_genes, 32))

        profile, profile_error = _request_profile(data)
        if profile_error is not None:
            return profile_error
        from ..retrieval.profiles import use_retrieval_profile

        pkt_scope = getattr(request.state, "query_scope", None)
        with use_retrieval_profile(profile):  # carried over to the pool thread
            packet = await run_store_call(
                build_context_packet,
                str(query),
                task_type=str(task_type or "explain"),
                genome=cymatix.genome,
                max_genes=max_genes,
                now_ts=t0,
                read_only=read_only,
                include_raw=include_raw,
                max_item_chars=max_item_chars,
                budget_config=(
                    profile.overlay(config).budget if profile is not None else config.budget
                ),
                freshness_basis=config.context.freshness_basis,
                query_scope=pkt_scope,
            )
        packet_dict = packet.model_dump()
        request.state.audit_resource_ids = tuple(
            item.gene_id
            for item in (*packet.verified, *packet.stale_risk, *packet.companions)
            if item.gene_id
        )

        # Stage 6 (section 5): lift the know/miss block
        payload: dict = {}
        if packet_dict.get("know") is not None:
            payload["know"] = packet_dict["know"]
        elif packet_dict.get("miss") is not None:
            payload["miss"] = packet_dict["miss"]
        for k, v in packet_dict.items():
            if k in ("know", "miss"):
                continue
            payload[k] = v
        payload["response_mode"] = "packet"
        payload["packet_id"] = packet_id
        if profile is not None:
            payload["retrieval_profile"] = profile.name
        _emit_trace(
            request, packet_id=packet_id, traceparent=traceparent,
            query=query, session_id=_pkt_sid,
            chunks_fn=lambda: _packet_chunks(packet),
            kmblock=packet.know or packet.miss, t0=t0, t_wall=t_wall,
        )

        # PLR query-confidence head
        live_cfg = getattr(cymatix, "config", config)
        if live_cfg.plr.enabled:
            try:
                # #350 (W1.6b): thread the packet's request-scoped snapshot
                # through — the genome-global maps may already hold a
                # concurrent request's publication.
                plr_block = await run_store_call(
                    _compute_plr_confidence,
                    cymatix, live_cfg, str(query), now_ts=t0,
                    retrieval_scores=getattr(packet, "retrieval_scores", None),
                    tier_contributions=getattr(packet, "tier_contributions", None),
                )
                if plr_block is not None:
                    payload["plr_confidence"] = plr_block
            except Exception:
                log.warning("plr_confidence compute failed", exc_info=True)

        # Optional System One packet judge (experimental, default off). Sends
        # the query + item text to the configured provider; blocking HTTP, so
        # it runs off the event loop. Soft-fails inside the helper.
        so_cfg = getattr(live_cfg, "system_one", None)
        if so_cfg is not None and so_cfg.enabled:
            from fastapi.concurrency import run_in_threadpool
            from ..backends import system_one_backend
            payload["system_one"] = await run_in_threadpool(
                system_one_backend.compute_system_one_block, so_cfg, str(query), payload,
            )

        return payload

    @app.post("/context/refresh-plan")
    async def context_refresh_plan_endpoint(request: Request):
        """Just the refresh-before-action plan for an agent-safe task."""
        import time as _time

        t_wall = _time.time()
        t0 = clock.now()
        cymatix._last_activity_ts = t_wall

        data = await request.json()
        query = data.get("query", "")
        task_type = data.get("task_type", "edit")
        max_genes = data.get("max_genes", 8)
        _rp_principal = getattr(request.state, "principal", None)
        _rp_authed = (
            _rp_principal is not None
            and getattr(_rp_principal, "auth_method", "anonymous") != "anonymous"
        )
        if data.get("clean", False):
            _rp_sid = data.get("session_id")
            _rp_sid = _rp_sid.strip() if isinstance(_rp_sid, str) and _rp_sid.strip() else None
            if _rp_sid is not None and _rp_authed:
                _rp_sid = f"{getattr(_rp_principal, 'org_id', None) or 'default'}:{_rp_principal.subject}:{_rp_sid}"
            try:
                if _rp_sid is not None:
                    try:
                        cymatix.reset_session_state(session_id=_rp_sid)
                    except TypeError:
                        if not _rp_authed:
                            cymatix.reset_session_state()
                elif not _rp_authed:
                    cymatix.reset_session_state()
            except Exception:
                log.debug("reset_session_state failed", exc_info=True)
        read_only = _request_read_only(data)

        if not query or not str(query).strip():
            return JSONResponse({"error": "No query provided"}, status_code=400)

        try:
            max_genes = int(max_genes)
        except (TypeError, ValueError):
            max_genes = 8
        max_genes = max(1, min(max_genes, 32))

        rp_scope = getattr(request.state, "query_scope", None)
        targets = await run_store_call(
            get_refresh_targets,
            str(query),
            task_type=str(task_type or "edit"),
            genome=cymatix.genome,
            max_genes=max_genes,
            now_ts=t0,
            read_only=read_only,
            query_scope=rp_scope,
        )
        return {
            "query": str(query),
            "task_type": str(task_type or "edit"),
            "refresh_targets": [t.model_dump() for t in targets],
            "response_mode": "refresh_plan",
        }

    @app.post("/fingerprint")
    async def fingerprint_endpoint(request: Request):
        """Navigation-first retrieval payload with tier scores, not content."""
        import time as _time

        t_wall = _time.time()
        t0 = clock.now()
        cymatix._last_activity_ts = t_wall

        data = await request.json()
        query = data.get("query", "")
        if not query:
            return JSONResponse({"error": "No query provided"}, status_code=400)

        profile = str(
            data.get("profile") or config.context.fingerprint_mode_profile
        ).strip().lower()
        if profile not in {"fast", "balanced", "quality"}:
            return JSONResponse(
                {"error": "Invalid profile", "allowed": ["fast", "balanced", "quality"]},
                status_code=400,
            )

        # include_cold is accepted and ignored (cold tier removed, #593).
        session_context = data.get("session_context")
        if session_context is not None and not isinstance(session_context, dict):
            session_context = None

        _fp_principal = getattr(request.state, "principal", None)
        _fp_authed = (
            _fp_principal is not None
            and getattr(_fp_principal, "auth_method", "anonymous") != "anonymous"
        )
        if data.get("clean", False) and not _fp_authed:
            try:
                cymatix.reset_session_state()
            except Exception:
                log.debug("reset_session_state failed", exc_info=True)

        try:
            max_results = int(
                data.get("max_results", config.budget.max_fingerprints_per_turn)
            )
        except (TypeError, ValueError):
            max_results = config.budget.max_fingerprints_per_turn
        max_results = max(1, min(max_results, 200))

        # Optional score_floor
        score_floor_raw = data.get("score_floor")
        if score_floor_raw is None:
            score_floor = 0.0
        else:
            try:
                score_floor = float(score_floor_raw)
            except (TypeError, ValueError):
                return JSONResponse(
                    {"error": "score_floor must be a number"},
                    status_code=400,
                )
            if score_floor < 0:
                return JSONResponse(
                    {"error": "score_floor must be >= 0"},
                    status_code=400,
                )

        # Evaluation budget
        if score_floor > 0:
            eval_budget = min(max(max_results * 3, 50), 200)
        else:
            eval_budget = max_results

        fp_principal = getattr(request.state, "principal", None)
        fp_scope = getattr(request.state, "query_scope", None)
        fp_authed = fp_principal is not None and getattr(fp_principal, "auth_method", "anonymous") != "anonymous"
        if fp_authed and getattr(fp_principal, "party_id", None):
            party_id = _normalize_identity_token(fp_principal.party_id)
        else:
            party_id = _normalize_identity_token(data.get("party_id"))
            if party_id is None:
                party_id = (
                    None if fp_authed else _anonymous_party_id(config)
                ) or config.session.default_party_id

        # Semantic-wiring arm (PRD 2026-06-02): optional per-call query_type.
        # The bench injects the needle's ground-truth type so the arm can be
        # A/B'd; production callers omit it (a runtime semantic detector is a
        # separate track). Only "semantic" + CYMATIX_SEMANTIC_ARM=1 changes
        # retrieval; any other value (or arm off) is inert/byte-identical.
        query_type = (str(data.get("query_type", "")).strip().lower() or None)

        expand_query = profile in {"balanced", "quality"}
        use_harmonic = profile == "quality"
        use_sr = profile == "quality"
        use_cymatics = profile == "quality"
        use_harmonic_bin = profile == "quality"
        use_tcm = True

        def _retrieve_candidates():
            expanded_query, domains, entities = cymatix._prepare_query_signals(
                query,
                session_context=session_context,
                expand_query=expand_query,
            )
            candidates = cymatix._retrieve(
                domains,
                entities,
                eval_budget,
                query_text=query,
                party_id=party_id,
                use_harmonic=use_harmonic,
                use_sr=use_sr,
                query_type=query_type,
                query_scope=fp_scope,
            )
            retrieved_ids = tuple(g.gene_id for g in candidates)
            # Issue #350 (W1.6b): snapshot scores + tier contributions
            # atomically under the writer lock IMMEDIATELY after THIS
            # request's retrieval — the request-scoped capture the pipeline
            # does at context_manager.py (2026-07-18 bugbash). The old
            # post-refiner read left the whole refiner stage as a window
            # for a concurrent request to republish the genome-global
            # maps under this response's feet.
            # own_last: what THIS thread's retrieval published; several of
            # these can run at once in the route pool.
            base_scores = dict(own_last(cymatix.genome, "last_query_scores") or {})
            _tier_contribs = dict(
                own_last(cymatix.genome, "last_tier_contributions") or {})
            # query_scores= threads the snapshot through the refiners so
            # the cymatics/harmonic mutations land in THIS request's map
            # (byte-identical single-request: the refiners used to mutate
            # the genome-global map and we read it afterwards).
            candidates, refiner_contrib = cymatix._apply_candidate_refiners(
                query,
                candidates,
                eval_budget,
                use_cymatics=use_cymatics,
                use_harmonic_bin=use_harmonic_bin,
                use_tcm=use_tcm,
                query_scores=base_scores,
            )
            return (expanded_query, domains, entities, candidates, retrieved_ids,
                    base_scores, _tier_contribs, refiner_contrib)

        try:
            (expanded_query, domains, entities, candidates, retrieved_ids,
             base_scores, _tier_contribs, refiner_contrib) = await run_store_call(
                _retrieve_candidates)
            request.state.audit_resource_ids = retrieved_ids
        except Exception as exc:
            log.warning("/fingerprint failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": type(exc).__name__, "detail": str(exc)},
                status_code=500,
            )

        merged_tiers = _merge_tier_contributions(
            _tier_contribs,
            refiner_contrib,
        )

        def _final_score(gene_id: str) -> float:
            tcm_bonus = refiner_contrib.get(gene_id, {}).get("tcm", 0.0)
            return float(base_scores.get(gene_id, 0.0) + tcm_bonus)

        evaluated_total = len(candidates)
        above_floor = [g for g in candidates if _final_score(g.gene_id) >= score_floor]
        above_floor_total = len(above_floor)
        truncated = above_floor[:max_results]
        returned = len(truncated)
        filtered_by_floor = evaluated_total - above_floor_total
        truncated_by_cap = above_floor_total - returned
        # #209 phase 2 / roadmap §3b-10: floor/cap outcomes as counters so
        # score_floor / max_results tuning has a live distribution, not
        # just the response_hint string.
        try:
            from ..telemetry import fingerprint_filtered_counter
            if filtered_by_floor > 0:
                fingerprint_filtered_counter().add(
                    filtered_by_floor, {"cause": "floor"},
                )
            if truncated_by_cap > 0:
                fingerprint_filtered_counter().add(
                    truncated_by_cap, {"cause": "cap"},
                )
        except Exception:  # pragma: no cover
            pass

        attribution_map: dict = {}
        if truncated:
            try:
                attribution_map = await run_store_call(
                    registry.get_attributions_for_genes,
                    [g.gene_id for g in truncated],
                )
            except Exception:
                log.debug("Fingerprint attribution lookup failed", exc_info=True)

        fingerprints = []
        for rank, g in enumerate(truncated):
            path = None
            if g.promoter and g.promoter.metadata:
                path = g.promoter.metadata.get("path")
            tiers = merged_tiers.get(g.gene_id, {})
            tcm_bonus = refiner_contrib.get(g.gene_id, {}).get("tcm", 0.0)
            row = {
                "rank": rank,
                "gene_id": g.gene_id,
                "score": round(float(base_scores.get(g.gene_id, 0.0) + tcm_bonus), 4),
                "preview": (g.content or "")[:160],
                "path": path,
                "source": g.source_id or "",
                "domains": list(g.promoter.domains) if g.promoter else [],
                "entities": list(g.promoter.entities) if g.promoter else [],
                "chromatin": int(getattr(g, "chromatin", 0) or 0),
                "tier_contributions": {
                    k: round(float(v), 4) for k, v in sorted(tiers.items())
                },
            }
            attribution = attribution_map.get(g.gene_id)
            if attribution:
                row["authored_by_party"] = attribution.get("party_id")
                if attribution.get("handle"):
                    row["authored_by_handle"] = attribution["handle"]
            fingerprints.append(row)

        tier_totals: dict = {}
        for row in fingerprints:
            for tier, score in row["tier_contributions"].items():
                tier_totals[tier] = tier_totals.get(tier, 0.0) + score

        # response_hint
        if returned == 0 and evaluated_total > 0 and score_floor > 0:
            response_hint = (
                f"All {evaluated_total} evaluated candidates fell below "
                f"score_floor={score_floor}; consider lowering it or "
                f"refining the query."
            )
        elif truncated_by_cap > 0:
            response_hint = (
                f"{truncated_by_cap} additional candidates cleared the floor "
                f"but were truncated by max_results={max_results}; raise "
                f"max_results to see more."
            )
        elif filtered_by_floor > 0:
            response_hint = (
                f"{filtered_by_floor} evaluated candidates fell below "
                f"score_floor={score_floor}."
            )
        else:
            response_hint = "No filtering or truncation applied."

        latency_ms = round((_time.time() - t_wall) * 1000, 1)
        return {
            "mode": "fingerprint",
            "profile": profile,
            "query": query,
            "extracted": {
                "expanded_query": expanded_query,
                "domains": list(domains),
                "entities": list(entities),
            },
            "fingerprints": fingerprints,
            "count": len(fingerprints),
            "max_results": max_results,
            "score_floor": score_floor,
            "evaluated_total": evaluated_total,
            "above_floor_total": above_floor_total,
            "returned": returned,
            "filtered_by_floor": filtered_by_floor,
            "truncated_by_cap": truncated_by_cap,
            "response_hint": response_hint,
            "agent": {
                "recommendation": "triage",
                "hint": "Use tier fingerprints to decide which genes to fetch in full.",
                "latency_ms": latency_ms,
                "cold_tier_used": False,  # frozen: cold tier removed (#593)
                "cold_tier_count": 0,
                "tier_totals": {k: round(v, 4) for k, v in sorted(tier_totals.items())},
            },
        }
