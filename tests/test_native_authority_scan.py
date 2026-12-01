"""Native authority scan: SQLite read + scoring in Rust (#552 prototype).

``cymatix_native.authority_scan`` opens its own read-only connection to the
store file, runs the same index-only head query in the same 500-id batches,
scores each row with the exact kernel and returns only the rows that matter:
``(row position, gene_id, boost)`` for a positive boost, ``(pos, gene_id,
None)`` where Python must decide. Python never builds the other rows.

Contract pinned here: whole-call outputs (values and insertion order) equal
the legacy full-row computation; the scan is really used when it can be;
every reason it cannot (no index, selectivity, replica, error) falls back to
the Python path with identical results.
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.storage import ddl

from tests.test_authority_head_index import TERMS, _legacy, _ordered, _rows
from tests.test_native_authority import NOW, _need_native


def _file_db(tmp_path, with_index=True):
    path = str(tmp_path / "g.db")
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)")
    con.executemany("INSERT INTO genes VALUES (?,?,?,?)", _rows())
    if with_index:
        con.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    con.commit()
    con.close()
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    return path, ro


def _fake(path, con, **kw):
    base = dict(path=path, read_conn=con, _authority_path_selectivity=False,
                _replication_mgr=None, _reader_fit_size=None,
                _sqlite_plan=SimpleNamespace(reader_cache_size=-65536))
    base.update(kw)
    return SimpleNamespace(**base)


def _apply(fake, con, terms, monkeypatch, spy=None):
    monkeypatch.setattr("time.time", lambda: NOW)
    if spy is not None:
        real = native.authority_scan

        def wrapped(*a, **k):
            out = real(*a, **k)
            spy.append(out)
            return out

        monkeypatch.setattr(native, "authority_scan", wrapped)
    scores = {r[0]: 1.0 for r in _rows()}
    add, contrib, by_class = {}, {}, {}
    KnowledgeStore._apply_authority_boosts(
        fake, con.cursor(), scores, terms,
        rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class)
    monkeypatch.undo()
    return scores, add, contrib, by_class


def _want(con, terms):
    return _ordered(_legacy(con, {r[0]: 1.0 for r in _rows()}, terms))


def test_shim_returns_none_without_native(monkeypatch):
    monkeypatch.setattr(native, "_mod", None)
    assert native.authority_scan("x.db", "SELECT", ["a"], [], NOW, 1.0, -2000, 500) is None


@pytest.mark.parametrize("terms", TERMS)
def test_scan_identical_to_legacy(tmp_path, monkeypatch, terms):
    _need_native()
    path, con = _file_db(tmp_path)
    spy: list = []
    got = _apply(_fake(path, con), con, terms, monkeypatch, spy=spy)
    assert _ordered(got) == _want(con, terms)
    assert spy and spy[0] is not None  # the Rust path actually ran


def test_scan_returns_only_rows_that_matter(tmp_path):
    _need_native()
    from cymatix_context.knowledge_store import _authority_head_select

    path, con = _file_db(tmp_path)
    ids = [r[0] for r in _rows()]
    res = native.authority_scan(path, _authority_head_select(True), ids,
                                ["fusion", "rank"], NOW, 48 * 3600.0, -65536, 500)
    assert res is not None
    hits, access_maybe = res
    assert 0 < len(hits) < len(ids)
    assert access_maybe == []
    positions = [h[0] for h in hits]
    assert positions == sorted(positions) and len(set(positions)) == len(positions)
    assert all(h[2] is None or h[2] > 0 for h in hits)
    assert any(h[2] is None for h in hits)  # adversarial rows go back to Python


def test_no_index_skips_scan(tmp_path, monkeypatch):
    _need_native()
    path, con = _file_db(tmp_path, with_index=False)
    spy: list = []
    got = _apply(_fake(path, con), con, ["fusion"], monkeypatch, spy=spy)
    assert not spy
    assert _ordered(got) == _want(con, ["fusion"])


def test_selectivity_skips_scan(tmp_path, monkeypatch):
    _need_native()
    path, con = _file_db(tmp_path)
    spy: list = []
    _apply(_fake(path, con, _authority_path_selectivity=True), con, ["fusion"],
           monkeypatch, spy=spy)
    assert not spy


def test_replica_and_memory_stores_skip_scan(tmp_path, monkeypatch):
    _need_native()
    path, con = _file_db(tmp_path)
    for fake in (_fake(path, con, _replication_mgr=object()), _fake(":memory:", con),
                 _fake(None, con)):
        spy: list = []
        got = _apply(fake, con, ["fusion"], monkeypatch, spy=spy)
        assert not spy
        assert _ordered(got) == _want(con, ["fusion"])


def test_scan_error_falls_back(tmp_path, monkeypatch):
    _need_native()
    path, con = _file_db(tmp_path)
    monkeypatch.setattr(native, "authority_scan", lambda *a, **k: None)
    got = _apply(_fake(path, con), con, ["fusion", "rank"], monkeypatch)
    assert _ordered(got) == _want(con, ["fusion", "rank"])


def test_store_close_releases_scan_connections(tmp_path):
    """After close, the store file can be deleted (Windows refuses while open)."""
    _need_native()
    import os

    from cymatix_context.knowledge_store import _authority_head_select

    path = str(tmp_path / "store.db")
    KnowledgeStore(path, cover_index_autobuild=False).close()
    c = sqlite3.connect(path)
    c.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    c.commit()
    c.close()
    store = KnowledgeStore(path, read_only=True, cover_index_autobuild=False)
    assert native.authority_scan(path, _authority_head_select(True), ["g00001"], ["x"],
                                 NOW, 1.0, -2000, 500) == ([], [])  # opened a pooled connection
    store.close()
    for suffix in ("-wal", "-shm", ""):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)  # PermissionError on Windows if a handle leaked
    assert not os.path.exists(path)


def test_bad_path_returns_none(tmp_path):
    _need_native()
    from cymatix_context.knowledge_store import _authority_head_select

    got = native.authority_scan(str(tmp_path / "missing.db"), _authority_head_select(True),
                                ["a"], ["x"], NOW, 1.0, -2000, 500)
    assert got is None


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 41, 0),
                    reason="indexed expressions cover queries from SQLite 3.41")
def test_fused_head_select_is_covering(tmp_path):
    from cymatix_context.knowledge_store import _authority_head_select

    _path, con = _file_db(tmp_path)
    plan = " ".join(r[3] for r in con.execute(
        "EXPLAIN QUERY PLAN "
        + _authority_head_select(True, include_access_rate=True) + "?,?)",
        ("g00001", "g00002"),
    ))
    want = "COVERING INDEX" if sqlite3.sqlite_version_info >= (3, 49, 1) else "INDEX"
    assert f"{want} {ddl.GENES_AUTHORITY_INDEX}" in plan, (sqlite3.sqlite_version, plan)
    assert "SCAN" not in plan, (sqlite3.sqlite_version, plan)


@pytest.mark.parametrize("workers", [1, 2, 4])
def test_parallel_scan_identical_to_serial_and_legacy(tmp_path, monkeypatch, workers):
    _need_native()
    from cymatix_context.knowledge_store import _authority_head_select
    from tests.test_access_rate_index import _EPIS as AR_EPIS
    from tests.test_access_rate_index import _legacy as ar_legacy
    from tests.test_access_rate_index import _ordered as ar_ordered

    base = _rows()
    # Expand across multiple batches so parallel sharding splits across workers.
    big_rows = []
    for rep in range(6):
        for i, (_gid, s, p, e) in enumerate(base):
            epi = AR_EPIS[(rep * len(base) + i) % len(AR_EPIS)] if (i % 5 == 0) else e
            big_rows.append((f"r{rep}_{i:04d}", s, p, epi))

    path = str(tmp_path / "par.db")
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)")
    con.executemany("INSERT INTO genes VALUES (?,?,?,?)", big_rows)
    con.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    con.commit()
    con.close()

    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    ids = list(reversed([r[0] for r in big_rows])) + ["missing_id"]
    sel = _authority_head_select(True, include_access_rate=True)

    serial = native.authority_scan(path, sel, ids, ["fusion", "rank"], NOW, 48 * 3600.0,
                                   -65536, 50, include_access_rate=True, workers=1)
    got = native.authority_scan(path, sel, ids, ["fusion", "rank"], NOW, 48 * 3600.0,
                                -65536, 50, include_access_rate=True, workers=workers)
    assert serial is not None and got is not None
    assert got == serial
    assert len(got[0]) > 0 and len(got[1]) > 0

    # Also verify whole-call parity against legacy for authority + access_rate.
    monkeypatch.setenv("CYMATIX_NATIVE_SCAN_WORKERS", str(workers))
    monkeypatch.setattr("time.time", lambda: NOW)
    scores = {g: 1.0 for g in ids}
    add, contrib, by_class = {}, {}, {}
    prefetched = KnowledgeStore._apply_authority_boosts(
        _fake(path, ro), ro.cursor(), scores, ["fusion", "rank"],
        rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class,
        return_access_maybe=True,
    )
    assert _ordered((scores, add, contrib, by_class)) == _ordered(
        _legacy(ro, {g: 1.0 for g in ids}, ["fusion", "rank"])
    )
    ar_scores = {g: 1.0 for g in ids}
    ar_add, ar_contrib, ar_by_class = {}, {}, {}
    KnowledgeStore._apply_access_rate_boosts(
        _fake(path, ro), ro.cursor(), ar_scores, ar_contrib, ar_add, ar_by_class,
        prefetched_access_maybe=prefetched,
    )
    ref_scores = {g: 1.0 for g in ids}
    ref_add, ref_contrib, ref_by_class = {}, {}, {}
    ar_legacy(ro.cursor(), ref_scores, ref_contrib, ref_add, ref_by_class)
    assert ar_ordered(ar_scores, ar_contrib, ar_add, ar_by_class) == ar_ordered(
        ref_scores, ref_contrib, ref_add, ref_by_class
    )
    native.clear_scan_pool(path)
    ro.close()


def test_fused_access_rate_skips_second_index_scan_and_matches_legacy(tmp_path, monkeypatch):
    _need_native()
    from tests.test_access_rate_index import _EPIS as AR_EPIS
    from tests.test_access_rate_index import _legacy as ar_legacy
    from tests.test_access_rate_index import _ordered as ar_ordered

    rows = [(f"g{i:04d}", f"src/fusion_{i}.py" if i % 7 == 0 else f"docs/{i}.md",
             '{"domains":["fusion"]}' if i % 11 == 0 else None, e)
            for i, e in enumerate(AR_EPIS * 10)]
    path = str(tmp_path / "fused.db")
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)")
    con.executemany("INSERT INTO genes VALUES (?,?,?,?)", rows)
    con.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    con.commit()
    con.close()

    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    # Reversed order so newly added tail IDs are lexicographically smaller
    # than earlier IDs (catches partial-batch ordering divergence).
    ids = list(reversed([r[0] for r in rows])) + ["missing_gene"]
    monkeypatch.setattr("time.time", lambda: NOW)

    # Legacy reference: access_rate on full pool.
    ref_scores = {g: 1.0 for g in ids}
    ref_add, ref_contrib, ref_by_class = {}, {}, {}
    ar_legacy(ro.cursor(), ref_scores, ref_contrib, ref_add, ref_by_class)
    want_ar = ar_ordered(ref_scores, ref_contrib, ref_add, ref_by_class)

    # Fused path: authority_scan captures access_maybe; access_rate must NOT re-scan index.
    scores = {g: 1.0 for g in ids}
    add, contrib, by_class = {}, {}, {}
    prefetched = KnowledgeStore._apply_authority_boosts(
        _fake(path, ro), ro.cursor(), scores, ["fusion"],
        rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class,
        return_access_maybe=True,
    )
    assert prefetched is not None
    scanned_ids, maybe_ids = prefetched
    assert scanned_ids == ids

    index_queries = []

    class Spy:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, *a):
            if ddl.GENES_AUTHORITY_INDEX in sql:
                index_queries.append(sql)
            return self._cur.execute(sql, *a)

    ar_scores = {g: 1.0 for g in ids}
    ar_add, ar_contrib, ar_by_class = {}, {}, {}
    KnowledgeStore._apply_access_rate_boosts(
        _fake(path, ro), Spy(ro.cursor()), ar_scores, ar_contrib, ar_add, ar_by_class,
        prefetched_access_maybe=prefetched,
    )
    assert not index_queries, f"access_rate re-scanned index: {index_queries}"
    assert ar_ordered(ar_scores, ar_contrib, ar_add, ar_by_class) == want_ar

    # Simulate new IDs added between authority and access_rate (crossing a
    # partial batch boundary with lexicographically smaller tail IDs): must
    # fall back cleanly and preserve exact dict insertion order.
    half = len(ids) // 2
    half_prefetched = (ids[:half], [g for g in maybe_ids if g in set(ids[:half])])
    extra_scores = {g: 1.0 for g in ids}
    ex_add, ex_contrib, ex_by_class = {}, {}, {}
    KnowledgeStore._apply_access_rate_boosts(
        _fake(path, ro), ro.cursor(), extra_scores, ex_contrib, ex_add, ex_by_class,
        prefetched_access_maybe=half_prefetched,
    )
    assert ar_ordered(extra_scores, ex_contrib, ex_add, ex_by_class) == want_ar

    native.clear_scan_pool(path)
    ro.close()


@pytest.mark.parametrize("raw,want", [
    ("", 1), ("auto", 0), ("0", 0), ("1", 1), ("4", 4), ("999", 8), ("bogus", 1),
])
def test_scan_workers_env_parsing(monkeypatch, raw, want):
    if raw:
        monkeypatch.setenv("CYMATIX_NATIVE_SCAN_WORKERS", raw)
    else:
        monkeypatch.delenv("CYMATIX_NATIVE_SCAN_WORKERS", raising=False)
    assert native._scan_workers_from_env() == want


def test_live_read_write_wal_visibility_and_clean_close(tmp_path, monkeypatch):
    """Native scan runs on live RW store, sees WAL writes, and releases handles on close."""
    _need_native()
    import os

    from tests.conftest import make_gene

    path = str(tmp_path / "live_wal.db")
    store = KnowledgeStore(path, cover_index_autobuild=False)
    store.conn.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    store.conn.commit()

    calls = []
    real_scan = native.authority_scan

    def spy_scan(*a, **k):
        out = real_scan(*a, **k)
        calls.append(out)
        return out

    monkeypatch.setattr(native, "authority_scan", spy_scan)

    doc1 = make_gene(
        gene_id="g_live_1",
        content="alpha beta fusion pipeline",
        domains=["fusion", "pipeline"],
    )
    doc1.source_id = "src/fusion.py"
    store.upsert_doc(doc1)
    res1 = store.query_docs(domains=["fusion"], entities=[], max_genes=5)
    assert [d.gene_id for d in res1] == ["g_live_1"]
    assert len(calls) == 1 and calls[0] is not None

    # Commit a second doc after the pool already holds a warm Rust connection.
    doc2 = make_gene(
        gene_id="g_live_2",
        content="fusion authority live wal update",
        domains=["fusion", "wal"],
    )
    doc2.source_id = "src/fusion_v2.py"
    store.upsert_doc(doc2)
    res2 = store.query_docs(domains=["fusion"], entities=[], max_genes=5)
    assert {d.gene_id for d in res2} == {"g_live_1", "g_live_2"}
    assert len(calls) == 2 and calls[1] is not None

    store.close()
    for suffix in ("-wal", "-shm", ""):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    assert not os.path.exists(path)
