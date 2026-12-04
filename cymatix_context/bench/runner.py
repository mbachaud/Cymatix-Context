"""Async benchmark runner for 1st-pass baseline and connected (reducer + responder) runs.

Supports two retrieval transports:
- **HTTP lane mode** (used by the Launcher / Desktop UI): queries a running
  Cymatix lane via ``POST /context/packet`` with ``ignore_delivered: true`` and
  reads provenance from ``GET /admin/config-dump``.
- **In-process mode** (used by tests / headless scripts): queries a
  ``CymatixContextManager`` directly with ``read_only=True, ignore_delivered=True``
  and calls ``reset_session_state()`` between needles to prevent self-contamination.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import statistics
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Deque, Dict, List, Optional, Tuple

import httpx

from ..cli.cmd_compare import load_queries
from .catalog import list_benchmark_suites, resolve_suite
from .connectors import ConnectorClient, ConnectorError
from .models import (
    BaselineQueryRecord,
    BaselineReceipt,
    BenchConfig,
    BenchStateStore,
    ConnectedReceipt,
    ConnectorSlot,
    ConnectorVerifyResult,
    _atomic_write_text,
    config_digest,
    store_identity,
)

DEFAULT_SMOKE_QUERIES: Tuple[str, ...] = (
    "What is the primary purpose and architecture of this repository?",
    "How is configuration loaded and what environment variables override it?",
    "How does retrieval scoring rank candidate documents?",
    "What authentication or security controls protect admin endpoints?",
    "How are benchmark receipts structured and validated?",
)

_CIRCUIT_BREAKER_STATUSES = frozenset({401, 402, 403})
_CIRCUIT_BREAKER_THRESHOLD = 3
_SSE_QUEUE_MAXSIZE = 256
_SSE_KEEPALIVE_S = 15.0
_RECENT_EVENTS_MAX = 64


class BenchConflictError(RuntimeError):
    """Raised when an operation conflicts with an active benchmark run (HTTP 409)."""


class BenchGateError(RuntimeError):
    """Raised when a gated operation is called without a valid baseline (HTTP 403)."""


class BenchConfigError(RuntimeError):
    """Raised when connectors are missing or invalid (HTTP 400)."""


@dataclass(frozen=True)
class LaneTarget:
    """HTTP target for a running Cymatix lane."""

    name: str
    base_url: str
    admin_token: str = ""
    genome_path: str = ""


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


def _load_gold_map(gold_path: Optional[Path]) -> Dict[str, List[str]]:
    """Load optional gold document IDs keyed by query text or string index."""
    if gold_path is None or not gold_path.exists():
        return {}
    raw = json.loads(gold_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, List[str]] = {}
    for k, v in raw.items():
        if isinstance(v, list):
            out[str(k)] = [str(x) for x in v]
        elif isinstance(v, str):
            out[str(k)] = [v]
    return out


def _score_recall(query: str, index: int, delivered_ids: List[str], gold_map: Dict[str, List[str]]) -> Tuple[Optional[bool], Optional[float]]:
    if not gold_map:
        return (None, None)
    expected = gold_map.get(query) or gold_map.get(str(index))
    if not expected:
        return (None, None)
    delivered_set = set(delivered_ids)
    hits = sum(1 for gid in expected if gid in delivered_set)
    return (hits > 0, round(hits / len(expected), 4))


def _resolve_queries(
    queries_path: Optional[str],
    max_queries: Optional[int],
) -> Tuple[List[str], str]:
    """Load queries from *queries_path* (or built-in smoke set) and return (queries, needle_set_id)."""
    if queries_path and queries_path.strip():
        p = Path(queries_path.strip())
        if not p.exists():
            raise BenchConfigError(f"Queries file not found: {p}")
        queries = load_queries(p)
        if not queries:
            raise BenchConfigError(f"Queries file contained no queries: {p}")
        digest = hashlib.sha256(p.read_bytes()).hexdigest()[:12]
        needle_id = f"{p.name}:{digest}"
    else:
        queries = list(DEFAULT_SMOKE_QUERIES)
        needle_id = "builtin-smoke-5"

    if max_queries is not None and max_queries > 0:
        queries = queries[:max_queries]
        needle_id = f"{needle_id}:limit={len(queries)}"
    return (queries, needle_id)


def _packet_items_from_http(packet: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], int]:
    """Extract canonical item dicts + estimated tokens from a /context/packet response."""
    items: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for bucket in ("verified", "stale_risk"):
        for raw in packet.get(bucket) or []:
            if not isinstance(raw, dict):
                continue
            did = str(raw.get("document_id") or raw.get("gene_id") or "").strip()
            if not did or did in seen:
                continue
            seen.add(did)
            items.append({
                "document_id": did,
                "source": str(raw.get("source") or raw.get("source_path") or ""),
                "content": str(raw.get("content") or raw.get("text") or ""),
            })
    est_tokens = int(packet.get("total_estimated_tokens") or packet.get("estimated_tokens") or 0)
    return (items, est_tokens)


def _packet_items_from_window(window: Any) -> Tuple[List[Dict[str, Any]], int]:
    """Extract canonical item dicts + estimated tokens from a ContextWindow."""
    items: List[Dict[str, Any]] = []
    delivered = getattr(window, "delivered_docs", None) or {}
    ids = list(getattr(window, "expressed_gene_ids", None) or [])
    for did in ids:
        doc = delivered.get(did)
        content = ""
        source = ""
        if doc is not None:
            content = str(getattr(doc, "content", "") or "")
            source = str(getattr(doc, "source", "") or getattr(doc, "source_path", "") or "")
        items.append({
            "document_id": str(did),
            "source": source,
            "content": content,
        })
    est_tokens = int(getattr(window, "total_estimated_tokens", 0) or 0)
    return (items, est_tokens)


class BenchRunner:
    """Manages baseline + connected benchmark runs, connector checks, and SSE streams."""

    def __init__(
        self,
        *,
        state_store: Optional[BenchStateStore] = None,
        cymatix: Any = None,
        config: Any = None,
        lane_resolver: Optional[Callable[[Optional[str]], LaneTarget]] = None,
        connector_client_factory: Optional[Callable[[], ConnectorClient]] = None,
        engine_sha_fn: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self.state = state_store or BenchStateStore()
        self._cymatix = cymatix
        self._config = config
        self._lane_resolver = lane_resolver
        self._connector_client_factory = connector_client_factory or ConnectorClient
        self._engine_sha_fn = engine_sha_fn

        self._active_task: Optional[asyncio.Task] = None
        self._cancel_event = asyncio.Event()
        self._active_run: Optional[Dict[str, Any]] = None
        self._subscribers: set[asyncio.Queue] = set()
        self._recent_events: Deque[Dict[str, Any]] = deque(maxlen=_RECENT_EVENTS_MAX)

    @property
    def is_running(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def _emit(self, event_type: str, data: Dict[str, Any]) -> None:
        event = {"type": event_type, "ts": int(time.time()), **data}
        self._recent_events.append(event)
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def _fetch_provenance(
        self,
        lane_name: Optional[str],
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        """Collect (engine_sha, store_path, store_bytes, config_sha256, resolved_config)."""
        if self._cymatix is not None and self._config is not None:
            resolved_cfg, cfg_sha = config_digest(self._config)
            s_path, s_bytes = store_identity(self._config)
            sha = self._engine_sha_fn() if self._engine_sha_fn else None
            return {
                "engine_sha": sha,
                "store_path": s_path,
                "store_bytes": s_bytes,
                "config_sha256": cfg_sha,
                "resolved_config": resolved_cfg,
                "lane": lane_name or "in-process",
            }

        if self._lane_resolver is None:
            raise BenchConfigError("No active Cymatix lane or context manager configured")

        target = self._lane_resolver(lane_name)
        headers: Dict[str, str] = {}
        if target.admin_token:
            headers["Authorization"] = f"Bearer {target.admin_token}"

        close_after = http_client is None
        client = http_client or httpx.AsyncClient(follow_redirects=False, timeout=15.0)
        try:
            resp = await client.get(f"{target.base_url.rstrip('/')}/admin/config-dump", headers=headers)
            if resp.status_code != 200:
                raise BenchConfigError(
                    f"Lane {target.name!r} /admin/config-dump returned HTTP {resp.status_code}"
                )
            dump = resp.json()
        except httpx.HTTPError as exc:
            raise BenchConfigError(f"Lane {target.name!r} unreachable: {exc}") from exc
        finally:
            if close_after:
                await client.aclose()

        cfg_obj = dump.get("config") or dump
        resolved_cfg, cfg_sha = config_digest(cfg_obj)
        raw_store = (
            dump.get("store_path")
            or dump.get("genome_path")
            or target.genome_path
            or ""
        )
        s_path = str(Path(raw_store).resolve()) if raw_store else ""
        s_bytes = 0
        if s_path:
            try:
                p = Path(s_path)
                if p.exists():
                    s_bytes = p.stat().st_size
            except OSError:
                s_bytes = 0
        return {
            "engine_sha": dump.get("engine_commit") or dump.get("commit"),
            "store_path": s_path,
            "store_bytes": s_bytes,
            "config_sha256": cfg_sha,
            "resolved_config": resolved_cfg,
            "lane": target.name,
        }

    def _validate_baseline_sync(self, provenance: Optional[Dict[str, Any]] = None) -> Tuple[Optional[BaselineReceipt], Optional[str]]:
        if self._config is not None:
            return self.state.validate_baseline(self._config)
        if not self.state.baseline_path.exists():
            return (None, "Need baseline to configure")
        receipt = self.state.load_baseline()
        if receipt is None:
            return (None, "Baseline receipt is corrupt; re-run baseline")
        if provenance:
            if provenance.get("store_path") and receipt.store_path and receipt.store_path != provenance["store_path"]:
                return (receipt, "Baseline store differs from active lane store; re-run baseline")
            if provenance.get("config_sha256") and receipt.config_sha256 and receipt.config_sha256 != provenance["config_sha256"]:
                return (receipt, "Baseline config differs from active lane config; re-run baseline")
        return (receipt, None)

    async def status(self, lane_name: Optional[str] = None) -> Dict[str, Any]:
        """Return full non-secret status for the UI."""
        provenance: Optional[Dict[str, Any]] = None
        lane_error: Optional[str] = None
        if self._config is None and self._lane_resolver is not None:
            try:
                provenance = await self._fetch_provenance(lane_name)
            except BenchConfigError as exc:
                lane_error = str(exc)

        baseline, stale_reason = self._validate_baseline_sync(provenance)
        baseline_ready = baseline is not None and stale_reason is None
        connectors = self.state.load_connectors()
        connected = self.state.load_connected()

        return {
            "baseline_ready": baseline_ready,
            "baseline_stale_reason": stale_reason,
            "baseline": baseline.summary() if baseline is not None else None,
            "connectors_configured": connectors is not None,
            "connectors": connectors.redacted_summary() if connectors is not None else None,
            "last_connected": connected.model_dump() if connected is not None else None,
            "running": self.is_running,
            "active_run": dict(self._active_run) if self._active_run else None,
            "lane_error": lane_error,
            "recent_events": list(self._recent_events)[-20:],
            "suites": list_benchmark_suites(),
        }

    async def verify_connector(
        self,
        slot: ConnectorSlot,
        *,
        lane_name: Optional[str] = None,
    ) -> ConnectorVerifyResult:
        """Verify a single connector slot live (gated behind a valid baseline)."""
        provenance = None
        if self._config is None and self._lane_resolver is not None:
            try:
                provenance = await self._fetch_provenance(lane_name)
            except BenchConfigError:
                provenance = None
        baseline, stale_reason = self._validate_baseline_sync(provenance)
        if baseline is None or stale_reason is not None:
            raise BenchGateError(stale_reason or "Need baseline to configure")

        client = self._connector_client_factory()
        try:
            return await client.verify_connector(slot)
        finally:
            await client.aclose()

    async def configure(
        self,
        cfg: BenchConfig,
        *,
        lane_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate, optionally verify live, and save both connector slots."""
        if self.is_running:
            raise BenchConflictError("Cannot update connector configuration while a benchmark run is active")

        provenance = None
        if self._config is None and self._lane_resolver is not None:
            try:
                provenance = await self._fetch_provenance(lane_name)
            except BenchConfigError:
                provenance = None
        baseline, stale_reason = self._validate_baseline_sync(provenance)
        if baseline is None or stale_reason is not None:
            raise BenchGateError(stale_reason or "Need baseline to configure")

        verification: Dict[str, Any] = {}
        if cfg.verify_before_save:
            client = self._connector_client_factory()
            try:
                red_res = await client.verify_connector(cfg.reducer_slot)
                ans_res = await client.verify_connector(cfg.responder_slot)
            finally:
                await client.aclose()
            verification = {
                "reducer": red_res.model_dump(),
                "responder": ans_res.model_dump(),
            }
            if not red_res.ok or not ans_res.ok:
                return {
                    "saved": False,
                    "verification": verification,
                    "connectors": cfg.redacted_summary(),
                }

        self.state.save_connectors(cfg)
        return {
            "saved": True,
            "verification": verification,
            "connectors": cfg.redacted_summary(),
        }

    async def _retrieve_one(
        self,
        query: str,
        *,
        lane_target: Optional[LaneTarget],
        http_client: Optional[httpx.AsyncClient],
    ) -> Tuple[List[Dict[str, Any]], int, float]:
        """Run one deterministic, non-contaminating retrieval pass."""
        t0 = time.perf_counter()
        if self._cymatix is not None:
            reset_fn = getattr(self._cymatix, "reset_session_state", None)
            if callable(reset_fn):
                reset_fn()
            window = await self._cymatix.build_context_async(
                query,
                ignore_delivered=True,
                read_only=True,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            items, est_tokens = _packet_items_from_window(window)
            return (items, est_tokens, elapsed_ms)

        assert lane_target is not None and http_client is not None
        headers = {"Content-Type": "application/json"}
        if lane_target.admin_token:
            headers["Authorization"] = f"Bearer {lane_target.admin_token}"
        resp = await http_client.post(
            f"{lane_target.base_url.rstrip('/')}/context/packet",
            headers=headers,
            json={"query": query, "ignore_delivered": True},
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status_code != 200:
            raise BenchConfigError(
                f"Lane {lane_target.name!r} /context/packet returned HTTP {resp.status_code}"
            )
        items, est_tokens = _packet_items_from_http(resp.json())
        return (items, est_tokens, elapsed_ms)

    async def start_baseline(
        self,
        *,
        lane_name: Optional[str] = None,
        suite_id: Optional[str] = None,
        queries_path: Optional[str] = None,
        gold_path: Optional[str] = None,
        max_queries: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Start a 1st-pass deterministic retrieval baseline run in the background."""
        if self.is_running:
            raise BenchConflictError("A benchmark run is already in progress")

        if suite_id and not (queries_path and queries_path.strip()):
            resolved = resolve_suite(suite_id)
            if resolved is None:
                raise BenchConfigError(f"Unknown benchmark suite: {suite_id!r}")
            queries_path, resolved_gold = resolved
            if not (gold_path and gold_path.strip()):
                gold_path = resolved_gold

        queries, needle_set_id = _resolve_queries(queries_path, max_queries)
        gold_map = _load_gold_map(Path(gold_path)) if gold_path and gold_path.strip() else {}
        provenance = await self._fetch_provenance(lane_name)
        lane_target = (
            self._lane_resolver(lane_name)
            if self._cymatix is None and self._lane_resolver is not None
            else None
        )

        run_id = f"base-{uuid.uuid4().hex[:10]}"
        self._cancel_event.clear()
        self._active_run = {
            "run_id": run_id,
            "mode": "baseline",
            "status": "running",
            "lane": provenance.get("lane", ""),
            "needle_set_id": needle_set_id,
            "queries_total": len(queries),
            "queries_completed": 0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "recall": None,
            "started_at": int(time.time()),
        }
        self._emit("start", dict(self._active_run))
        self._active_task = asyncio.create_task(
            self._run_baseline_loop(
                run_id=run_id,
                queries=queries,
                needle_set_id=needle_set_id,
                gold_map=gold_map,
                provenance=provenance,
                lane_target=lane_target,
            )
        )
        return dict(self._active_run)

    async def _run_baseline_loop(
        self,
        *,
        run_id: str,
        queries: List[str],
        needle_set_id: str,
        gold_map: Dict[str, List[str]],
        provenance: Dict[str, Any],
        lane_target: Optional[LaneTarget],
    ) -> None:
        t_start = time.perf_counter()
        latencies: List[float] = []
        recalls: List[float] = []
        records: List[BaselineQueryRecord] = []
        http_client = (
            httpx.AsyncClient(follow_redirects=False, timeout=60.0)
            if lane_target is not None
            else None
        )
        try:
            for idx, q in enumerate(queries):
                if self._cancel_event.is_set():
                    if self._active_run:
                        self._active_run["status"] = "cancelled"
                    self._emit("cancelled", {"run_id": run_id, "mode": "baseline", "queries_completed": len(records)})
                    return

                items, est_tokens, elapsed_ms = await self._retrieve_one(
                    q, lane_target=lane_target, http_client=http_client
                )
                doc_ids = [it["document_id"] for it in items]
                hit, rec = _score_recall(q, idx, doc_ids, gold_map)
                latencies.append(elapsed_ms)
                if rec is not None:
                    recalls.append(rec)
                records.append(
                    BaselineQueryRecord(
                        query_index=idx,
                        query=q,
                        latency_ms=elapsed_ms,
                        document_ids=doc_ids,
                        estimated_tokens=est_tokens,
                        hit=hit,
                        recall_at_k=rec,
                    )
                )
                p50 = _percentile(latencies, 50)
                p95 = _percentile(latencies, 95)
                avg_rec = round(statistics.mean(recalls), 4) if recalls else None
                if self._active_run:
                    self._active_run.update({
                        "queries_completed": len(records),
                        "p50_ms": p50,
                        "p95_ms": p95,
                        "recall": avg_rec,
                    })
                self._emit(
                    "progress",
                    {
                        "run_id": run_id,
                        "mode": "baseline",
                        "queries_completed": len(records),
                        "queries_total": len(queries),
                        "last_latency_ms": elapsed_ms,
                        "last_docs": len(doc_ids),
                        "p50_ms": p50,
                        "p95_ms": p95,
                        "recall": avg_rec,
                    },
                )

            total_s = round(time.perf_counter() - t_start, 2)
            receipt = BaselineReceipt(
                run_id=run_id,
                timestamp=int(time.time()),
                engine_sha=provenance.get("engine_sha"),
                store_path=provenance.get("store_path", ""),
                store_bytes=int(provenance.get("store_bytes", 0)),
                config_sha256=provenance.get("config_sha256", ""),
                needle_set_id=needle_set_id,
                queries_total=len(queries),
                queries_completed=len(records),
                total_s=total_s,
                p50_ms=_percentile(latencies, 50),
                p95_ms=_percentile(latencies, 95),
                recall=round(statistics.mean(recalls), 4) if recalls else None,
                resolved_config=provenance.get("resolved_config", {}),
                per_query=records,
            )
            self.state.save_baseline(receipt)
            if self._active_run:
                self._active_run["status"] = "completed"
                self._active_run["total_s"] = total_s
            self._emit("complete", {"run_id": run_id, "mode": "baseline", "receipt": receipt.summary()})
        except asyncio.CancelledError:
            if self._active_run:
                self._active_run["status"] = "cancelled"
            self._emit("cancelled", {"run_id": run_id, "mode": "baseline", "queries_completed": len(records)})
            raise
        except Exception as exc:
            if self._active_run:
                self._active_run["status"] = "error"
                self._active_run["error"] = str(exc)
            self._emit("error", {"run_id": run_id, "mode": "baseline", "error": str(exc)})
        finally:
            if http_client is not None:
                await http_client.aclose()

    async def start_connected(
        self,
        *,
        lane_name: Optional[str] = None,
        suite_id: Optional[str] = None,
        queries_path: Optional[str] = None,
        gold_path: Optional[str] = None,
        max_queries: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Start a full connected benchmark run (retrieval -> Slot A -> Slot B)."""
        if self.is_running:
            raise BenchConflictError("A benchmark run is already in progress")

        provenance = await self._fetch_provenance(lane_name)
        baseline, stale_reason = self._validate_baseline_sync(provenance)
        if baseline is None or stale_reason is not None:
            raise BenchGateError(stale_reason or "Need baseline to configure")

        connectors = self.state.load_connectors()
        if connectors is None:
            raise BenchConfigError("Connectors must be configured before running connected benchmark")

        if suite_id and not (queries_path and queries_path.strip()):
            resolved = resolve_suite(suite_id)
            if resolved is None:
                raise BenchConfigError(f"Unknown benchmark suite: {suite_id!r}")
            queries_path, resolved_gold = resolved
            if not (gold_path and gold_path.strip()):
                gold_path = resolved_gold

        queries, needle_set_id = _resolve_queries(queries_path, max_queries)
        gold_map = _load_gold_map(Path(gold_path)) if gold_path and gold_path.strip() else {}
        lane_target = (
            self._lane_resolver(lane_name)
            if self._cymatix is None and self._lane_resolver is not None
            else None
        )

        # Immutable snapshot of connector config for this run.
        cfg_snapshot = connectors.model_copy(deep=True)
        run_id = f"conn-{uuid.uuid4().hex[:10]}"
        self._cancel_event.clear()
        self._active_run = {
            "run_id": run_id,
            "mode": "connected",
            "status": "running",
            "lane": provenance.get("lane", ""),
            "needle_set_id": needle_set_id,
            "queries_total": len(queries),
            "queries_completed": 0,
            "errors": 0,
            "reducer_fallbacks": 0,
            "retrieval_p50_ms": 0.0,
            "reducer_p50_ms": 0.0,
            "responder_p50_ms": 0.0,
            "recall_reduced": None,
            "started_at": int(time.time()),
        }
        self._emit("start", dict(self._active_run))
        self._active_task = asyncio.create_task(
            self._run_connected_loop(
                run_id=run_id,
                baseline=baseline,
                cfg=cfg_snapshot,
                queries=queries,
                needle_set_id=needle_set_id,
                gold_map=gold_map,
                provenance=provenance,
                lane_target=lane_target,
            )
        )
        return dict(self._active_run)

    async def _run_connected_loop(
        self,
        *,
        run_id: str,
        baseline: BaselineReceipt,
        cfg: BenchConfig,
        queries: List[str],
        needle_set_id: str,
        gold_map: Dict[str, List[str]],
        provenance: Dict[str, Any],
        lane_target: Optional[LaneTarget],
    ) -> None:
        t_start = time.perf_counter()
        ret_lats: List[float] = []
        red_lats: List[float] = []
        ans_lats: List[float] = []
        reduced_recalls: List[float] = []
        errors = 0
        reducer_fallbacks = 0
        consecutive_auth_errors = 0
        circuit_breaker_tripped = False
        total_prompt_tokens = 0
        total_completion_tokens = 0
        completed = 0

        self.state.state_dir.mkdir(parents=True, exist_ok=True)
        staging_predictions = self.state.state_dir / f"predictions.{run_id}.jsonl"
        lane_http = (
            httpx.AsyncClient(follow_redirects=False, timeout=60.0)
            if lane_target is not None
            else None
        )
        conn_client = self._connector_client_factory()

        try:
            with staging_predictions.open("w", encoding="utf-8") as pred_fh:
                for idx, q in enumerate(queries):
                    if self._cancel_event.is_set():
                        if self._active_run:
                            self._active_run["status"] = "cancelled"
                        self._emit("cancelled", {"run_id": run_id, "mode": "connected", "queries_completed": completed})
                        return

                    row: Dict[str, Any] = {
                        "run_id": run_id,
                        "query_index": idx,
                        "query": q,
                    }
                    try:
                        items, _est_tok, ret_ms = await self._retrieve_one(
                            q, lane_target=lane_target, http_client=lane_http
                        )
                        ret_lats.append(ret_ms)
                        row["retrieval_ms"] = ret_ms
                        row["retrieved_ids"] = [it["document_id"] for it in items]

                        red_res = await conn_client.reduce_packet(cfg.reducer_slot, q, items)
                        red_lats.append(red_res.latency_ms)
                        total_prompt_tokens += red_res.prompt_tokens
                        total_completion_tokens += red_res.completion_tokens
                        if red_res.reducer_fallback:
                            reducer_fallbacks += 1

                        reduced_ids = [it["document_id"] for it in red_res.items]
                        _, rec_red = _score_recall(q, idx, reduced_ids, gold_map)
                        if rec_red is not None:
                            reduced_recalls.append(rec_red)

                        ans_res = await conn_client.answer_question(cfg.responder_slot, q, red_res.items)
                        ans_lats.append(ans_res.latency_ms)
                        total_prompt_tokens += ans_res.prompt_tokens
                        total_completion_tokens += ans_res.completion_tokens
                        consecutive_auth_errors = 0

                        row.update({
                            "reducer_ms": red_res.latency_ms,
                            "reducer_status": red_res.status_code,
                            "reducer_headers": red_res.routing_headers,
                            "reducer_fallback": red_res.reducer_fallback,
                            "reduced_ids": reduced_ids,
                            "responder_ms": ans_res.latency_ms,
                            "responder_status": ans_res.status_code,
                            "responder_headers": ans_res.routing_headers,
                            "answer": ans_res.text,
                            "prompt_tokens": red_res.prompt_tokens + ans_res.prompt_tokens,
                            "completion_tokens": red_res.completion_tokens + ans_res.completion_tokens,
                            "error": None,
                        })
                    except ConnectorError as exc:
                        errors += 1
                        row["error"] = str(exc)
                        row["error_status"] = exc.status_code
                        row["error_headers"] = exc.routing_headers
                        if exc.status_code in _CIRCUIT_BREAKER_STATUSES:
                            consecutive_auth_errors += 1
                        else:
                            consecutive_auth_errors = 0
                    except Exception as exc:
                        errors += 1
                        row["error"] = str(exc)
                        consecutive_auth_errors = 0

                    pred_fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    pred_fh.flush()
                    completed += 1

                    r_p50 = _percentile(ret_lats, 50)
                    red_p50 = _percentile(red_lats, 50)
                    ans_p50 = _percentile(ans_lats, 50)
                    avg_red_rec = round(statistics.mean(reduced_recalls), 4) if reduced_recalls else None

                    if self._active_run:
                        self._active_run.update({
                            "queries_completed": completed,
                            "errors": errors,
                            "reducer_fallbacks": reducer_fallbacks,
                            "retrieval_p50_ms": r_p50,
                            "reducer_p50_ms": red_p50,
                            "responder_p50_ms": ans_p50,
                            "recall_reduced": avg_red_rec,
                        })
                    self._emit(
                        "progress",
                        {
                            "run_id": run_id,
                            "mode": "connected",
                            "queries_completed": completed,
                            "queries_total": len(queries),
                            "errors": errors,
                            "reducer_fallbacks": reducer_fallbacks,
                            "retrieval_p50_ms": r_p50,
                            "reducer_p50_ms": red_p50,
                            "responder_p50_ms": ans_p50,
                            "last_status": row.get("responder_status") or row.get("error_status"),
                            "last_error": row.get("error"),
                        },
                    )

                    if consecutive_auth_errors >= _CIRCUIT_BREAKER_THRESHOLD:
                        circuit_breaker_tripped = True
                        break

            os.replace(staging_predictions, self.state.predictions_path)
            total_s = round(time.perf_counter() - t_start, 2)
            rec_red_final = round(statistics.mean(reduced_recalls), 4) if reduced_recalls else None
            rec_delta = (
                round(rec_red_final - baseline.recall, 4)
                if rec_red_final is not None and baseline.recall is not None
                else None
            )
            receipt = ConnectedReceipt(
                run_id=run_id,
                timestamp=int(time.time()),
                baseline_run_id=baseline.run_id,
                engine_sha=provenance.get("engine_sha"),
                store_path=provenance.get("store_path", ""),
                store_bytes=int(provenance.get("store_bytes", 0)),
                config_sha256=provenance.get("config_sha256", ""),
                needle_set_id=needle_set_id,
                queries_total=len(queries),
                queries_completed=completed,
                errors=errors,
                reducer_fallbacks=reducer_fallbacks,
                circuit_breaker_tripped=circuit_breaker_tripped,
                total_s=total_s,
                retrieval_p50_ms=_percentile(ret_lats, 50),
                reducer_p50_ms=_percentile(red_lats, 50),
                responder_p50_ms=_percentile(ans_lats, 50),
                recall_baseline=baseline.recall,
                recall_reduced=rec_red_final,
                recall_delta=rec_delta,
                total_prompt_tokens=total_prompt_tokens,
                total_completion_tokens=total_completion_tokens,
                predictions_path=str(self.state.predictions_path),
                reducer_summary=cfg.reducer_slot.redacted_summary(),
                responder_summary=cfg.responder_slot.redacted_summary(),
            )
            self.state.save_connected(receipt)
            if self._active_run:
                self._active_run["status"] = "completed"
                self._active_run["total_s"] = total_s
            self._emit("complete", {"run_id": run_id, "mode": "connected", "receipt": receipt.model_dump()})
        except asyncio.CancelledError:
            if self._active_run:
                self._active_run["status"] = "cancelled"
            self._emit("cancelled", {"run_id": run_id, "mode": "connected", "queries_completed": completed})
            raise
        except Exception as exc:
            if self._active_run:
                self._active_run["status"] = "error"
                self._active_run["error"] = str(exc)
            self._emit("error", {"run_id": run_id, "mode": "connected", "error": str(exc)})
        finally:
            await conn_client.aclose()
            if lane_http is not None:
                await lane_http.aclose()

    async def cancel(self) -> Dict[str, Any]:
        """Cooperatively cancel an active benchmark run."""
        if not self.is_running or self._active_task is None:
            return {"cancelled": False, "running": False}
        self._cancel_event.set()
        self._active_task.cancel()
        try:
            await self._active_task
        except (asyncio.CancelledError, Exception):
            pass
        return {"cancelled": True, "running": False}

    async def shutdown(self) -> None:
        """Cancel any active run on server/launcher shutdown."""
        if self.is_running:
            await self.cancel()

    async def subscribe(self) -> AsyncIterator[str]:
        """Async generator yielding SSE-formatted lines with immediate snapshot + keepalives."""
        q: asyncio.Queue = asyncio.Queue(maxsize=_SSE_QUEUE_MAXSIZE)
        self._subscribers.add(q)
        try:
            snapshot = {
                "type": "snapshot",
                "ts": int(time.time()),
                "running": self.is_running,
                "active_run": dict(self._active_run) if self._active_run else None,
                "recent_events": list(self._recent_events)[-20:],
            }
            yield f"data: {json.dumps(snapshot)}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=_SSE_KEEPALIVE_S)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(q)
