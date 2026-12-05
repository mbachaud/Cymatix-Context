"""Tag tiers skip per-id validation when the store is known clean (exact by construction).

Tier 1 (tag_exact + lex_anchor) and Tier 2 (tag_prefix) check every matched
gene_id against ``genes`` (``chromatin < HETEROCHROMATIN``, plus party/prefilter
clauses). On ERB 947k every id passes (0 cold genes, 0 orphan postings), so that
work (~1 us per id, 30k-220k ids per query) changes nothing. The store keeps a
snapshot -- "no cold genes and no orphan postings" -- keyed on a trigger-bumped
counter (``tag_clean_gen``) plus ``PRAGMA schema_version``; while it holds and the
query has no party filter or prefilter, the tiers skip the check. A relevant write
since the snapshot, or an unclean store, takes the original path. The snapshot
returns its key (truthy) when clean and None otherwise.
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
        assert store._tag_clean_snapshot(block=True)
    finally:
        store.close()


def test_snapshot_not_clean_with_cold_gene_or_orphans(tmp_path):
    store = _make(tmp_path)  # has a HETEROCHROMATIN gene and orphan postings
    try:
        assert store._tag_clean_snapshot(block=True) is None
    finally:
        store.close()


def test_snapshot_not_clean_with_only_orphans(tmp_path):
    store = _clean(tmp_path)
    store.conn.execute("INSERT INTO promoter_index(gene_id, tag_type, tag_value) "
                       "VALUES ('ghost', 'domain', 'alpha')")
    store.conn.commit()
    try:
        assert store._tag_clean_snapshot(block=True) is None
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
    assert s1._tag_clean_snapshot(block=True)
    on = _run(s1, q)
    assert s1._tag_fastpath_used > 0
    s1.close()
    assert on == off


def test_write_after_snapshot_falls_back(tmp_path, monkeypatch):
    """A gene turned cold by another connection after the snapshot must not leak in."""
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True)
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


# ── Generation counter: only writes that can change the answer invalidate ──
#
# The first version keyed the snapshot on PRAGMA data_version, which changes on
# EVERY commit. Each query commits a health_log row, so the snapshot was stale on
# nearly every query and the background rebuild ran nonstop (ERB 947k w4: 96.7 ->
# 113.8 s, CPU 568 -> 905 s). The key is now a counter that triggers on genes and
# promoter_index bump, plus PRAGMA schema_version (a dropped trigger changes it).


def _other_conn(tmp_path):
    return sqlite3.connect(str(tmp_path / "g.db"))


def test_unrelated_commit_keeps_snapshot(tmp_path):
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True)
        rebuilds = store._tag_snap_rebuilds
        c = _other_conn(tmp_path)
        c.execute("INSERT INTO health_log(timestamp, query, status) VALUES (1.0, 'q', 'ok')")
        c.commit()
        c.close()
        assert store._tag_clean_snapshot()  # non-blocking: trusted at once
        assert store._tag_snap_rebuilds == rebuilds
    finally:
        store.close()


def test_consecutive_queries_all_take_fastpath(tmp_path, monkeypatch):
    """A query's own health_log / touch writes must not stale the next query."""
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True)
        for _ in range(4):
            # what build_context does per query
            store.log_health("q", 0.5, 0.5, 0.5, 1.0, 3, 20, "ok")
            store.touch_genes(["t00", "u01"])  # same chromatin (OPEN): no change
            _run(store, "rare")
        assert store._tag_fastpath_used == 4
    finally:
        store.close()


def test_epigenetics_only_update_keeps_snapshot(tmp_path):
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True)
        c = _other_conn(tmp_path)
        c.execute("UPDATE genes SET epigenetics = epigenetics, chromatin = chromatin")
        c.commit()
        c.close()
        assert store._tag_clean_snapshot()
    finally:
        store.close()


@pytest.mark.parametrize("sql", [
    "INSERT INTO promoter_index(gene_id, tag_type, tag_value) VALUES ('v01', 'domain', 'new')",
    "DELETE FROM promoter_index WHERE gene_id = 'v01' AND tag_value = 'zeta'",
])
def test_posting_write_for_existing_gene_keeps_snapshot(tmp_path, sql):
    """Ingest writes the gene row first, so its postings never bump the counter."""
    store = _clean(tmp_path)
    try:
        key = store._tag_clean_snapshot(block=True)
        assert key
        c = _other_conn(tmp_path)
        c.execute(sql)
        c.commit()
        c.close()
        assert store._tag_clean_snapshot() == key
    finally:
        store.close()


def test_new_gene_ingest_invalidates_then_rebuilds_clean(tmp_path):
    from tests.conftest import make_gene

    store = _clean(tmp_path)
    try:
        key = store._tag_clean_snapshot(block=True)
        store.upsert_doc(make_gene(content="doc x00 body", domains=["alpha"],
                                   entities=[], gene_id="x00"))
        store.conn.commit()
        assert not store._tag_clean_snapshot()
        new = store._tag_clean_snapshot(block=True)
        assert new and new != key
    finally:
        store.close()


@pytest.mark.parametrize("sql", [
    "INSERT INTO promoter_index(gene_id, tag_type, tag_value) VALUES ('ghost', 'domain', 'alpha')",
    "DELETE FROM genes WHERE gene_id = 'v01'",
])
def test_orphaning_write_invalidates(tmp_path, sql):
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True)
        c = _other_conn(tmp_path)
        c.execute(sql)
        c.commit()
        c.close()
        assert not store._tag_clean_snapshot()  # stale: validate this query
        assert not store._tag_clean_snapshot(block=True)  # rebuilt: orphans, unclean
    finally:
        store.close()


@pytest.mark.parametrize("sql", [
    "UPDATE genes SET chromatin = 2 WHERE gene_id = 'v01'",
    "UPDATE genes SET chromatin = NULL WHERE gene_id = 'v01'",
])
def test_cold_write_invalidates_then_excludes(tmp_path, sql):
    store = _clean(tmp_path)
    try:
        key = store._tag_clean_snapshot(block=True)
        assert store._tag_clean_excluded_for(key) == ()
        c = _other_conn(tmp_path)
        c.execute(sql)
        c.commit()
        c.close()
        assert not store._tag_clean_snapshot()  # stale: validate this query
        new = store._tag_clean_snapshot(block=True)  # rebuilt: v01 excluded
        assert new and new != key
        assert store._tag_clean_excluded_for(new) == ("v01",)
    finally:
        store.close()


def test_dropped_trigger_disables_fastpath(tmp_path):
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True)
        c = _other_conn(tmp_path)
        trig = c.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' "
                         "AND tbl_name = 'promoter_index' AND name LIKE 'trg_tag_gen_%' "
                         "LIMIT 1").fetchone()
        assert trig is not None
        c.execute(f"DROP TRIGGER {trig[0]}")
        c.commit()
        c.close()
        assert not store._tag_clean_snapshot(block=True)
    finally:
        store.close()


def test_write_between_snapshot_and_scan_falls_back(tmp_path, monkeypatch):
    """A commit after the key was read but before the scans finish is caught after them."""
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
    store = _clean(tmp_path)
    try:
        key = store._tag_clean_snapshot(block=True)
        assert key
        c = _other_conn(tmp_path)
        c.execute("UPDATE genes SET chromatin = ? WHERE gene_id = 'v01'",
                  (int(ChromatinState.HETEROCHROMATIN),))
        c.commit()
        c.close()
        # Simulate the race: the query read the key just before that commit.
        monkeypatch.setattr(store, "_tag_clean_snapshot", lambda block=False: key)
        ids, contrib = _run(store, "rare")
        assert "v01" not in ids
        assert "v01" not in {gid for gid, _ in contrib}
        assert store._tag_fastpath_fallbacks == 1
    finally:
        store.close()


def test_counter_setup_is_read_only_once_installed(tmp_path):
    """Re-opening a store must not need the write lock for the counter.

    The first version ran INSERT OR IGNORE on every open; with four bench
    workers opening the c580 bed at once one of them died with "database is
    locked" during load.
    """
    from cymatix_context.storage.ddl import _create_tag_clean_gen

    store = _clean(tmp_path)
    store.close()
    holder = _other_conn(tmp_path)
    holder.execute("BEGIN IMMEDIATE")  # another writer holds the write lock
    try:
        c = sqlite3.connect(str(tmp_path / "g.db"), timeout=0)
        try:
            _create_tag_clean_gen(c.cursor())  # must not raise "database is locked"
            assert not c.in_transaction
        finally:
            c.close()
    finally:
        holder.rollback()
        holder.close()


def test_snapshot_path_with_uri_chars(tmp_path):
    d = tmp_path / "a#b%41c"  # '#' ends a URI path; '%41' would decode to 'A'
    d.mkdir()
    store = _clean(d)
    try:
        assert store._tag_clean_snapshot(block=True)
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
