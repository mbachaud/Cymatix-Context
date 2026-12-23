"""Offline unit + FastAPI TestClient suite for the EnterpriseRAG-Bench harness."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from cymatix_context.bench.connectors import (
    ConnectorClient,
    ConnectorError,
    extract_safe_headers,
    validate_connector_url,
)
from cymatix_context.bench.models import (
    AuthMode,
    BenchConfig,
    BenchStateStore,
    ConnectorSlot,
    ProviderKind,
    redact_url,
)
from cymatix_context.bench.runner import BenchRunner
from cymatix_context.cli.dispatcher import BUILTIN_COMMANDS, main as cli_main


# ── Helpers / Fakes ──────────────────────────────────────────────────────


@dataclass
class _FakeGenomeCfg:
    path: str


@dataclass
class _FakeServerCfg:
    host: str = "127.0.0.1"
    port: int = 11437
    admin_token: str = "super-secret-admin-token"


@dataclass
class _FakeConfig:
    genome: _FakeGenomeCfg
    server: _FakeServerCfg = field(default_factory=_FakeServerCfg)
    retrieval_knob: str = "fast-v1"


class _FakeContextManager:
    """Records every build_context_async and reset_session_state call."""

    def __init__(self, doc_map: Dict[str, List[str]]) -> None:
        self.doc_map = doc_map
        self.calls: List[Dict[str, Any]] = []
        self.resets: int = 0

    def reset_session_state(self) -> None:
        self.resets += 1

    async def build_context_async(
        self,
        query: str,
        *,
        ignore_delivered: bool = False,
        read_only: bool = False,
        **kwargs: Any,
    ) -> Any:
        self.calls.append({
            "query": query,
            "ignore_delivered": ignore_delivered,
            "read_only": read_only,
            **kwargs,
        })
        doc_ids = self.doc_map.get(query, ["doc-1", "doc-2"])
        delivered = {
            did: SimpleNamespace(content=f"Evidence text for {did}", source=f"src/{did}.md")
            for did in doc_ids
        }
        return SimpleNamespace(
            expressed_gene_ids=doc_ids,
            delivered_docs=delivered,
            total_estimated_tokens=120 * len(doc_ids),
        )


def _mock_client_factory(handler) -> Any:
    def _factory() -> ConnectorClient:
        transport = httpx.MockTransport(handler)
        return ConnectorClient(client=httpx.AsyncClient(transport=transport, follow_redirects=False))

    return _factory


def _build_launcher_test_app(tmp_path: Path, runner: BenchRunner, *, token: Optional[str] = None):
    from cymatix_context.launcher.app import create_app

    store = MagicMock()
    store.load.return_value = {}
    supervisor = MagicMock()
    supervisor.is_running.return_value = True
    supervisor.owns_process.return_value = False
    supervisor.last_start_pending = False
    supervisor.cymatix_port = 11437
    supervisor.cymatix_host = "127.0.0.1"
    collector = MagicMock()
    collector.collect.return_value = {
        "cymatix": {"running": True, "availability": "ok"},
    }
    return create_app(
        store=store,
        supervisor=supervisor,
        collector=collector,
        token=token,
        bench_runner=runner,
    )


def _local_client(app, *, peer: str = "127.0.0.1") -> TestClient:
    """A client the bench guard sees as *peer*, sending a loopback Host by default."""
    return TestClient(app, base_url="http://127.0.0.1", client=(peer, 50000))


def _wait_until_idle(client: TestClient, headers: Optional[Dict[str, str]] = None, timeout_s: float = 5.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st = client.get("/api/bench/status", headers=headers or {}).json()
        if not st.get("running"):
            return st
        time.sleep(0.05)
    raise AssertionError("Benchmark run did not finish within timeout")


# ── 1. SSRF, Redirect, URL Redaction & Header Allowlist ──────────────────


def test_validate_connector_url_ssrf_and_schemes():
    assert validate_connector_url("http://127.0.0.1:8080/v1/chat/completions").startswith("http://127.0.0.1")
    assert validate_connector_url("http://localhost:11434/v1/chat/completions").startswith("http://localhost")
    assert validate_connector_url("https://1.1.1.1/v1/chat/completions").startswith("https://")

    with pytest.raises(ConnectorError, match="loopback-only"):
        validate_connector_url("http://1.1.1.1/v1/chat/completions")

    with pytest.raises(ConnectorError, match="Blocked destination IP"):
        validate_connector_url("https://169.254.169.254/latest/meta-data/")

    with pytest.raises(ConnectorError, match="Blocked destination IP"):
        validate_connector_url("https://0.0.0.0/v1/chat/completions")

    with pytest.raises(ConnectorError, match="Private network"):
        validate_connector_url("https://10.0.0.5/v1/chat/completions")

    # Explicit opt-in allows private RFC1918 LAN router.
    assert validate_connector_url("https://10.0.0.5/v1/chat/completions", allow_private=True)


def test_redact_url_and_safe_headers():
    assert redact_url("https://user:pass@generativelanguage.googleapis.com/v1beta/models/g:generateContent?key=SECRET123") == (
        "https://generativelanguage.googleapis.com/v1beta/models/g:generateContent"
    )
    safe = extract_safe_headers({
        "X-Request-Id": "req-123",
        "X-Router-Node": "edge-us-west",
        "X-RateLimit-Remaining-Requests": "42",
        "Set-Cookie": "session=secret",
        "Authorization": "Bearer leak",
    })
    assert safe == {
        "x-request-id": "req-123",
        "x-router-node": "edge-us-west",
        "x-ratelimit-remaining-requests": "42",
    }


def test_connector_blocks_redirects_and_uses_protocol_headers():
    seen_requests: List[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append(req)
        if "redirect" in str(req.url):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
        if "anthropic" in str(req.url):
            return httpx.Response(200, json={"content": [{"type": "text", "text": "OK"}], "usage": {"input_tokens": 2, "output_tokens": 1}, "model": "claude-sonnet"})
        if "google" in str(req.url):
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}], "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1}})
        return httpx.Response(
            200,
            headers={"x-router-tier": "mobile-pro", "set-cookie": "hidden=1"},
            json={"choices": [{"message": {"content": "OK"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}, "model": "router-v1"},
        )

    async def _run():
        client = _mock_client_factory(handler)()
        try:
            # 302 redirect is blocked.
            redir_slot = ConnectorSlot(
                auth_mode=AuthMode.MOBILE_ROUTER,
                provider=ProviderKind.CYMATIX_ROUTER,
                endpoint_url="http://127.0.0.1:9999/redirect",
                model="m",
                credential="tok-secret-1234",
            )
            r0 = await client.verify_connector(redir_slot)
            assert r0.ok is False
            assert r0.status_code == 302
            assert "redirect blocked" in (r0.error or "").lower()

            # Anthropic subscription_oauth uses Authorization: Bearer (not x-api-key).
            anth_slot = ConnectorSlot(
                auth_mode=AuthMode.SUBSCRIPTION_OAUTH,
                provider=ProviderKind.ANTHROPIC,
                endpoint_url="http://127.0.0.1:9999/anthropic",
                model="claude-sonnet",
                credential="oauth-sess-9999",
            )
            r1 = await client.verify_connector(anth_slot)
            assert r1.ok is True
            assert seen_requests[-1].headers.get("authorization") == "Bearer oauth-sess-9999"

            # Google Gemini sends x-goog-api-key header, never ?key= query param.
            goog_slot = ConnectorSlot(
                auth_mode=AuthMode.API_KEY,
                provider=ProviderKind.GOOGLE,
                endpoint_url="http://127.0.0.1:9999/google",
                model="gemini-2.5-flash",
                credential="AIza-secret-8888",
            )
            r2 = await client.verify_connector(goog_slot)
            assert r2.ok is True
            assert "key=" not in str(seen_requests[-1].url)
            assert seen_requests[-1].headers.get("x-goog-api-key") == "AIza-secret-8888"

            # Paid Mobile Router captures allowlisted routing headers only.
            router_slot = ConnectorSlot(
                auth_mode=AuthMode.MOBILE_ROUTER,
                provider=ProviderKind.CYMATIX_ROUTER,
                endpoint_url="http://127.0.0.1:9999/v1/chat/completions",
                model="router-v1",
                credential="rtr-token-7777",
                extra_headers={"X-Router-App": "mobile-ios"},
            )
            r3 = await client.verify_connector(router_slot)
            assert r3.ok is True
            assert r3.routing_headers == {"x-router-tier": "mobile-pro"}
            assert seen_requests[-1].headers.get("x-router-app") == "mobile-ios"
        finally:
            await client.aclose()

    asyncio.run(_run())


# ── 2. Full Gated Workflow, CSRF/Loopback Guard, Non-Contamination, UI ───


def test_full_bench_harness_workflow_and_gating(tmp_path: Path):
    db_file = tmp_path / "test.genome.db"
    db_file.write_bytes(b"sqlite-placeholder")

    queries_file = tmp_path / "needles.json"
    queries_file.write_text(json.dumps(["What is alpha?", "What is beta?"]), encoding="utf-8")
    gold_file = tmp_path / "gold.json"
    gold_file.write_text(json.dumps({"What is alpha?": ["doc-a"], "What is beta?": ["doc-b"]}), encoding="utf-8")

    fake_cm = _FakeContextManager({
        "What is alpha?": ["doc-a", "doc-x"],
        "What is beta?": ["doc-b", "doc-y"],
    })
    cfg = _FakeConfig(genome=_FakeGenomeCfg(path=str(db_file)))
    state = BenchStateStore(state_dir=tmp_path / "bench_state")

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        if "packet filter" in sys_msg.lower():
            user_obj = json.loads(body["messages"][1]["content"])
            first_id = user_obj["candidates"][0]["document_id"]
            return httpx.Response(
                200,
                headers={"x-router-stage": "reducer"},
                json={"choices": [{"message": {"content": json.dumps({"selected_ids": [first_id]})}}], "usage": {"prompt_tokens": 20, "completion_tokens": 5}},
            )
        return httpx.Response(
            200,
            headers={"x-router-stage": "responder"},
            json={"choices": [{"message": {"content": "Grounded answer."}}], "usage": {"prompt_tokens": 30, "completion_tokens": 10}},
        )

    runner = BenchRunner(
        state_store=state,
        cymatix=fake_cm,
        config=cfg,
        connector_client_factory=_mock_client_factory(llm_handler),
        engine_sha_fn=lambda: "deadbeef1234",
    )
    app = _build_launcher_test_app(tmp_path, runner)
    action = {"X-Cymatix-Action": "1"}

    with _local_client(app) as client:
        # Dashboard renders Benchmark tab + locked Configure tooltip.
        html = client.get("/").text
        assert 'data-tab="benchmark"' in html
        assert 'id="bench-view"' in html
        assert 'data-tooltip="Need baseline to configure"' in html
        assert 'id="bench-btn-configure"' in html
        assert "/static/bench.js" in html

        # CSRF & DNS-rebinding guards.
        assert client.post("/api/bench/run-baseline", json={}).status_code == 403
        assert client.get("/api/bench/status", headers={"Host": "evil.example"}).status_code == 403

        # Initial status: baseline_ready is False; configure/verify/connected are 403.
        st0 = client.get("/api/bench/status").json()
        assert st0["baseline_ready"] is False
        assert st0["baseline_stale_reason"] == "Need baseline to configure"

        slot_payload = {
            "auth_mode": "mobile_router",
            "provider": "cymatix_router",
            "endpoint_url": "http://127.0.0.1:9999/v1/chat/completions",
            "model": "router-model",
            "credential": "secret-router-key-9999",
            "extra_headers": {"X-Router-Auth": "secret-hdr"},
        }
        assert client.post("/api/bench/verify-connector", headers=action, json={"slot": slot_payload}).status_code == 403
        assert client.post("/api/bench/configure", headers=action, json={"config": {"reducer_slot": slot_payload, "responder_slot": slot_payload}}).status_code == 403
        assert client.post("/api/bench/run-connected", headers=action, json={}).status_code == 403

        # Run 1st-pass baseline.
        r_base = client.post(
            "/api/bench/run-baseline",
            headers=action,
            json={"queries_path": str(queries_file), "gold_path": str(gold_file)},
        )
        assert r_base.status_code == 200
        st1 = _wait_until_idle(client)
        assert st1["baseline_ready"] is True
        assert st1["baseline"]["queries_completed"] == 2
        assert st1["baseline"]["recall"] == 1.0
        assert st1["baseline"]["engine_sha"] == "deadbeef1234"

        # Verify non-contamination invariants (read_only=True, ignore_delivered=True, reset per query).
        assert len(fake_cm.calls) == 2
        assert fake_cm.resets == 2
        assert all(c["read_only"] is True and c["ignore_delivered"] is True for c in fake_cm.calls)

        # Configure is now unlocked; secrets are redacted in /status and omitted on disk when persist_secrets=False.
        r_cfg = client.post(
            "/api/bench/configure",
            headers=action,
            json={"config": {"reducer_slot": slot_payload, "responder_slot": slot_payload, "verify_before_save": True, "persist_secrets": False}},
        )
        assert r_cfg.status_code == 200
        assert r_cfg.json()["saved"] is True

        st2 = client.get("/api/bench/status").json()
        raw_status = json.dumps(st2)
        assert "secret-router-key-9999" not in raw_status
        assert "secret-hdr" not in raw_status
        assert st2["connectors"]["reducer_slot"]["credential_hint"] == "...9999"
        assert "secret-router-key-9999" not in state.connectors_path.read_text(encoding="utf-8")

        # Run connected benchmark & check side-by-side receipt + predictions.jsonl.
        r_conn = client.post(
            "/api/bench/run-connected",
            headers=action,
            json={"queries_path": str(queries_file), "gold_path": str(gold_file)},
        )
        assert r_conn.status_code == 200
        st3 = _wait_until_idle(client)
        last = st3["last_connected"]
        assert last is not None
        assert last["queries_completed"] == 2
        assert last["errors"] == 0
        assert last["recall_baseline"] == 1.0
        assert last["recall_reduced"] == 1.0
        assert last["recall_delta"] == 0.0
        assert last["total_prompt_tokens"] == 100
        assert last["total_completion_tokens"] == 30
        preds = [json.loads(line) for line in state.predictions_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(preds) == 2
        assert preds[0]["answer"] == "Grounded answer."
        assert preds[0]["reducer_headers"] == {"x-router-stage": "reducer"}
        assert preds[0]["responder_headers"] == {"x-router-stage": "responder"}

        # Mutating active config invalidates baseline freshness and re-locks Configure.
        cfg.retrieval_knob = "changed-v2"
        st4 = client.get("/api/bench/status").json()
        assert st4["baseline_ready"] is False
        assert "differs" in (st4["baseline_stale_reason"] or "")
        assert client.post("/api/bench/configure", headers=action, json={"config": {"reducer_slot": slot_payload, "responder_slot": slot_payload}}).status_code == 403


def test_reducer_hallucinated_ids_fallback_and_circuit_breaker(tmp_path: Path):
    db_file = tmp_path / "test.genome.db"
    db_file.write_bytes(b"sqlite")
    queries_file = tmp_path / "q.json"
    queries_file.write_text(json.dumps(["q1", "q2", "q3", "q4", "q5"]), encoding="utf-8")

    fake_cm = _FakeContextManager({})
    cfg = _FakeConfig(genome=_FakeGenomeCfg(path=str(db_file)))
    state = BenchStateStore(state_dir=tmp_path / "state")

    # 1) Reducer hallucinates nonexistent doc IDs -> reducer_fallback=True.
    def hallucinating_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if "packet filter" in body["messages"][0]["content"].lower():
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"selected_ids": ["nonexistent-id"]}'}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Fallback answer"}}]})

    async def _run_fallback():
        client = _mock_client_factory(hallucinating_handler)()
        try:
            slot = ConnectorSlot(provider=ProviderKind.CUSTOM, endpoint_url="http://127.0.0.1:9999/v1/chat/completions", model="m")
            res = await client.reduce_packet(slot, "q1", [{"document_id": "real-1", "source": "s", "content": "c"}])
            assert res.reducer_fallback is True
            assert res.fallback_reason == "hallucinated_document_ids"
            assert res.items[0]["document_id"] == "real-1"
        finally:
            await client.aclose()

    asyncio.run(_run_fallback())

    # 2) Circuit breaker trips after 3 consecutive HTTP 401 errors.
    def auth_fail_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid token"}})

    runner = BenchRunner(
        state_store=state,
        cymatix=fake_cm,
        config=cfg,
        connector_client_factory=_mock_client_factory(auth_fail_handler),
    )
    app = _build_launcher_test_app(tmp_path, runner)
    action = {"X-Cymatix-Action": "1"}

    with _local_client(app) as client:
        client.post("/api/bench/run-baseline", headers=action, json={"queries_path": str(queries_file)})
        _wait_until_idle(client)
        slot_p = {
            "auth_mode": "api_key",
            "provider": "custom",
            "endpoint_url": "http://127.0.0.1:9999/v1/chat/completions",
            "model": "m",
            "credential": "bad-key",
        }
        r_cfg = client.post(
            "/api/bench/configure",
            headers=action,
            json={"config": {"reducer_slot": slot_p, "responder_slot": slot_p, "verify_before_save": False}},
        )
        assert r_cfg.json()["saved"] is True
        client.post("/api/bench/run-connected", headers=action, json={"queries_path": str(queries_file)})
        st = _wait_until_idle(client)
        assert st["last_connected"]["circuit_breaker_tripped"] is True
        assert st["last_connected"]["queries_completed"] == 3
        assert st["last_connected"]["errors"] == 3


def test_cli_bench_subcommand_registered(capsys):
    assert "bench" in BUILTIN_COMMANDS
    with pytest.raises(SystemExit) as exc:
        cli_main(["bench", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "EnterpriseRAG-Bench" in out


def test_github_benchmark_suites_catalog_and_suite_id_routing(tmp_path: Path):
    from cymatix_context.bench.catalog import list_benchmark_suites, resolve_suite

    suites = list_benchmark_suites()
    ids = {s["id"] for s in suites}
    for expected in (
        "enterpriserag_10k",
        "enterpriserag_50k",
        "enterpriserag_full",
        "beir_scifact",
        "beir_fiqa",
        "beir_nfcorpus",
        "beir_arguana",
        "beir_trec_covid",
        "repobench",
        "coderag",
        "builtin_smoke",
    ):
        assert expected in ids
    assert resolve_suite("builtin_smoke") == ("", "")
    assert resolve_suite("nonexistent_suite") is None

    db_file = tmp_path / "suite.genome.db"
    db_file.write_bytes(b"sqlite")
    runner = BenchRunner(
        state_store=BenchStateStore(state_dir=tmp_path / "st"),
        cymatix=_FakeContextManager({}),
        config=_FakeConfig(genome=_FakeGenomeCfg(path=str(db_file))),
    )
    app = _build_launcher_test_app(tmp_path, runner)
    action = {"X-Cymatix-Action": "1"}

    with _local_client(app) as client:
        html = client.get("/?embedded=1").text
        assert 'id="bench-suite"' in html
        assert 'data-action="bench-tab-toggle"' in html

        st = client.get("/api/bench/status").json()
        assert len(st["suites"]) >= 11

        bad = client.post("/api/bench/run-baseline", headers=action, json={"suite_id": "unknown_suite"})
        assert bad.status_code == 400

        ok = client.post("/api/bench/run-baseline", headers=action, json={"suite_id": "builtin_smoke", "max_queries": 2})
        assert ok.status_code == 200
        done = _wait_until_idle(client)
        assert done["baseline_ready"] is True
        assert done["baseline"]["queries_completed"] == 2


# ── Access guard: loopback peer AND loopback Host ────────────────────────

_SLOT = {"provider": "custom", "endpoint_url": "http://127.0.0.1:9999/v1/chat/completions", "model": "m"}
_BENCH_ROUTES = [
    ("GET", "status", None),
    ("GET", "events", None),
    ("POST", "run-baseline", {}),
    ("POST", "verify-connector", {"slot": _SLOT}),
    ("POST", "configure", {"config": {"reducer_slot": _SLOT, "responder_slot": _SLOT}}),
    ("POST", "run-connected", {}),
    ("POST", "cancel", {}),
]
_ACTION = {"X-Cymatix-Action": "1"}


def _stub_runner() -> MagicMock:
    """Records calls; its event stream ends, so no request can hang."""
    async def _events():
        yield "data: {}\n\n"

    runner = MagicMock(spec=BenchRunner)
    runner.subscribe.side_effect = _events
    for name in ("status", "start_baseline", "configure", "start_connected", "cancel"):
        getattr(runner, name).return_value = {"ok": True}
    runner.verify_connector.return_value = SimpleNamespace(model_dump=lambda: {"ok": True})
    return runner


# The Host header is the caller's claim; the peer address is not. A remote
# client of a non-loopback --host can send "Host: localhost".
@pytest.mark.parametrize("peer", ["192.168.1.50", "::ffff:192.168.1.50", "fe80::1", "testclient", ""])
@pytest.mark.parametrize("method,route,body", _BENCH_ROUTES)
def test_remote_peer_with_loopback_host_is_refused(tmp_path, peer, method, route, body):
    runner = _stub_runner()
    with _local_client(_build_launcher_test_app(tmp_path, runner), peer=peer) as client:
        runner.reset_mock()
        r = client.request(method, f"/api/bench/{route}", headers={"Host": "localhost", **_ACTION}, json=body)
        assert r.status_code == 403
        assert r.json() == {"error": "non-loopback client"}
        assert runner.method_calls == []


@pytest.mark.parametrize("host", ["", "testserver", "evil.example"])
@pytest.mark.parametrize("method,route,body", _BENCH_ROUTES)
def test_local_peer_without_loopback_host_is_refused(tmp_path, host, method, route, body):
    runner = _stub_runner()
    with _local_client(_build_launcher_test_app(tmp_path, runner)) as client:
        runner.reset_mock()
        r = client.request(method, f"/api/bench/{route}", headers={"Host": host, **_ACTION}, json=body)
        assert r.status_code == 403
        assert r.json() == {"error": "non-loopback host"}
        assert runner.method_calls == []


@pytest.mark.parametrize("peer,host", [
    ("127.0.0.1", "127.0.0.1:8090"),
    ("127.0.0.1", "localhost"),
    ("::1", "[::1]:8090"),
    ("::ffff:127.0.0.1", "localhost"),
])
@pytest.mark.parametrize("method,route,body", _BENCH_ROUTES)
def test_local_requests_are_served(tmp_path, peer, host, method, route, body):
    with _local_client(_build_launcher_test_app(tmp_path, _stub_runner()), peer=peer) as client:
        r = client.request(method, f"/api/bench/{route}", headers={"Host": host, **_ACTION}, json=body)
        assert r.status_code == 200


@pytest.mark.parametrize("route,body", [(r, b) for m, r, b in _BENCH_ROUTES if m == "POST"])
def test_local_post_still_needs_the_action_header(tmp_path, route, body):
    runner = _stub_runner()
    with _local_client(_build_launcher_test_app(tmp_path, runner)) as client:
        runner.reset_mock()
        r = client.post(f"/api/bench/{route}", json=body)
        assert r.status_code == 403
        assert "X-Cymatix-Action" in r.json()["error"]
        assert runner.method_calls == []


def test_launcher_token_does_not_replace_the_peer_check(tmp_path):
    auth = {"Authorization": "Bearer s3cret"}
    app = _build_launcher_test_app(tmp_path, _stub_runner(), token="s3cret")
    with _local_client(app, peer="192.168.1.50") as remote:
        assert remote.get("/api/bench/status").status_code == 401
        assert remote.get("/api/bench/status", headers=auth).status_code == 403
    with _local_client(app) as local:
        assert local.get("/api/bench/status").status_code == 401
        assert local.get("/api/bench/status", headers=auth).status_code == 200
