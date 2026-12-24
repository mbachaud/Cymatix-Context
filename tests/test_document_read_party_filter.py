"""Reading a document by id, and its neighbours, follows the party rule.

``GET /genes/{id}`` (alias ``/documents/{id}``) and ``GET /context/expand`` took
no party, so anyone who knew an id could read another party's document or see
the summaries of the ones linked to it. A document another party owns now
answers exactly like one that does not exist.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.plugins.api import Principal
from cymatix_context.retrieval import expand
from cymatix_context.server import create_app
from cymatix_context.sharding import ShardedGenomeAdapter

from tests.conftest import make_client, make_cymatix_config, make_gene

OWNERS = {"alice-doc": "alice", "bob-doc": "bob", "free-doc": None, "device-doc": "testhost"}


@pytest.fixture(autouse=True)
def _pin_device(monkeypatch):
    for key in ("CYMATIX_PARTY", "CYMATIX_PARTY_ID", "CYMATIX_ORG", "CYMATIX_USER", "CYMATIX_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")


def _add(store, gene_id, owner=None, links=()):
    gene = make_gene(f"notes of {gene_id}", domains=["notes"], gene_id=gene_id)
    gene.epigenetics.co_activated_with = list(links)
    store.upsert_gene(gene, apply_gate=False)
    if owner is not None:
        store.conn.execute(
            "INSERT OR IGNORE INTO parties(party_id, display_name, created_at) VALUES (?, ?, 1)", (owner, owner))
        store.conn.execute(
            "INSERT INTO gene_attribution(gene_id, party_id, authored_at) VALUES (?, ?, 1)", (gene_id, owner))
    store.conn.commit()


def _link(store, a, b, weight=0.5):
    store.conn.execute(
        "INSERT INTO harmonic_links(gene_id_a, gene_id_b, weight, updated_at, source) VALUES (?, ?, ?, 1, 'co_retrieved')",
        (a, b, weight))
    store.conn.commit()


def _seed(store):
    """An unowned hub linked both ways to one document per owner."""
    for gene_id, owner in OWNERS.items():
        _add(store, gene_id, owner)
        _link(store, "hub", gene_id)
        _link(store, gene_id, "hub")
    _add(store, "hub", links=OWNERS)


def _neighbors(result):
    return {n["gene_id"] for n in result["neighbors"]}


# ── the store ─────────────────────────────────────────────────────────


def test_get_doc_hides_only_another_partys_document():
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store)
        assert {g for g in OWNERS if store.get_doc(g, party_id="alice")} == {"alice-doc", "free-doc"}
        assert {g for g in OWNERS if store.get_doc(g)} == set(OWNERS)


def test_sharded_get_doc_finds_the_partys_own_copy():
    """The same content can sit in two shards under two owners."""
    with closing(KnowledgeStore(":memory:")) as one, closing(KnowledgeStore(":memory:")) as two, \
            closing(sqlite3.connect(":memory:")) as main:
        _add(one, "doc", "bob")
        _add(two, "doc", "alice")
        main.row_factory = sqlite3.Row
        main.execute("CREATE TABLE fingerprint_index (gene_id TEXT, shard_name TEXT)")
        main.executemany("INSERT INTO fingerprint_index VALUES ('doc', ?)", [("one",), ("two",)])
        adapter = object.__new__(ShardedGenomeAdapter)
        adapter._router = SimpleNamespace(main_conn=main, _open_shard={"one": one, "two": two}.__getitem__)
        assert adapter.get_doc("doc", party_id="alice") is not None
        assert adapter.get_doc("doc", party_id="bob") is not None
        assert adapter.get_doc("doc", party_id="carol") is None
        assert adapter.get_doc("doc") is not None


# ── expand ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("direction", expand.DIRECTIONS)
def test_expand_lists_the_partys_own_or_unowned(direction):
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store)
        found = expand.expand_neighbors(store, gene_id="hub", direction=direction, k=10, party_id="alice")
        assert _neighbors(found) == {"alice-doc", "free-doc"}
        assert _neighbors(expand.expand_neighbors(store, gene_id="hub", direction=direction, k=10)) == set(OWNERS)


@pytest.mark.parametrize("direction", expand.DIRECTIONS)
def test_expand_from_another_partys_document_is_empty(direction):
    """Which documents bob's is linked to says something about it."""
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store)
        _add(store, "bob-hub", "bob", links=["free-doc"])
        _link(store, "bob-hub", "free-doc")
        _link(store, "free-doc", "bob-hub")

        def ask(party):
            return expand.expand_neighbors(store, gene_id="bob-hub", direction=direction, party_id=party)

        assert _neighbors(ask("bob")) == {"free-doc"}
        assert _neighbors(ask("alice")) == set()


@pytest.mark.parametrize("direction", expand.DIRECTIONS)
def test_hidden_neighbours_do_not_crowd_out_visible_ones(direction):
    """Expand looks at a few links more than it returns; bob's must not use them up."""
    with closing(KnowledgeStore(":memory:")) as store:
        names = [f"bob-{n:02}" for n in range(40)] + ["alice-last"]
        for n, name in enumerate(names):
            _add(store, name, name.split("-")[0])
            _link(store, "hub", name, 0.9 - n * 0.01)
            _link(store, name, "hub", 0.9 - n * 0.01)
        _add(store, "hub", links=names)
        found = expand.expand_neighbors(store, gene_id="hub", direction=direction, k=2, party_id="alice")
        assert _neighbors(found) == {"alice-last"}


# ── the routes ────────────────────────────────────────────────────────


def _expand(client, **params):
    resp = client.get("/context/expand", params={"gene_id": "hub", "k": 10, **params})
    assert resp.status_code == 200, resp.text
    return _neighbors(resp.json())


def _readable(client, route, **params):
    codes = {g: client.get(f"/{route}/{g}", params=params).status_code for g in OWNERS}
    assert set(codes.values()) <= {200, 404}, codes
    return {g for g, code in codes.items() if code == 200}


@pytest.fixture(params=["expand", "genes", "documents"])
def ask(request):
    if request.param == "expand":
        return _expand
    return lambda client, **params: _readable(client, request.param, **params)


def test_route_uses_the_party_in_the_query(ask):
    with make_client() as client:
        _seed(client.app.state.cymatix.genome)
        assert ask(client, party_id=" Alice ") == {"alice-doc", "free-doc"}
        assert ask(client, party_id="bob") == {"bob-doc", "free-doc"}


def test_route_without_a_party_is_the_anonymous_party(ask):
    with make_client() as client:
        _seed(client.app.state.cymatix.genome)
        assert ask(client) == {"device-doc", "free-doc"}


def test_hidden_and_missing_documents_answer_alike():
    with make_client() as client:
        _seed(client.app.state.cymatix.genome)
        hidden = client.get("/genes/bob-doc", params={"party_id": "alice"})
        missing = client.get("/genes/no-doc", params={"party_id": "alice"})
        assert hidden.status_code == missing.status_code == 404
        assert hidden.json() == {"error": missing.json()["error"].replace("no-doc", "bob-doc")}


class _AliceSignsIn:
    name = "alice-signs-in"
    version = "1.0.0"
    requires_core = ">=0.12.0"

    def authenticate(self, request):
        return Principal(subject="someone", org_id="org-a", party_id="alice", auth_method="bearer")


def test_verified_party_beats_the_query(ask):
    """A verified caller cannot read as another party."""
    app = create_app(make_cymatix_config(), plugins=[_AliceSignsIn()])
    with TestClient(app) as client:
        _seed(app.state.cymatix.genome)
        assert ask(client, party_id="bob") == {"alice-doc", "free-doc"}


# ── the MCP tools ─────────────────────────────────────────────────────


@pytest.mark.parametrize("tool", ["cymatix_gene_get", "cymatix_document_get"])
def test_mcp_get_tools_send_the_configured_party(monkeypatch, tool):
    pytest.importorskip("mcp.server.mcpserver")
    from cymatix_context.mcp import mcp_server

    paths = []
    monkeypatch.setattr(mcp_server, "_http", lambda _method, path, body=None: paths.append(path) or {})
    monkeypatch.delenv("CYMATIX_DEVICE")
    getattr(mcp_server, tool)("a b")
    monkeypatch.setenv("CYMATIX_PARTY_ID", " Alice Smith ")
    getattr(mcp_server, tool)("a b")
    assert paths == ["/genes/a%20b", "/genes/a%20b?party_id=alice%20smith"]
