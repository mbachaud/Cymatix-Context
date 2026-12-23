"""Linked documents follow the same party rule as the search tiers.

``query_docs(party_id=P)`` keeps documents that belong to P or to nobody. The
tiers applied that rule, but the steps that add a hit's linked documents
afterwards did not: a shared document linking to another party's document
returned that document too. One case per way of adding a linked document.
"""

from __future__ import annotations

import time

import pytest

from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.schemas import NLRelation, StructuralRelation, TypedCoActivation

from tests.conftest import make_gene

SHARED = "shared-doc"
LINKED = "linked-doc"
OTHER = "other-doc"  # keeps a party-b document in the store in every case


def _relate(store, relation):
    store.conn.execute(
        "INSERT OR REPLACE INTO gene_relations"
        "(gene_id_a, gene_id_b, relation, confidence, updated_at) VALUES (?, ?, ?, 1.0, ?)",
        (SHARED, LINKED, int(relation), time.time()),
    )


def _untyped(store, shared):
    shared.epigenetics.co_activated_with = [LINKED]


def _typed(store, shared):
    shared.epigenetics.typed_co_activated = [
        TypedCoActivation(gene_id=LINKED, relation=NLRelation.ENTAILMENT, confidence=0.9)
    ]


def _entity_graph(store, shared):
    store._entity_graph_retrieval_enabled = True
    store.conn.executemany(
        "INSERT OR REPLACE INTO entity_graph(entity, gene_id) VALUES (?, ?)",
        [(e, g) for e in ("entone", "enttwo") for g in (SHARED, LINKED)],
    )


def _symbol_ref(store, shared):
    _relate(store, StructuralRelation.SYMBOL_REF)


def _successor(store, shared):
    """Tier 5.5 (``[retrieval] sr_enabled``) adds graph neighbours to the pool."""
    store._sr_enabled = True
    store._bm25_shortlist_enabled = False
    store.store_harmonic_weights([(SHARED, LINKED, 1.0)])


LINKS = {
    "co_activated_with": _untyped,
    "typed_co_activated": _typed,
    "entity_graph": _entity_graph,
    "symbol_ref": _symbol_ref,
    "successor_representation": _successor,
}


def _own(store, gene_id, party):
    store.conn.execute(
        "INSERT OR IGNORE INTO parties(party_id, display_name, created_at) VALUES (?, ?, ?)",
        (party, party, time.time()),
    )
    store.conn.execute(
        "INSERT OR REPLACE INTO gene_attribution(gene_id, party_id, authored_at) VALUES (?, ?, ?)",
        (gene_id, party, time.time()),
    )


@pytest.fixture(params=sorted(LINKS))
def build(request, tmp_path):
    stores = []

    def _build(linked_owner=None, shared_owner=None):
        store = KnowledgeStore(str(tmp_path / "links.db"))
        stores.append(store)
        shared = make_gene("zzgizmo overview", domains=["zzgizmo"], gene_id=SHARED)
        for gene in (
            make_gene("private salary table", domains=["payroll"], gene_id=LINKED),
            make_gene("unrelated memo", domains=["memo"], gene_id=OTHER),
        ):
            store.upsert_gene(gene, apply_gate=False)
        LINKS[request.param](store, shared)
        store.upsert_gene(shared, apply_gate=False)
        # upsert may rewrite a document's own graph rows: link again after it.
        LINKS[request.param](store, shared)
        _own(store, OTHER, "party-b")
        if linked_owner:
            _own(store, LINKED, linked_owner)
        if shared_owner:
            _own(store, SHARED, shared_owner)
        store.conn.commit()
        return store

    yield _build
    for store in stores:
        store.close()


def _ids(store, party):
    docs = store.query_docs(
        ["zzgizmo"], [], max_genes=12, party_id=party, read_only=True)
    return [d.gene_id for d in docs]


@pytest.mark.parametrize("party", ["stranger", "a-stranger"])
def test_other_partys_linked_doc_is_not_returned(build, party):
    store = build(linked_owner="party-b")
    assert _ids(store, party) == [SHARED]
    assert LINKED not in store.last_query_scores


def test_own_document_does_not_open_other_partys_linked_doc(build):
    store = build(linked_owner="party-b", shared_owner="party-a")
    assert _ids(store, "party-a") == [SHARED]


def test_owner_still_gets_its_linked_doc(build):
    store = build(linked_owner="party-b")
    assert _ids(store, "party-b") == [SHARED, LINKED]


def test_unowned_linked_doc_still_comes_back(build):
    store = build()
    assert _ids(store, "stranger") == [SHARED, LINKED]


def test_no_party_returns_every_linked_doc(build):
    store = build(linked_owner="party-b")
    assert _ids(store, None) == [SHARED, LINKED]


def test_no_party_runs_no_attribution_sql(build):
    """Without a party the added check must cost nothing."""
    store = build(linked_owner="party-b")
    statements: list[str] = []
    store.read_conn.set_trace_callback(statements.append)
    try:
        assert LINKED in _ids(store, None)
    finally:
        store.read_conn.set_trace_callback(None)
    assert statements
    assert not [s for s in statements if "gene_attribution" in s]


def test_parent_aggregate_follows_party_rule(tmp_path, monkeypatch):
    """``CYMATIX_LAYERED_FINGERPRINTS=1`` adds a file's parent document."""
    monkeypatch.setenv("CYMATIX_LAYERED_FINGERPRINTS", "1")
    store = KnowledgeStore(str(tmp_path / "parent.db"))
    try:
        store._bm25_shortlist_enabled = False
        for gid in ("child-1", "child-2"):
            store.upsert_gene(
                make_gene(f"zzgizmo {gid}", domains=["zzgizmo"], gene_id=gid), apply_gate=False)
        store.upsert_gene(
            make_gene("whole file", domains=["file"], gene_id="parent"), apply_gate=False)
        store.store_relations_batch(
            [(c, "parent", int(StructuralRelation.CHUNK_OF), 1.0) for c in ("child-1", "child-2")])
        _own(store, "parent", "party-b")
        store.conn.commit()
        # The parent scores in the published map even where fusion drops it.
        assert sorted(_ids(store, "stranger")) == ["child-1", "child-2"]
        assert "parent" not in store.last_tier_contributions
        _ids(store, "party-b")
        assert "parent" in store.last_tier_contributions
    finally:
        store.close()
