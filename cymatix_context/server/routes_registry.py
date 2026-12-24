"""Session registry and HITL routes: /sessions/*, /hitl/*, /context/expand,
/session/{session_id}/manifest, /sessions/{handle}/recent.

Extracted from the monolithic server.py -- NO logic changes.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from ..identity.registry import DEFAULT_HEARTBEAT_INTERVAL_S, DEFAULT_TTL_S
from .helpers import _request_party_id, run_store_call, store_route
from .security import NO_ORG_SENTINEL, _PayloadTooLarge, caller_org_constraint

log = logging.getLogger("cymatix.server")


def setup_registry_routes(app: FastAPI, cymatix, config, registry, **_kw) -> None:
    """Register session registry and HITL routes on *app*."""

    def _caller_org_constraint(request: Request) -> Optional[str]:
        return caller_org_constraint(getattr(request.state, "principal", None))

    def _party_org(party_id: str) -> tuple[bool, Optional[str]]:
        """(party row exists, its org_id or None)."""
        conn = getattr(getattr(registry, "genome", None), "conn", None)
        if conn is None:
            return False, None
        row = conn.execute("SELECT org_id FROM parties WHERE party_id = ?", (party_id,)).fetchone()
        return (row is not None), ((row[0] or None) if row is not None else None)

    def _participant_party(participant_id: str) -> Optional[str]:
        conn = getattr(getattr(registry, "genome", None), "conn", None)
        if conn is None:
            return None
        row = conn.execute(
            "SELECT party_id FROM participants WHERE participant_id = ?", (participant_id,),
        ).fetchone()
        return row[0] if row is not None else None

    def _org_party_ids(org_id: str) -> set[str]:
        conn = getattr(getattr(registry, "genome", None), "conn", None)
        if conn is None:
            return set()
        try:
            rows = conn.execute(
                "SELECT party_id FROM parties WHERE org_id = ?",
                (org_id,),
            ).fetchall()
            return {r[0] for r in rows if r[0]}
        except Exception:
            return set()

    @app.post("/sessions/register")
    async def session_register_endpoint(request: Request):
        """Register a participant under a party. Trust-on-first-use for party_id."""
        try:
            data = await request.json()
        except _PayloadTooLarge:
            raise
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        return await run_store_call(_register_session, request, data)

    def _register_session(request: Request, data: dict):
        if _caller_org_constraint(request) is None:
            return _register(request, data)
        # Calls run in worker threads: the org check, the insert and the org
        # link are one step, or two orgs could both claim one new party.
        with registry._wlock():
            return _register(request, data)

    def _register(request: Request, data: dict):
        party_id = data.get("party_id")
        handle = data.get("handle")
        # Validate identity tokens before touching the registry.
        if party_id is None or handle is None:
            raise HTTPException(
                status_code=400,
                detail="party_id and handle are required",
            )
        if not isinstance(party_id, str) or not isinstance(handle, str):
            raise HTTPException(
                status_code=400,
                detail="party_id and handle must be strings",
            )
        if "\x00" in party_id or "\x00" in handle:
            raise HTTPException(
                status_code=400,
                detail=(
                    "party_id/handle contain NULL bytes (binary payload "
                    "declared as text). Base64-encode binary content "
                    "before POSTing."
                ),
            )
        party_id_stripped = party_id.strip()
        handle_stripped = handle.strip()
        if not party_id_stripped or not handle_stripped:
            raise HTTPException(
                status_code=400,
                detail="party_id and handle must be non-empty",
            )
        if len(party_id_stripped) < 3 or len(handle_stripped) < 3:
            raise HTTPException(
                status_code=400,
                detail="party_id and handle must be at least 3 characters",
            )
        party_id = party_id_stripped
        handle = handle_stripped

        # An org-bounded caller may register under a party of its own org, or
        # create a brand-new party that is then linked to its org. It may not
        # join another org's party or claim an existing party with no org.
        caller_org = _caller_org_constraint(request)
        new_party = False
        if caller_org is not None:
            if caller_org == NO_ORG_SENTINEL:
                return JSONResponse({"error": "Authenticated principal lacks org_id"}, status_code=403)
            exists, party_org = _party_org(party_id)
            if exists and party_org != caller_org:
                return JSONResponse({"error": "party_id is not a party of the caller's org"}, status_code=403)
            new_party = not exists

        try:
            participant = registry.register_participant(
                party_id=party_id,
                handle=handle,
                workspace=data.get("workspace"),
                pid=data.get("pid"),
                capabilities=data.get("capabilities"),
                metadata=data.get("metadata"),
                display_name=data.get("display_name"),
                agent_kind=data.get("agent_kind"),
                mcp_host=data.get("mcp_host"),
                ide_detected=data.get("ide_detected"),
                ide_detection_via=data.get("ide_detection_via"),
                model_id=data.get("model_id"),
            )
            if new_party:
                registry.local_org(caller_org)
                with registry._wlock():
                    registry.genome.conn.execute(
                        "UPDATE parties SET org_id = ? WHERE party_id = ? "
                        "AND (org_id IS NULL OR org_id = '')",
                        (caller_org, party_id),
                    )
                    registry.genome.conn.commit()
        except Exception as exc:
            log.warning("Session register failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Registration failed: {exc}"},
                status_code=500,
            )

        return {
            "participant_id": participant.participant_id,
            "party_id": participant.party_id,
            "registered_at": participant.started_at,
            "heartbeat_interval_s": DEFAULT_HEARTBEAT_INTERVAL_S,
            "ttl_s": DEFAULT_TTL_S,
        }

    @app.post("/sessions/{participant_id}/announce")
    async def session_announce_endpoint(participant_id: str, request: Request):
        """Update model_id and (optionally) ide_detected on a participant."""
        try:
            data = await request.json()
        except _PayloadTooLarge:
            raise
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        return await run_store_call(_announce_session, participant_id, request, data)

    def _announce_session(participant_id: str, request: Request, data: dict):
        caller_org = _caller_org_constraint(request)
        if caller_org is not None:
            conn = getattr(getattr(registry, "genome", None), "conn", None)
            if conn is not None:
                row = conn.execute(
                    "SELECT p.party_id, pa.org_id FROM participants p "
                    "LEFT JOIN parties pa ON pa.party_id = p.party_id "
                    "WHERE p.participant_id = ?",
                    (participant_id,),
                ).fetchone()
                if row is None or row[1] != caller_org:
                    return JSONResponse({"error": "Participant not in caller organization"}, status_code=403)

        model_id = data.get("model_id")
        ide_override = data.get("ide_override")
        if model_id is not None and not isinstance(model_id, str):
            raise HTTPException(status_code=400, detail="model_id must be a string")
        if ide_override is not None and not isinstance(ide_override, str):
            raise HTTPException(status_code=400, detail="ide_override must be a string")

        try:
            registry.update_announcement(
                participant_id=participant_id,
                model_id=model_id,
                ide_override=ide_override,
            )
        except Exception as exc:
            log.warning("Announce failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Announce failed: {exc}"},
                status_code=500,
            )

        return JSONResponse({"ok": True})

    @app.post("/sessions/{participant_id}/heartbeat")
    async def session_heartbeat_endpoint(
        participant_id: str,
        request: Request,
    ):
        """Refresh last_heartbeat for a participant. Returns 404 if unknown."""
        try:
            body = await request.json()
        except _PayloadTooLarge:
            raise
        except Exception:
            body = None
        return await run_store_call(_heartbeat_session, participant_id, request, body)

    def _heartbeat_session(participant_id: str, request: Request, body):
        caller_org = _caller_org_constraint(request)
        if caller_org is not None:
            conn = getattr(getattr(registry, "genome", None), "conn", None)
            if conn is not None:
                row = conn.execute(
                    "SELECT p.party_id, pa.org_id FROM participants p "
                    "LEFT JOIN parties pa ON pa.party_id = p.party_id "
                    "WHERE p.participant_id = ?",
                    (participant_id,),
                ).fetchone()
                if row is not None and row[1] != caller_org:
                    return JSONResponse({"error": "Participant not in caller organization"}, status_code=403)

        result = registry.heartbeat(participant_id)
        if result is None:
            return JSONResponse(
                {"error": "Unknown participant_id -- please re-register"},
                status_code=404,
            )
        ttl_remaining_s, status = result

        # Optional presence-document emit.
        presence_gene_id: Optional[str] = None
        if isinstance(body, dict) and body:
            sec_runtime = getattr(getattr(app, "state", None), "security", None)
            if sec_runtime is not None and getattr(sec_runtime, "ingest_plugins", None):
                principal = getattr(request.state, "principal", None)
                presence_text = "\n".join(
                    str(body.get(k) or "") for k in ("current_focus", "blocked_on", "notes") if body.get(k)
                )
                if presence_text:
                    dec = sec_runtime.evaluate_ingest_policy(presence_text, "text", None, principal)
                    if not dec.allowed:
                        return JSONResponse({"error": dec.reason or "Presence blocked by policy"}, status_code=403)
            try:
                safe_party = body.get("party_id") if caller_org is None else None
                presence_gene_id = registry.upsert_presence_gene(
                    participant_id,
                    handle=body.get("handle"),
                    party_id=safe_party,
                    current_focus=body.get("current_focus"),
                    blocked_on=body.get("blocked_on"),
                    in_flight=body.get("in_flight"),
                    last_commit_hash=body.get("last_commit_hash"),
                    extra_notes=body.get("notes"),
                )
            except Exception:
                log.warning(
                    "presence gene upsert failed for %s",
                    participant_id, exc_info=True,
                )

        return {
            "ok": True,
            "ttl_remaining_s": ttl_remaining_s,
            "status": status,
            "presence_gene_id": presence_gene_id,
        }

    @app.get("/sessions")
    @store_route
    def session_list_endpoint(
        request: Request,
        party_id: Optional[str] = None,
        status: str = "active",
        workspace: Optional[str] = None,
    ):
        """List participants. Filters: party_id, status, workspace prefix."""
        try:
            infos = registry.list_participants(
                party_id=party_id,
                status_filter=status,
                workspace_prefix=workspace,
            )
            caller_org = _caller_org_constraint(request)
            if caller_org is not None:
                allowed_parties = _org_party_ids(caller_org)
                infos = [info for info in infos if info.party_id in allowed_parties]
        except Exception as exc:
            log.warning("Session list failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"List failed: {exc}"},
                status_code=500,
            )
        return {
            "participants": [info.model_dump() for info in infos],
            "count": len(infos),
        }

    @app.get("/sessions/{handle}/recent")
    @store_route
    def session_recent_endpoint(
        request: Request,
        handle: str,
        limit: int = 10,
        party_id: Optional[str] = None,
        since: Optional[float] = None,
    ):
        """Return recent documents authored by a handle, chronologically."""
        query_scope = getattr(request.state, "query_scope", None)
        principal = getattr(request.state, "principal", None)
        if (
            principal is not None
            and getattr(principal, "auth_method", "anonymous") != "anonymous"
            and getattr(principal, "party_id", None)
        ):
            party_id = principal.party_id
        try:
            genes = registry.get_recent_by_handle(
                handle=handle,
                limit=limit,
                party_id=party_id,
                since=since,
            )
            if genes and query_scope is not None and not getattr(query_scope, "is_unrestricted", True):
                from ..knowledge_store import filter_gene_ids_by_scope
                allowed = filter_gene_ids_by_scope(
                    cymatix.genome.read_conn.cursor(),
                    (g["gene_id"] for g in genes if g.get("gene_id")),
                    query_scope,
                )
                genes = [g for g in genes if g.get("gene_id") in allowed]
        except Exception as exc:
            log.warning("Session recent failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Recent lookup failed: {exc}"},
                status_code=500,
            )
        return {
            "handle": handle,
            "genes": genes,
            "count": len(genes),
        }

    # -- AI-Consumer Sprint 3: 1-hop neighborhood expand --

    @app.get("/context/expand")
    @store_route
    def context_expand_endpoint(
        request: Request,
        gene_id: str,
        direction: str = "forward",
        k: int = 5,
        session_id: Optional[str] = None,
        party_id: Optional[str] = None,
    ):
        """1-hop expand from `gene_id`. See cymatix_context/expand.py.

        ``party_id`` resolves as on ``/context``.
        """
        query_scope = getattr(request.state, "query_scope", None)
        principal = getattr(request.state, "principal", None)
        eff_session = session_id
        if (
            eff_session is not None
            and principal is not None
            and getattr(principal, "auth_method", "anonymous") != "anonymous"
        ):
            eff_session = f"{principal.org_id or 'default'}:{principal.subject}:{eff_session}"
        try:
            from ..retrieval import expand as _expand
            result = _expand.expand_neighbors(
                cymatix.genome,
                gene_id=gene_id,
                direction=direction,
                k=max(1, min(100, int(k))),
                session_id=eff_session,
                query_scope=query_scope,
                party_id=_request_party_id(principal, {"party_id": party_id}, config),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            log.warning("context_expand failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Expand failed: {exc}"},
                status_code=500,
            )
        return result

    # -- AI-Consumer Sprint 2: session working-set introspection --

    @app.get("/session/{session_id}/manifest")
    @store_route
    def session_manifest_endpoint(request: Request, session_id: str, limit: int = 500):
        """List document deliveries recorded for a session."""
        query_scope = getattr(request.state, "query_scope", None)
        principal = getattr(request.state, "principal", None)
        eff_session = session_id
        if (
            principal is not None
            and getattr(principal, "auth_method", "anonymous") != "anonymous"
        ):
            eff_session = f"{principal.org_id or 'default'}:{principal.subject}:{session_id}"
        try:
            from ..identity import session_delivery as _sd
            rows = _sd.session_manifest(
                cymatix.genome.conn,
                session_id=eff_session,
                limit=max(1, min(5000, int(limit))),
            )
            if rows and query_scope is not None and not getattr(query_scope, "is_unrestricted", True):
                from ..knowledge_store import filter_gene_ids_by_scope
                allowed = filter_gene_ids_by_scope(
                    cymatix.genome.read_conn.cursor(),
                    (r.get("gene_id") for r in rows if r.get("gene_id")),
                    query_scope,
                )
                rows = [r for r in rows if r.get("gene_id") in allowed]
        except Exception as exc:
            log.warning("session_manifest failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Session manifest lookup failed: {exc}"},
                status_code=500,
            )
        return {
            "session_id": session_id,
            "deliveries": rows,
            "count": len(rows),
        }

    # -- HITL event endpoints --

    @app.post("/hitl/emit")
    async def hitl_emit_endpoint(request: Request):
        """Record a HITL pause event."""
        try:
            data = await request.json()
        except _PayloadTooLarge:
            raise
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        return await run_store_call(_emit_hitl, request, data)

    def _emit_hitl(request: Request, data: dict):
        pause_type = data.get("pause_type")
        if not pause_type:
            return JSONResponse(
                {"error": "pause_type is required"}, status_code=400,
            )

        # Org-bounded callers may only emit for parties (direct, or via the
        # participant) that already belong to their org.
        caller_org = _caller_org_constraint(request)
        if caller_org is not None:
            parties = []
            if data.get("participant_id"):
                parties.append(_participant_party(str(data.get("participant_id"))))
            if data.get("party_id"):
                parties.append(str(data.get("party_id")))
            if not parties or any(
                p is None or _party_org(p)[1] != caller_org for p in parties
            ):
                return JSONResponse(
                    {"error": "participant/party is not in the caller's org"}, status_code=403,
                )

        try:
            event_id = registry.emit_hitl_event(
                participant_id=data.get("participant_id"),
                pause_type=pause_type,
                task_context=data.get("task_context"),
                resolved_without_operator=bool(
                    data.get("resolved_without_operator", False)
                ),
                chat_signals=data.get("chat_signals"),
                genome_snapshot=data.get("genome_snapshot"),
                metadata=data.get("metadata"),
                party_id=data.get("party_id"),
            )
        except Exception as exc:
            log.warning("HITL emit failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Emit failed: {exc}"}, status_code=500,
            )

        if event_id is None:
            return JSONResponse(
                {
                    "error": (
                        "Event not written -- unknown participant_id and no "
                        "party_id provided, or participant_id not registered."
                    )
                },
                status_code=400,
            )
        return {"event_id": event_id, "ok": True}

    @app.get("/hitl/recent")
    @store_route
    def hitl_recent_endpoint(
        request: Request,
        party_id: Optional[str] = None,
        participant_id: Optional[str] = None,
        pause_type: Optional[str] = None,
        since: Optional[float] = None,
        until: Optional[float] = None,
        limit: int = 50,
    ):
        """List recent HITL events, newest first."""
        safe_limit = max(1, min(int(limit), 500))
        try:
            events = registry.get_hitl_events(
                party_id=party_id,
                participant_id=participant_id,
                pause_type=pause_type,
                since=since,
                until=until,
                limit=safe_limit,
            )
            caller_org = _caller_org_constraint(request)
            if caller_org is not None:
                allowed_parties = _org_party_ids(caller_org)
                events = [ev for ev in events if ev.get("party_id") in allowed_parties]
        except Exception as exc:
            log.warning("HITL recent failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Recent lookup failed: {exc}"}, status_code=500,
            )
        return {"events": events, "count": len(events)}
