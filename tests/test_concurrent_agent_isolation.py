"""Concurrent same-device agent isolation tests for /context.

Verifies:
1. Two agents on the same IP omitting ``session_id`` do NOT share a synthetic
   IP-bucketed delivery working set (no cross-agent elision) and do NOT drift
   shared TCM state.
2. Two agents passing distinct ``session_id``s get independent per-session
   delivery elision and independent per-session TCM state.
3. ``clean=True`` with a ``session_id`` resets only that session's TCM state,
   leaving other concurrent agents' TCM state untouched.
"""
from __future__ import annotations

from tests.conftest import make_client, make_gene


def _seed_store(client):
    mgr = client.app.state.cymatix
    mgr.genome.upsert_doc(
        make_gene(
            gene_id="g_iso_1",
            content="The quantum flux capacitor calibrates at 88 megahertz in sector seven.",
            domains=["quantum", "capacitor", "calibration"],
        )
    )
    mgr.genome.upsert_doc(
        make_gene(
            gene_id="g_iso_2",
            content="Backup thermal shields engage automatically when flux exceeds threshold.",
            domains=["thermal", "shields", "flux"],
        )
    )
    return mgr


def _body_text(resp_json) -> str:
    if isinstance(resp_json, list):
        return "\n".join(str(item.get("content", "")) for item in resp_json)
    return str(resp_json.get("expressed_context", ""))


def test_sessionless_same_ip_agents_do_not_elide_each_other():
    client = make_client()
    mgr = _seed_store(client)

    r1 = client.post("/context", json={"query": "quantum flux capacitor calibration"})
    r2 = client.post("/context", json={"query": "quantum flux capacitor calibration"})
    assert r1.status_code == 200
    assert r2.status_code == 200

    assert "88 megahertz" in _body_text(r1.json())
    # Second anonymous caller on the same IP must still receive full content
    # (not an elided pointer stub from the first caller).
    assert "88 megahertz" in _body_text(r2.json())
    # Sessionless calls must not create TCM session entries.
    assert len(mgr._tcm_sessions) == 0


def test_distinct_session_ids_isolate_elision_and_tcm():
    client = make_client()
    mgr = _seed_store(client)

    # Agent A Turn 1: receives full document and creates its own TCM context.
    a1 = client.post("/context", json={
        "query": "quantum flux capacitor calibration",
        "session_id": "agent-a",
    })
    assert a1.status_code == 200
    assert "88 megahertz" in _body_text(a1.json())
    assert "agent-a" in mgr._tcm_sessions

    # Agent B Turn 1 (same device, same query): must NOT be elided by Agent A.
    b1 = client.post("/context", json={
        "query": "quantum flux capacitor calibration",
        "session_id": "agent-b",
    })
    assert b1.status_code == 200
    assert "88 megahertz" in _body_text(b1.json())
    assert "agent-b" in mgr._tcm_sessions

    # Agent A Turn 2: own session elides the already-delivered document.
    a2 = client.post("/context", json={
        "query": "quantum flux capacitor calibration",
        "session_id": "agent-a",
    })
    assert a2.status_code == 200
    assert "88 megahertz" not in _body_text(a2.json())


def test_clean_with_session_id_only_resets_that_session():
    client = make_client()
    mgr = _seed_store(client)

    client.post("/context", json={"query": "quantum flux capacitor", "session_id": "agent-a"})
    client.post("/context", json={"query": "thermal shields flux", "session_id": "agent-b"})
    assert {"agent-a", "agent-b"} <= set(mgr._tcm_sessions.keys())

    # Agent A calls clean=True with its own session_id -> Agent B's TCM survives.
    b_ctx_before = mgr._tcm_sessions["agent-b"]
    mgr.reset_session_state(session_id="agent-a")
    assert "agent-a" not in mgr._tcm_sessions
    assert mgr._tcm_sessions.get("agent-b") is b_ctx_before
