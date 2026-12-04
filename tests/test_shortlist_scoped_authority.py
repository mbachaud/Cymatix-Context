"""Shortlist-scoped authority / access-rate (speed: score only what can rank).

Under ``fusion_mode = "rrf"`` with ``bm25_shortlist_enabled``, the final
ranking is restricted to the BM25 shortlist. Authority and access-rate are
post-fusion additives, so on a large pool almost all of their work lands on
documents the shortlist then drops. The scoped path computes them only for
pool members inside the shortlist. These tests pin that it is exact: the
ranking, final scores, rerank additives and every delivered document's
tier contributions match the unscoped path, and it falls back to the full
pool whenever the shortlist would not filter.
"""
from __future__ import annotations

import pytest

from cymatix_context import knowledge_store as ks_mod
from cymatix_context.knowledge_store import KnowledgeStore
from tests.conftest import make_gene


def _make_store(tmp_path, name="scoped.db", coact=False, **kw) -> KnowledgeStore:
    kw.setdefault("bm25_shortlist_enabled", True)
    kw.setdefault("bm25_shortlist_size", 4)
    kw.setdefault("bm25_prefilter_enabled", False)
    store = KnowledgeStore(str(tmp_path / name), cover_index_autobuild=False, **kw)
    for i in range(40):
        # Every gene carries the query domains (so the tag tiers pool all
        # 40 and authority's domain-primacy signal fires on all of them),
        # but only some bodies mention the query words, so the BM25
        # shortlist is a strict subset of the pool.
        body = (
            f"alpha beta report {i} " + ("alpha " * (i % 4 + 1))
            if i % 3 == 0
            else f"unrelated filler text number {i}"
        )
        # With coact, each shortlist-able gene links to its non-shortlist
        # neighbour, which co-activation expansion then pulls into delivery.
        links = [f"g{i + 1:02d}"] if coact and i % 3 == 0 else None
        store.upsert_doc(make_gene(
            gene_id=f"g{i:02d}", content=body, domains=["alpha", "beta"],
            co_activated_with=links,
        ))
    return store


def _run(store, monkeypatch, scoped: bool):
    monkeypatch.setenv("CYMATIX_SHORTLIST_SCOPE", "1" if scoped else "0")
    calls = []
    orig = KnowledgeStore._apply_authority_boosts

    def _spy(self, cur, gene_scores, query_terms, *a, scope_ids=None, **kw):
        calls.append(len(scope_ids) if scope_ids is not None else len(gene_scores))
        return orig(self, cur, gene_scores, query_terms, *a, scope_ids=scope_ids, **kw)

    monkeypatch.setattr(KnowledgeStore, "_apply_authority_boosts", _spy)
    genes = store.query_docs(domains=["alpha", "beta"], entities=[], max_genes=6)
    monkeypatch.setattr(KnowledgeStore, "_apply_authority_boosts", orig)
    ids = [g.gene_id for g in genes]
    return {
        "ids": ids,
        "ranked": list(store.last_ranked_ids),
        "scores": dict(store.last_query_scores),
        "rr": dict(store.last_rerank_additive),
        "contribs": {g: dict(store.last_tier_contributions.get(g, {})) for g in ids},
        "contrib_keys": {g: list(store.last_tier_contributions.get(g, {})) for g in ids},
        "pool": len(store.last_tier_contributions),
        "authority_ids": calls,
    }


def test_scoped_authority_matches_unscoped_and_scores_only_the_shortlist(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    try:
        full = _run(store, monkeypatch, scoped=False)
        fast = _run(store, monkeypatch, scoped=True)
    finally:
        store.close()
    assert full["ids"], "fixture must retrieve something"
    assert full["pool"] > 4, "pool must be larger than the shortlist"
    for key in ("ids", "ranked", "scores", "rr", "contribs", "contrib_keys"):
        assert fast[key] == full[key], key
    assert full["authority_ids"] == [full["pool"]]
    assert fast["authority_ids"] and fast["authority_ids"][0] <= 4


def test_coactivated_pull_ins_keep_their_authority_contribs(tmp_path, monkeypatch):
    store = _make_store(tmp_path, coact=True)
    try:
        full = _run(store, monkeypatch, scoped=False)
        fast = _run(store, monkeypatch, scoped=True)
    finally:
        store.close()
    pulled = [g for g in full["ids"] if g not in full["ranked"]]
    assert pulled, "fixture must deliver a co-activation pull-in"
    assert any("authority" in full["contribs"][g] for g in pulled)
    for key in ("ids", "ranked", "scores", "rr", "contribs", "contrib_keys"):
        assert fast[key] == full[key], key


@pytest.mark.parametrize("native_off", [False, True])
def test_scoped_matches_unscoped_on_both_native_paths(tmp_path, monkeypatch, native_off):
    from cymatix_context import native
    if native_off:
        monkeypatch.setattr(native, "_mod", None)
    store = _make_store(tmp_path, coact=True)
    try:
        full = _run(store, monkeypatch, scoped=False)
        fast = _run(store, monkeypatch, scoped=True)
    finally:
        store.close()
    for key in ("ids", "ranked", "scores", "rr", "contribs", "contrib_keys"):
        assert fast[key] == full[key], key


def test_scope_off_when_shortlist_disabled(tmp_path, monkeypatch):
    store = _make_store(tmp_path, bm25_shortlist_enabled=False)
    try:
        res = _run(store, monkeypatch, scoped=True)
    finally:
        store.close()
    assert res["authority_ids"] == [res["pool"]]


def test_scope_off_under_additive_fusion(tmp_path, monkeypatch):
    store = _make_store(tmp_path, fusion_mode="additive")
    try:
        res = _run(store, monkeypatch, scoped=True)
    finally:
        store.close()
    assert res["authority_ids"] == [res["pool"]]


def test_scope_off_with_layered_fingerprints(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_LAYERED_FINGERPRINTS", "1")
    store = _make_store(tmp_path)
    try:
        res = _run(store, monkeypatch, scoped=True)
    finally:
        store.close()
    assert res["authority_ids"] == [res["pool"]]


def test_scoped_failed_shortlist_backfills_the_whole_pool(tmp_path, monkeypatch):
    """If the shortlist filter does not apply after all, the documents left
    out of the scoped pass get authority + access-rate, so the unfiltered
    ranking still sees every additive."""
    store = _make_store(tmp_path)

    def _boom(rows):
        raise RuntimeError("shortlist unavailable")

    try:
        monkeypatch.setattr(ks_mod, "_shortlist_ids", _boom)
        broken = _run(store, monkeypatch, scoped=True)
        broken_full = _run(store, monkeypatch, scoped=False)
    finally:
        store.close()
    assert broken_full["ids"]
    assert broken_full["pool"] > 4
    assert broken["ids"] == broken_full["ids"]
    assert broken["ranked"] == broken_full["ranked"]
    assert broken["scores"] == broken_full["scores"]
    assert broken["rr"] == broken_full["rr"]


def test_contrib_reinsert_preserves_pipeline_key_order():
    contribs = {"tag_exact": 3.0, "fts5": 1.0, "lex_anchor": 2.0,
                "entity_graph": 0.5, "party_attr": 0.5}
    out = ks_mod._insert_scoped_contribs(contribs, authority=1.5, access_rate=0.1)
    assert list(out) == ["tag_exact", "fts5", "lex_anchor", "authority",
                         "entity_graph", "party_attr", "access_rate"]
    assert out["authority"] == 1.5 and out["access_rate"] == 0.1
    assert list(ks_mod._insert_scoped_contribs({"tag_exact": 1.0}, None, None)) == ["tag_exact"]
