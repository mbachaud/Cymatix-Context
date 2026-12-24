"""Packets, refresh plans, the retrieval preview and chat follow the party rule.

A caller gets documents that belong to its party or to nobody. ``/context`` and
``/fingerprint`` passed the caller's party to retrieval; ``/context/packet``,
``/context/refresh-plan``, ``/context`` with ``response_mode: "packet"`` and
``/debug/preview`` did not, so they returned other parties' documents. The chat
proxy did so only for a verified caller with a party.
"""

from __future__ import annotations

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from cymatix_context.config import BudgetConfig, SessionConfig
from cymatix_context.context_packet import build_context_packet, get_refresh_targets
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.plugins.api import Principal
from cymatix_context.server import create_app, helpers, routes_context

from tests.conftest import make_client, make_cymatix_config, make_gene

QUERY = "zanzibar ferry"
NOW = 50_000.0
OWNERS = {"alice-doc": "alice", "bob-doc": "bob", "free-doc": None, "device-doc": "testhost"}


@pytest.fixture(autouse=True)
def _pin_device(monkeypatch):
    for key in ("CYMATIX_PARTY", "CYMATIX_PARTY_ID", "CYMATIX_ORG", "CYMATIX_USER", "CYMATIX_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")


def _add(store, gene_id, owner, *, content=None, domains=("zanzibar", "ferry"), source=None, position=0):
    """An old, hot config document, so an ``edit`` always wants it reread."""
    gene = make_gene(content or f"zanzibar ferry notes of {gene_id}", domains=list(domains), gene_id=gene_id)
    gene.source_id = source or f"/repo/{gene_id}.toml"
    gene.source_kind = "config"
    gene.volatility_class = "hot"
    gene.last_verified_at = NOW - 9_000.0
    gene.promoter.sequence_index = position
    store.upsert_gene(gene, apply_gate=False)
    if owner is not None:
        store.conn.execute(
            "INSERT OR IGNORE INTO parties(party_id, display_name, created_at) VALUES (?, ?, 1)", (owner, owner))
        store.conn.execute(
            "INSERT INTO gene_attribution(gene_id, party_id, authored_at) VALUES (?, ?, 1)", (gene_id, owner))
    store.conn.commit()


def _seed(store):
    for gene_id, owner in OWNERS.items():
        _add(store, gene_id, owner)


def _items(packet):
    """Primary documents of a packet object or a JSON packet."""
    if isinstance(packet, dict):
        return {i["gene_id"] for i in packet["verified"] + packet["stale_risk"]}
    return {i.gene_id for i in packet.verified + packet.stale_risk}


def _sources(targets):
    ids = [t["source_id"] if isinstance(t, dict) else t.source_id for t in targets]
    return {s.removeprefix("/repo/").removesuffix(".toml") for s in ids}


# ── the builder ───────────────────────────────────────────────────────


def test_packet_items_are_the_partys_own_or_unowned():
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store)
        packet = build_context_packet(QUERY, genome=store, now_ts=NOW, party_id="alice")
        assert _items(packet) == {"alice-doc", "free-doc"}


def test_refresh_targets_are_the_partys_own_or_unowned():
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store)
        targets = get_refresh_targets(QUERY, genome=store, now_ts=NOW, party_id="alice")
        assert _sources(targets) == {"alice-doc", "free-doc"}


def test_companions_are_the_partys_own_or_unowned():
    """Companions share a hit's source but match no query term themselves."""
    with closing(KnowledgeStore(":memory:")) as store:
        _add(store, "hit", None, source="/repo/manual.toml")
        for position, (gene_id, owner) in enumerate(
            {"alice-page": "alice", "bob-page": "bob", "free-page": None}.items(), 1,
        ):
            _add(store, gene_id, owner, content=f"harbour appendix {gene_id}", domains=("harbour",),
                 source="/repo/manual.toml", position=position)
        packet = build_context_packet(
            QUERY, genome=store, now_ts=NOW, party_id="alice", task_type="edit",
            budget_config=BudgetConfig(full_text_delivery=True, expression_tokens=25000),
        )
        assert _items(packet) == {"hit"}
        assert {c.gene_id for c in packet.companions} == {"alice-page", "free-page"}
        # One target for the hit and one for each companion delivered.
        assert len(packet.refresh_targets) == 3


def test_no_party_means_no_filter():
    """In-process callers (the library, the CLI) name no party."""
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store)
        assert _items(build_context_packet(QUERY, genome=store, now_ts=NOW)) == set(OWNERS)


def test_a_store_that_cannot_filter_is_not_asked_without_the_party():
    class OldStore:
        def query_docs(self, domains, entities, max_genes=8, read_only=False):
            return [make_gene("someone else's document", gene_id="bob-doc")]

    assert _items(build_context_packet(QUERY, genome=OldStore(), now_ts=NOW)) == {"bob-doc"}
    with pytest.raises(TypeError):
        build_context_packet(QUERY, genome=OldStore(), now_ts=NOW, party_id="alice")


# ── the routes ────────────────────────────────────────────────────────


def _packet_route(client, **extra):
    resp = client.post("/context/packet", json={"query": QUERY, **extra})
    assert resp.status_code == 200, resp.text
    return _items(resp.json())


def _packet_mode(client, **extra):
    resp = client.post("/context", json={"query": QUERY, "response_mode": "packet", **extra})
    assert resp.status_code == 200, resp.text
    return _items(resp.json())


def _refresh_plan(client, **extra):
    resp = client.post("/context/refresh-plan", json={"query": QUERY, **extra})
    assert resp.status_code == 200, resp.text
    return _sources(resp.json()["refresh_targets"])


def _preview(client, **extra):
    resp = client.get("/debug/preview", params={"query": QUERY, **extra})
    assert resp.status_code == 200, resp.text
    return {c["gene_id"] for c in resp.json()["candidates"]}


def _forwarded(client, messages, **extra):
    """The body the chat proxy would send upstream."""
    sent = []

    async def _capture(body, *_args, **_kwargs):
        sent.append(body)
        return {"choices": []}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(routes_context, "_forward_and_replicate", _capture)
        mp.setattr(routes_context, "_forward_raw", _capture)
        resp = client.post("/v1/chat/completions", json={"model": "m", "messages": messages, **extra})
    assert resp.status_code == 200, resp.text
    return sent[0]


def _chat(client, **extra):
    body = _forwarded(client, [{"role": "user", "content": QUERY}], **extra)
    prompt = "\n".join(m["content"] for m in body["messages"])
    return {gene_id for gene_id in OWNERS if f"notes of {gene_id}" in prompt}


@pytest.fixture(
    params=[_packet_route, _packet_mode, _refresh_plan, _preview, _chat],
    ids=["packet", "packet-mode", "refresh-plan", "preview", "chat"],
)
def ask(request):
    return request.param


def test_route_uses_the_party_in_the_body(ask):
    with make_client() as client:
        _seed(client.app.state.cymatix.genome)
        assert ask(client, party_id=" Alice ") == {"alice-doc", "free-doc"}
        assert ask(client, party_id="bob") == {"bob-doc", "free-doc"}


def test_route_without_a_party_is_the_anonymous_party(ask):
    with make_client() as client:
        _seed(client.app.state.cymatix.genome)
        assert ask(client) == {"device-doc", "free-doc"}


def test_route_uses_the_configured_default_party(ask):
    with make_client(make_cymatix_config(session=SessionConfig(default_party_id="bob"))) as client:
        _seed(client.app.state.cymatix.genome)
        assert ask(client) == {"bob-doc", "free-doc"}


@pytest.mark.parametrize("role", ["user", "system"])
def test_chat_does_not_forward_the_party(role):
    """It names a party of this store, which is no business of the upstream model."""
    with make_client() as client:
        body = _forwarded(client, [{"role": role, "content": QUERY}], party_id="alice", temperature=0.5)
        assert "party_id" not in body
        assert body["temperature"] == 0.5


# ── which party a request acts as ─────────────────────────────────────


def _principal(party_id=None, auth_method="bearer"):
    return Principal(subject="someone", org_id="org-a", party_id=party_id, auth_method=auth_method)


@pytest.mark.parametrize("principal, body, expected", [
    (_principal("Alice"), {"party_id": "bob"}, "alice"),
    (_principal(), {"party_id": "Bob"}, "bob"),
    (_principal(), {}, "default"),
    (_principal("alice", auth_method="anonymous"), {"party_id": "bob"}, "bob"),
    (None, {"party_id": "bob"}, "bob"),
    (None, {}, "testhost"),
])
def test_party_order(principal, body, expected):
    assert helpers._request_party_id(principal, body, make_cymatix_config()) == expected


class _AliceSignsIn:
    name = "alice-signs-in"
    version = "1.0.0"
    requires_core = ">=0.12.0"

    def authenticate(self, request):
        return _principal("alice")


def test_verified_party_beats_the_body(ask):
    """A verified caller cannot ask as another party."""
    app = create_app(make_cymatix_config(), plugins=[_AliceSignsIn()])
    with TestClient(app) as client:
        _seed(app.state.cymatix.genome)
        assert ask(client, party_id="bob") == {"alice-doc", "free-doc"}
