"""EnterpriseRAG-Bench harness API routes for the Cymatix Launcher / Desktop UI.

Mounted on ``cymatix_context.launcher.app`` so the Benchmark tab runs natively
inside both the standalone launcher dashboard and the desktop (Electron / Tauri)
window, inheriting the launcher's per-launch token cookie and CSRF/loopback guard.
"""

from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..bench.models import BenchConfig, ConnectorSlot
from ..bench.runner import (
    BenchConfigError,
    BenchConflictError,
    BenchGateError,
    BenchRunner,
)


class BenchRunRequest(BaseModel):
    lane: Optional[str] = None
    suite_id: Optional[str] = None
    queries_path: Optional[str] = None
    gold_path: Optional[str] = None
    max_queries: Optional[int] = Field(default=None, ge=1, le=50000)


class VerifyConnectorRequest(BaseModel):
    slot: ConnectorSlot
    lane: Optional[str] = None


class ConfigureRequest(BaseModel):
    config: BenchConfig
    lane: Optional[str] = None


def _is_loopback_host(host_header: Optional[str]) -> bool:
    """True iff Host header targets loopback (blocks DNS-rebinding attacks)."""
    raw = (host_header or "").strip().lower()
    if not raw:
        return True
    if raw.startswith("["):
        end = raw.find("]")
        host = raw[1:end] if end != -1 else raw
    else:
        host = raw.split(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "::1", "testserver")


def install_bench_routes(app: FastAPI, bench_runner: BenchRunner) -> None:
    """Register ``/api/bench/*`` routes and loopback/CSRF middleware on *app*."""
    app.state.bench_runner = bench_runner

    @app.middleware("http")
    async def _bench_guard(request: Request, call_next):
        path = request.url.path
        if path != "/api/bench" and not path.startswith("/api/bench/"):
            return await call_next(request)
        if not _is_loopback_host(request.headers.get("host")):
            return JSONResponse(
                {"error": "bench endpoints require a loopback Host header"},
                status_code=403,
            )
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("x-cymatix-action") != "1":
                return JSONResponse(
                    {"error": "bench action requires X-Cymatix-Action header"},
                    status_code=403,
                )
        return await call_next(request)

    @app.get("/api/bench/status")
    async def bench_status(lane: Optional[str] = None):
        return await bench_runner.status(lane_name=lane)

    @app.get("/api/bench/events")
    async def bench_events():
        return StreamingResponse(
            bench_runner.subscribe(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/bench/run-baseline")
    async def bench_run_baseline(body: Optional[BenchRunRequest] = None):
        req = body or BenchRunRequest()
        try:
            return await bench_runner.start_baseline(
                lane_name=req.lane,
                suite_id=req.suite_id,
                queries_path=req.queries_path,
                gold_path=req.gold_path,
                max_queries=req.max_queries,
            )
        except BenchConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except BenchConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/bench/verify-connector")
    async def bench_verify_connector(body: VerifyConnectorRequest):
        try:
            res = await bench_runner.verify_connector(body.slot, lane_name=body.lane)
            return res.model_dump()
        except BenchGateError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/api/bench/configure")
    async def bench_configure(body: ConfigureRequest):
        try:
            return await bench_runner.configure(body.config, lane_name=body.lane)
        except BenchConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except BenchGateError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/api/bench/run-connected")
    async def bench_run_connected(body: Optional[BenchRunRequest] = None):
        req = body or BenchRunRequest()
        try:
            return await bench_runner.start_connected(
                lane_name=req.lane,
                suite_id=req.suite_id,
                queries_path=req.queries_path,
                gold_path=req.gold_path,
                max_queries=req.max_queries,
            )
        except BenchConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except BenchGateError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except BenchConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/bench/cancel")
    async def bench_cancel():
        return await bench_runner.cancel()
