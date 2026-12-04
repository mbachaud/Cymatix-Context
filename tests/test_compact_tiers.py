"""Compact tag tiers (ABI v9): tag-tier pairs stay in Rust when only the
BM25 shortlist can be ranked.

Compact mode must be invisible in every output: final ranking, final and
fused scores, rerank additives, the published pool size and every delivered
document's tier contributions match the materialized path. The pool has to
exceed SQLite's bind limit for compact mode to engage (Tier 5 must be
skipping anyway), so these tests lower the limit the store sees.
"""
from __future__ import annotations

import random

import pytest

from cymatix_context import knowledge_store as ks_mod
from cymatix_context import native
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.retrieval.fusion import Fuser
from tests.conftest import make_gene

pytestmark = pytest.mark.skipif(
    not hasattr(getattr(native, "_mod", None), "tag_exact_and_lex_scan_h"),
    reason="needs the cymatix_native extension at ABI >= 9",
)


def _make_store(tmp_path, coact=False, **kw) -> KnowledgeStore:
    kw.setdefault("bm25_shortlist_enabled", True)
    kw.setdefault("bm25_shortlist_size", 5)
    kw.setdefault("bm25_prefilter_enabled", False)
    # Shipped config has PKI off ([retrieval] pki_enabled, #370); the bare
    # constructor default is still on, and PKI reads the pool.
    kw.setdefault("pki_enabled", False)
    store = KnowledgeStore(str(tmp_path / "compact.db"), cover_index_autobuild=False, **kw)
    for i in range(60):
        body = (
            f"alpha beta report {i} " + ("alpha " * (i % 4 + 1))
            if i % 4 == 0
            else f"unrelated filler text number {i}"
        )
        doms = ["alpha", "beta"] if i % 2 == 0 else ["alphabet", "betamax"]
        links = [f"g{i + 1:02d}"] if coact and i % 4 == 0 else None
        gene = make_gene(
            gene_id=f"g{i:02d}", content=body, domains=doms,
            entities=["alpha"] if i % 3 == 0 else [],
            co_activated_with=links,
        )
        # Filename-anchor hits (shipped on) land in the pool before Tier 1,
        # some inside the shortlist and some outside it.
        if i % 5 == 0:
            gene.source_id = f"docs/alpha_{i}/alpha.md"
        store.upsert_doc(gene)
    return store


def _run(store, monkeypatch, compact: bool, bind_limit: int = 20):
    monkeypatch.setenv("CYMATIX_COMPACT_TIERS", "1" if compact else "0")
    monkeypatch.setattr(ks_mod, "_sqlite_variable_limit", lambda conn: bind_limit)
    used = []
    orig = native.tier_union_len

    def _spy(tiers):
        used.append(len(tiers))
        return orig(tiers)

    monkeypatch.setattr(native, "tier_union_len", _spy)
    genes = store.query_docs(domains=["alpha", "beta"], entities=[], max_genes=6)
    monkeypatch.setattr(native, "tier_union_len", orig)
    ids = [g.gene_id for g in genes]
    return {
        "ids": ids,
        "ranked": list(store.last_ranked_ids),
        "scores": dict(store.last_query_scores),
        "fused": dict(getattr(store, "last_fused_scores", {}) or {}),
        "rr": dict(store.last_rerank_additive),
        "contribs": {g: dict(store.last_tier_contributions.get(g, {})) for g in ids},
        "contrib_keys": {g: list(store.last_tier_contributions.get(g, {})) for g in ids},
        "pool_total": store.last_pool_total,
        "fa_hits": sorted(g for g, c in store.last_tier_contributions.items()
                          if "filename_anchor" in c),
        "compact_used": bool(used),
    }


_KEYS = ("ids", "ranked", "scores", "fused", "rr", "contribs", "contrib_keys", "pool_total")


@pytest.mark.parametrize("fa", [False, True])
@pytest.mark.parametrize("coact", [False, True])
def test_compact_matches_materialized(tmp_path, monkeypatch, coact, fa):
    store = _make_store(tmp_path, coact=coact, filename_anchor_enabled=fa)
    try:
        full = _run(store, monkeypatch, compact=False)
        fast = _run(store, monkeypatch, compact=True)
    finally:
        store.close()
    assert full["ids"] and full["pool_total"] > 10
    assert not full["compact_used"]
    assert fast["compact_used"]
    for key in _KEYS:
        assert fast[key] == full[key], key
    if coact:
        assert [g for g in full["ids"] if g not in full["ranked"]], "needs a pull-in"
    if fa:
        assert full["fa_hits"], "needs filename-anchor hits in the pool"


@pytest.mark.skipif(not native.has("tagidx_build"), reason="native build without the tag index")
@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("fa", [False, True])
@pytest.mark.parametrize("coact", [False, True])
def test_compact_with_tag_index_matches_materialized(tmp_path, monkeypatch, coact, fa, cold):
    """Sidecar handles hold document numbers, not strings; every output still matches.

    The tag index readers return integer-ID tiers (``kind == "ord"``): ranks,
    lookups, union counts and RRF sums are computed on document numbers, whose
    order is gene_id byte order, and only the ids asked for become strings.
    ``cold``: a few strongly matching documents are cold; the fast path excludes
    them, and the reference run validates every id (fast path off).
    """
    from cymatix_context.schemas import ChromatinState
    from cymatix_context.storage.tagidx import build_tag_index

    store = _make_store(tmp_path, coact=coact, filename_anchor_enabled=fa)
    try:
        if cold:
            store.conn.executemany(
                "UPDATE genes SET chromatin = ? WHERE gene_id = ?",
                [(int(ChromatinState.HETEROCHROMATIN), g) for g in ("g00", "g04", "g12", "g33")],
            )
            store.conn.commit()
        monkeypatch.setenv("CYMATIX_TAGIDX", "0")
        monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "0")
        full = _run(store, monkeypatch, compact=False)
        build_tag_index(store.path)
        monkeypatch.setenv("CYMATIX_TAGIDX", "1")
        monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
        assert store._tag_clean_snapshot(block=True)
        kinds = []
        orig = native.tier_union_len
        monkeypatch.setattr(native, "tier_union_len",
                            lambda tiers: kinds.extend(t.kind for t in tiers) or orig(tiers))
        used = store._tagidx_used
        fast = _run(store, monkeypatch, compact=True)
    finally:
        store.close()
    assert store._tagidx_used > used
    assert kinds and set(kinds) == {"ord"}
    for key in _KEYS:
        assert fast[key] == full[key], key


def test_small_pool_takes_materialized_path_and_matches(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    try:
        full = _run(store, monkeypatch, compact=False, bind_limit=32766)
        fast = _run(store, monkeypatch, compact=True, bind_limit=32766)
    finally:
        store.close()
    for key in _KEYS:
        assert fast[key] == full[key], key


def test_compact_off_with_shortlist_disabled(tmp_path, monkeypatch):
    store = _make_store(tmp_path, bm25_shortlist_enabled=False)
    try:
        res = _run(store, monkeypatch, compact=True)
    finally:
        store.close()
    assert not res["compact_used"]


def test_compact_off_with_pki(tmp_path, monkeypatch):
    store = _make_store(tmp_path, pki_enabled=True)
    try:
        res = _run(store, monkeypatch, compact=True)
    finally:
        store.close()
    assert not res["compact_used"]


def test_compact_gates(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    monkeypatch.setenv("CYMATIX_COMPACT_TIERS", "1")
    try:
        assert not store._compact_tiers_possible("party-a", None, None, None)
        assert store._compact_tiers_possible(None, None, None, None)
        assert not store._compact_tiers_possible(None, object(), None, None)
        assert not store._compact_tiers_possible(None, None, True, None)
        assert not store._compact_tiers_possible(None, None, None, True)
    finally:
        store.close()


def test_lazy_fuser_matches_eager_fuser():
    rng = random.Random(11)
    for _ in range(25):
        eager = Fuser(k=20)
        lazy = Fuser(k=20, lazy=True)
        for name in ("a", "b", "c"):
            pairs = [(f"g{rng.randrange(300):03d}", float(rng.randrange(5)) * 1.5)
                     for _ in range(rng.randrange(1, 200))]
            w = rng.choice([1.0, 3.0, 0.7])
            eager.add_tier(name, pairs, weight=w)
            lazy.add_tier(name, pairs, weight=w)
        ids = [f"g{rng.randrange(320):03d}" for _ in range(60)]
        assert lazy.scores_for_ids(ids) == eager.scores_for_ids(ids)
        assert lazy.all_scores() == eager.all_scores()


def test_add_tier_native_falls_back_to_list_for_non_handles():
    fuser_lazy = Fuser(k=20, lazy=True)
    fuser_eager = Fuser(k=20)
    store_pairs = [("b", 2.0), ("a", 2.0), ("c", 9.0)]
    # A handle comes only from a scan; exercise add_tier_native via to_list.
    class _FakeTier:
        def __init__(self, pairs):
            self._p = pairs

        def __len__(self):
            return len(self._p)

        def to_list(self):
            return list(self._p)

    fuser_lazy.add_tier_native("t", _FakeTier(store_pairs), 1.0)
    fuser_eager.add_tier("t", store_pairs, 1.0)
    assert fuser_lazy.scores_for_ids(["a", "b", "c", "z"]) == fuser_eager.scores_for_ids(["a", "b", "c", "z"])
