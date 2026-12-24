"""A query that finds nothing reports no scores, whatever ran before it.

``query_docs`` leaves early for a query with no usable terms or no matches.
It used to leave without publishing, so the reader found the maps of the
previous query on the same thread and reported them as this query's.
"""

from __future__ import annotations

import json

import pytest

from cymatix_context.config import RetrievalConfig
from cymatix_context.context_manager import CymatixContextManager
from cymatix_context.exceptions import PromoterMismatch
from cymatix_context.plugins.api import QueryScope
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.request_scoped import own_last
from cymatix_context.shard_schema import (
    init_main_db, open_main_db, register_shard, upsert_fingerprint,
)
from cymatix_context.sharding import ShardedGenomeAdapter
from tests.conftest import make_client, make_cymatix_config, make_gene

FOUND = "zanzibar ferry"
NO_TERMS = "the and of"
NO_MATCH = "qwertyuiop asdfghjkl"
EMPTY = {
    "last_query_scores": {}, "last_tier_contributions": {}, "last_pool_total": None,
    "last_ranked_ids": [], "last_fused_scores": {}, "last_rerank_additive": {},
}


def _fill(store):
    for i in range(4):
        store.upsert_gene(make_gene(
            f"The zanzibar ferry leaves pier {i} at noon. " * 5,
            domains=["zanzibar", "ferry"], gene_id=f"g{i:014d}",
        ), apply_gate=False)


@pytest.fixture
def store():
    s = KnowledgeStore(path=":memory:")
    _fill(s)
    assert s.query_docs(["zanzibar"], ["ferry"], query_text=FOUND)
    assert own_last(s, "last_query_scores") and own_last(s, "last_pool_total")
    yield s
    s.close()


def _published(store):
    return {name: own_last(store, name) for name in EMPTY}


@pytest.mark.parametrize("terms", [[], ["qwertyuiop"]], ids=["no-terms", "no-match"])
def test_store_publishes_nothing_when_no_document_matches(store, terms):
    with pytest.raises(PromoterMismatch):
        store.query_docs(terms, [])
    assert _published(store) == EMPTY


@pytest.mark.parametrize("scope", [
    QueryScope(allow_unattributed=False, deny_all=True),
    QueryScope(org_id="nobody", allow_unattributed=False),
], ids=["deny-all", "scope-allows-no-hit"])
def test_store_publishes_nothing_when_the_scope_leaves_nothing(store, scope):
    assert store.query_docs(["zanzibar"], [], query_scope=scope) == []
    assert _published(store) == EMPTY


def test_store_publishes_nothing_when_the_search_fails(store, monkeypatch):
    def broken():
        raise RuntimeError("disk gone")

    monkeypatch.setattr(store, "_refresh_snapshot", broken)
    with pytest.raises(RuntimeError):
        store.query_docs(["zanzibar"], [])
    assert _published(store) == EMPTY


@pytest.fixture
def manager():
    m = CymatixContextManager(make_cymatix_config())
    _fill(m.genome)
    yield m
    m.genome.close()


@pytest.mark.parametrize("query", [NO_TERMS, NO_MATCH])
def test_build_context_reports_no_scores(manager, query):
    assert manager.build_context(FOUND, read_only=True).retrieval_scores
    window = manager.build_context(query, read_only=True)
    assert window.retrieval_scores == {}
    assert window.tier_contributions == {}


# ── sharded store ─────────────────────────────────────────────────────


@pytest.fixture
def sharded(tmp_path):
    main = open_main_db(str(tmp_path / "main.db"))
    init_main_db(main)
    for name in ("a", "b"):
        path = str(tmp_path / f"{name}.db")
        shard = KnowledgeStore(path)
        gid = shard.upsert_gene(make_gene(
            f"The zanzibar ferry leaves from pier {name}.",
            domains=["zanzibar", "ferry"], gene_id=f"shard-{name}",
        ), apply_gate=False)
        shard.close()
        register_shard(main, name, "reference", path, gene_count=1)
        upsert_fingerprint(
            main, gene_id=gid, shard_name=name, source_id=f"/{name}.md",
            domains_json=json.dumps(["zanzibar", "ferry"]), entities_json="[]",
            key_values_json="[]")
    main.commit()
    main.close()
    adapter = ShardedGenomeAdapter(str(tmp_path / "main.db"))
    assert adapter.query_docs(["zanzibar"], ["ferry"])
    assert own_last(adapter, "last_query_scores")
    yield adapter
    adapter.close()


def _maps(obj):
    return own_last(obj, "last_query_scores"), own_last(obj, "last_tier_contributions")


@pytest.mark.parametrize("terms", [[], ["qwertyuiop"]], ids=["no-terms", "no-match"])
def test_sharded_store_publishes_nothing_when_no_document_matches(sharded, terms):
    assert sharded.query_docs(terms, []) == []
    assert _maps(sharded) == _maps(sharded._router) == ({}, {})


def test_sharded_store_publishes_nothing_when_the_search_fails(sharded, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(sharded._router, "_route_probe", broken)
    with pytest.raises(RuntimeError):
        sharded.query_docs(["zanzibar"], [])
    assert _maps(sharded) == _maps(sharded._router) == ({}, {})


# ── endpoints ─────────────────────────────────────────────────────────


@pytest.fixture
def client():
    with make_client(make_cymatix_config(retrieval=RetrievalConfig())) as c:
        _fill(c.app.state.cymatix.genome)
        yield c


def _without_timing(value):
    if isinstance(value, dict):
        return {k: _without_timing(v) for k, v in value.items()
                if k not in ("packet_id", "latency_ms", "plr_confidence")}
    return [_without_timing(v) for v in value] if isinstance(value, list) else value


@pytest.mark.parametrize("path", ["/context", "/context/packet", "/fingerprint"])
@pytest.mark.parametrize("query", [NO_TERMS, NO_MATCH])
def test_answer_does_not_depend_on_the_previous_question(client, path, query):
    def ask(text):
        r = client.post(path, json={
            "query": text, "verbose": True, "clean": True, "ignore_delivered": True})
        assert r.status_code == 200, r.text
        return _without_timing(r.json())

    first = ask(query)
    ask(FOUND)
    assert ask(query) == first


@pytest.mark.parametrize("path", ["/fingerprint", "/debug/preview"])
def test_refiners_get_no_leftover_scores(client, monkeypatch, path):
    """These two only show scores per document, so look at the map they work on."""
    cymatix = client.app.state.cymatix
    seen = []
    real = cymatix._apply_candidate_refiners

    def spy(*args, **kwargs):
        seen.append(dict(kwargs["query_scores"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(cymatix, "_apply_candidate_refiners", spy)
    for query in (FOUND, NO_TERMS):
        r = (client.post(path, json={"query": query}) if path == "/fingerprint"
             else client.get(path, params={"query": query}))
        assert r.status_code == 200, r.text
    assert seen[0] and seen[1] == {}
