"""The "superseded" miss follows the party rule.

When a newer document says it replaces the best hit, ``/context`` answers with a
miss that names the newer document's source. That lookup did not ask who owns
the newer document, so it could name another party's file.
"""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.plugins.api import Principal
from cymatix_context.retrieval.freshness import check_superseded
from cymatix_context.server import create_app
from cymatix_context.shard_schema import init_main_db, open_main_db
from cymatix_context.sharding import ShardedGenomeAdapter

from tests.conftest import make_client, make_cymatix_config, make_gene

OLD = SimpleNamespace(gene_id="old")
QUERY = "zebra quota"
# Long enough that the answer's health does not end the verdict early.
OLD_TEXT = "\n".join(f"zebra quota rule {n}: the limit is ninety for group {n}." for n in range(80))


@pytest.fixture(autouse=True)
def _pin_device(monkeypatch):
    for key in ("CYMATIX_PARTY", "CYMATIX_PARTY_ID", "CYMATIX_ORG", "CYMATIX_USER", "CYMATIX_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")


def _source(name):
    # A URL, so no file on disk decides the verdict.
    return f"https://example.com/{name}"


def _add(store, gene_id, content, *, owner=None, supersedes=None):
    gene = make_gene(content, domains=content.split()[:2], gene_id=gene_id)
    gene.source_id = _source(gene_id)
    gene.supersedes = supersedes
    store.upsert_doc(gene, apply_gate=False)
    if owner is not None:
        store.conn.execute(
            "INSERT OR IGNORE INTO parties(party_id, display_name, created_at) VALUES (?, ?, 1)", (owner, owner))
        store.conn.execute(
            "INSERT INTO gene_attribution(gene_id, party_id, authored_at) VALUES (?, ?, 1)", (gene_id, owner))
    store.conn.commit()


def _seed(store, *successor_owners):
    """An unowned document and, in this order, one replacement per owner."""
    _add(store, "old", OLD_TEXT)
    for owner in successor_owners:
        _add(store, f"new-{owner}", f"walrus ledger of {owner}", owner=owner, supersedes="old")


# ── the lookup ────────────────────────────────────────────────────────


@pytest.mark.parametrize("owners, party, want", [
    (["bob"], "alice", None),
    (["bob"], "bob", "new-bob"),
    ([None], "alice", "new-None"),
    (["bob", "alice"], "alice", "new-alice"),
    (["bob", None], "alice", "new-None"),
    (["bob", "alice"], None, "new-bob"),
])
def test_lookup_names_the_first_visible_successor(owners, party, want):
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store, *owners)
        assert check_superseded(store, OLD, party_id=party) == (want and _source(want))


def test_lookup_in_a_store_without_owners():
    """An old store without the table: nothing belongs to anyone."""
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store, None)
        store.conn.execute("DROP TABLE gene_attribution")
        store.conn.commit()
        assert check_superseded(store, OLD, party_id="alice") == _source("new-None")


@pytest.mark.parametrize("party", [None, "alice"])
def test_lookup_in_a_sharded_store_finds_nothing(tmp_path, party):
    """The router's database holds no documents, so there is nothing to name."""
    path = str(tmp_path / "main.db")
    with closing(open_main_db(path)) as main:
        init_main_db(main)
    with closing(ShardedGenomeAdapter(path)) as store:
        assert check_superseded(store, OLD, party_id=party) is None


# ── the route ─────────────────────────────────────────────────────────


def _ask(client, **body):
    resp = client.post("/context", json={"query": QUERY, **body})
    assert resp.status_code == 200, resp.text
    entry = resp.json()[0]
    assert "zebra quota rule" in resp.text
    block = entry.get("miss") or entry.get("know")
    assert block, entry
    return block.get("reason"), block.get("refresh_targets"), resp.text


def _assert_names(answer, name):
    reason, targets, _text = answer
    assert (reason, targets) == ("superseded", [_source(name)])


def _assert_hidden(answer, name):
    reason, _targets, text = answer
    assert reason != "superseded"
    assert _source(name) not in text


def test_context_does_not_name_another_partys_document():
    with make_client() as client:
        _seed(client.app.state.cymatix.genome, "bob")
        _assert_hidden(_ask(client, party_id="alice"), "new-bob")
        _assert_hidden(_ask(client), "new-bob")
        _assert_names(_ask(client, party_id="bob"), "new-bob")


def test_context_names_a_visible_successor_behind_a_hidden_one():
    with make_client() as client:
        _seed(client.app.state.cymatix.genome, "bob", "alice")
        _assert_names(_ask(client, party_id="alice"), "new-alice")


def test_context_names_an_unowned_successor():
    with make_client() as client:
        _seed(client.app.state.cymatix.genome, None)
        _assert_names(_ask(client, party_id="alice"), "new-None")


class _AliceSignsIn:
    name = "alice-signs-in"
    version = "1.0.0"
    requires_core = ">=0.12.0"

    def authenticate(self, request):
        return Principal(subject="someone", org_id="org-a", party_id="alice", auth_method="bearer")


def test_verified_party_beats_the_body():
    app = create_app(make_cymatix_config(), plugins=[_AliceSignsIn()])
    with TestClient(app) as client:
        _seed(app.state.cymatix.genome, "bob")
        _assert_hidden(_ask(client, party_id="bob"), "new-bob")
