"""Packet-trace read endpoints (issue #493, Phase 1).

``GET /trace/recent`` and ``GET /trace/{packet_id}``. Both answer from the
local JSONL written by ``telemetry/trace.py``; with tracing disabled they
return an empty list / 404. Both carry the ``[server] admin_token`` guard
(inert while the token is empty): ``full``-level records hold raw query
and chunk text.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .helpers import build_admin_auth
from .security import NO_ORG_SENTINEL, caller_org_constraint


class ActionBody(BaseModel):
    session_id: Optional[str] = None
    tool_name: str
    args: Any = None
    packet_id: Optional[str] = None


def setup_trace_routes(app: FastAPI, config, **_kw) -> None:
    # Every trace route filters by the caller's org, so org_admin may pass the gate.
    _admin_auth = [Depends(build_admin_auth(config, org_scoped=True))]

    def _tracer():
        t = getattr(app.state, "packet_tracer", None)
        return t if t is not None and t.enabled else None

    def _caller_org_constraint(request: Request) -> Optional[str]:
        return caller_org_constraint(getattr(request.state, "principal", None))

    @app.post("/trace/action", dependencies=_admin_auth)
    async def trace_action(body: ActionBody, request: Request):
        tracer = _tracer()
        if tracer is None:
            return JSONResponse({"error": "tracing disabled"}, status_code=404)
        from ..telemetry.trace import parse_traceparent
        eff_sid = body.session_id
        caller_org = _caller_org_constraint(request)
        if caller_org == NO_ORG_SENTINEL:
            return JSONResponse({"error": "Authenticated principal lacks org_id"}, status_code=403)
        if caller_org and eff_sid and not eff_sid.startswith(f"{caller_org}:"):
            principal = request.state.principal
            eff_sid = f"{caller_org}:{principal.subject}:{eff_sid}"
        rec = tracer.emit_action(
            eff_sid, body.tool_name, body.args, packet_id=body.packet_id,
            traceparent=parse_traceparent(request.headers.get("traceparent")),
            org_id=caller_org,
        )
        if rec is None:
            return JSONResponse({"error": "action not recorded"}, status_code=500)
        return {"packet_id": rec["packet_id"], "orphan": rec["orphan"]}

    # Registered before the {packet_id} route so "recent" is not captured by it.
    @app.get("/trace/recent", dependencies=_admin_auth)
    async def trace_recent(request: Request, session_id: Optional[str] = None, limit: int = 20,
                           event: Optional[str] = None):
        tracer = _tracer()
        if tracer is None:
            return []
        caller_org = _caller_org_constraint(request)
        if caller_org is None:
            return tracer.recent(session_id=session_id, limit=limit, event=event)
        if caller_org == NO_ORG_SENTINEL:
            return []
        # Org-bounded: exact match on the org stamped at emit time (records
        # without one, e.g. from before scoping or unbounded callers, are not
        # visible). Scan the newest 500 so filtering does not starve `limit`.
        rows = tracer.recent(session_id=session_id, limit=500, event=event)
        rows = [r for r in rows if r.get("org_id") == caller_org]
        return rows[: max(1, min(int(limit), 500))]

    @app.get("/trace/{packet_id}", dependencies=_admin_auth)
    async def trace_get(packet_id: str, request: Request):
        tracer = _tracer()
        rec = tracer.get(packet_id) if tracer is not None else None
        if rec is None:
            return JSONResponse({"error": "trace not found"}, status_code=404)
        caller_org = _caller_org_constraint(request)
        if caller_org is not None and rec.get("org_id") != caller_org:
            # NO_ORG_SENTINEL is never stamped, so a principal without an org
            # sees nothing either.
            return JSONResponse({"error": "trace not found"}, status_code=404)
        return rec
