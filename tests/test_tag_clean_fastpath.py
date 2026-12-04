"""Tag tiers skip per-id validation when the store is known clean (exact by construction).

Tier 1 (tag_exact + lex_anchor) and Tier 2 (tag_prefix) check every matched
gene_id against ``genes`` (``chromatin < HETEROCHROMATIN``, plus party/prefilter
clauses). On ERB 947k every id passes (0 cold genes, 0 orphan postings), so that
work (~1 us per id, 30k-220k ids per query) changes nothing. The store keeps a
snapshot -- "no cold genes and no orphan postings" -- tied to ``PRAGMA
data_version``; while it holds and the query has no party filter or prefilter,
the tiers skip the check. Any commit since the snapshot, or an unclean store,
takes the original path.
"""
from __future__ import annotations

import sqlite3

import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.schemas import ChromatinState

from tests.test_tier_sql_rank_identical import CONFIGS, QUERIES, _make


def _clean(tmp_path, **kw) -> KnowledgeStore:
    from tests.conftest import make_gene

    store = KnowledgeStore(str(tmp_path / "g.db"), **kw)
    spec = []
    for i in range(12):
        spec.append((f"t{i:02d}", ["alpha", "beta"], []))
    for i in range(6):
        spec.append((f"u{i:02d}", ["alpha", "gamma", "alphabet"], ["delta"]))
    spec.append(("v00", ["zeta", "eta"], []))
    spec.append(("v01", ["zeta"], []))
    spec.append(("w00", ["theta", "epsilon", "epsilon"], []))
    for gid, doms, ents in spec:
        store.upsert_doc(make_gene(content=f"doc {gid} body", domains=doms,
                                   entities=ents, gene_id=gid))
    store.conn.commit()
    return store


def _run(store, q):
    docs = store.query_docs(domains=QUERIES[q], entities=[], max_genes=8)
    contrib = [[gid, sorted((k, repr(v)) for k, v in c.items())]
               for gid, c in store.last_tier_contributions.items()]
    return [d.gene_id for d in docs], contrib


def test_snapshot_clean_on_clean_store(tmp_path):
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True) is True
    finally:
        store.close()


def test_snapshot_not_clean_with_cold_gene_or_orphans(tmp_path):
    store = _make(tmp_path)  # has a HETEROCHROMATIN gene and orphan postings
    try:
        assert store._tag_clean_snapshot(block=True) is False
    finally:
        store.close()


def test_snapshot_not_clean_with_only_orphans(tmp_path):
    store = _clean(tmp_path)
    store.conn.execute("INSERT INTO promoter_index(gene_id, tag_type, tag_value) "
                       "VALUES ('ghost', 'domain', 'alpha')")
    store.conn.commit()
    try:
        assert store._tag_clean_snapshot(block=True) is False
    finally:
        store.close()


@pytest.mark.parametrize("cfg", list(CONFIGS))
@pytest.mark.parametrize("q", list(QUERIES))
def test_fastpath_output_identical(tmp_path_factory, monkeypatch, cfg, q):
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "0")
    s0 = _clean(tmp_path_factory.mktemp("off"), **CONFIGS[cfg])
    off = _run(s0, q)
    assert s0._tag_fastpath_used == 0
    s0.close()

    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
    s1 = _clean(tmp_path_factory.mktemp("on"), **CONFIGS[cfg])
    assert s1._tag_clean_snapshot(block=True) is True
    on = _run(s1, q)
    assert s1._tag_fastpath_used > 0
    s1.close()
    assert on == off


def test_write_after_snapshot_falls_back(tmp_path, monkeypatch):
    """A gene turned cold by another connection after the snapshot must not leak in."""
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True) is True
        c = sqlite3.connect(str(tmp_path / "g.db"))
        c.execute("UPDATE genes SET chromatin = ? WHERE gene_id = 'v01'",
                  (int(ChromatinState.HETEROCHROMATIN),))
        c.commit()
        c.close()
        used_before = store._tag_fastpath_used
        ids, contrib = _run(store, "rare")  # zeta / eta / theta: v01 carries zeta
        assert "v01" not in ids
        assert "v01" not in {gid for gid, _ in contrib}
        assert store._tag_fastpath_used == used_before  # stale snapshot -> no fast path
    finally:
        store.close()


def test_prefix_sql_without_join_returns_same_rows(tmp_path):
    store = _clean(tmp_path)
    try:
        terms = ["alph", "zet", "the", "gam"]
        sql_j, p_j = store._tag_prefix_sql(terms)
        sql_n, p_n = store._tag_prefix_sql(terms, join_genes=False)
        assert "genes" in sql_j and "genes" not in sql_n
        rows_j = [tuple(r) for r in store.read_conn.execute(sql_j, p_j).fetchall()]
        rows_n = [tuple(r) for r in store.read_conn.execute(sql_n, p_n).fetchall()]
        assert rows_n == rows_j and rows_j
    finally:
        store.close()


@pytest.mark.skipif(not native.has("tag_scan_skip_validation"),
                    reason="native build without skip_validation")
def test_native_skip_validation_matches_validated_scan(tmp_path):
    store = _clean(tmp_path)
    try:
        terms = sorted({"alpha", "beta", "zeta", "theta", "delta"})
        (rows_sql, _), (rows_p, _) = store._tag_postings_sql(terms)
        vp_sql = "SELECT g.gene_id FROM genes g WHERE g.chromatin < ? AND g.gene_id IN ("
        vp = (int(ChromatinState.HETEROCHROMATIN),)
        args = (str(tmp_path / "g.db"), rows_sql, rows_p, vp_sql, vp, terms, 3.0, 2.0, 100, -2000)
        a = native.tag_exact_and_lex_scan(*args, batch=3, workers=1)
        b = native.tag_exact_and_lex_scan(*args, batch=3, workers=1, skip_validation=True)
        assert a is not None and b == a
    finally:
        store.close()
