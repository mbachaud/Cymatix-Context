"""#552 tag-search: Tier-2 prefix and Tier-3 FTS SQL overlap with Tier 1.

With ``tier_sql_overlap`` on, the Tier-2 prefix fetch and the Tier-3 FTS MATCH
fetch run on a small per-store worker pool (each worker thread has its own
mode=ro reader) while the caller runs Tier 1 on its own connection. Merges stay
on the caller in the original order (tag_exact ``=``, then tag_prefix ``+=``,
then fts5), so the ranked output -- ties and insertion order included -- must
equal the serial path and the pre-change golden.
"""
from __future__ import annotations

import json
import logging
import os
import threading

import pytest

from cymatix_context.knowledge_store import _TIER_POOL_WORKERS, KnowledgeStore
from tests.test_tier_sql_rank_identical import CONFIGS, GOLDEN, QUERIES, _make


def _snap(store, terms):
    docs = store.query_docs(domains=list(terms), entities=[], max_genes=8)
    return {
        "ids": [d.gene_id for d in docs],
        "contrib": [[gid, [[k, repr(v)] for k, v in c.items()]]
                    for gid, c in store.last_tier_contributions.items()],
    }


@pytest.mark.parametrize("overlap", [True, False])
@pytest.mark.parametrize("cfg", list(CONFIGS))
@pytest.mark.parametrize("q", list(QUERIES))
def test_ranked_output_identical_to_golden_either_way(tmp_path, cfg, q, overlap):
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    store = _make(tmp_path, tier_sql_overlap=overlap, **CONFIGS[cfg])
    try:
        assert _snap(store, QUERIES[q]) == golden[f"{cfg}/{q}"]
    finally:
        store.close()


def _is_prefix(s):
    # The trace callback reports expanded SQL (parameters bound), so match
    # the Tier-2 aggregate rather than the placeholder text.
    return "COUNT(tag_value) AS match_count" in s


def _is_match(s):
    return "genes_fts MATCH" in s and "ORDER BY rank" in s


def test_prefix_and_fts_fetches_leave_the_callers_connection(tmp_path, monkeypatch):
    from cymatix_context import native

    monkeypatch.setattr(native, "_mod", None)  # trace Python sqlite3 readers
    store = _make(tmp_path, tier_sql_overlap=True)
    try:
        # Mint every worker's reader first. A warm-up query may run both fetches
        # on one thread, and a reader opened later would go untraced.
        gate = threading.Barrier(_TIER_POOL_WORKERS, timeout=10)
        pool = store._tier_overlap_pool()
        for f in [pool.submit(lambda: (gate.wait(), store.read_conn))
                  for _ in range(_TIER_POOL_WORKERS)]:
            f.result()
        workers = list(store._thread_reader_registry)
        assert len(workers) == _TIER_POOL_WORKERS
        caller, seen_w = [], []
        store.read_conn.set_trace_callback(caller.append)
        for c in workers:
            c.set_trace_callback(seen_w.append)
        try:
            _snap(store, QUERIES["plain"])
        finally:
            store.read_conn.set_trace_callback(None)
            for c in workers:
                c.set_trace_callback(None)
        assert not [s for s in caller if _is_prefix(s) or _is_match(s)], caller
        assert any(_is_prefix(s) for s in seen_w), seen_w
        assert any(_is_match(s) for s in seen_w), seen_w
        # Tier 1 stays on the caller.
        assert any("promoter_index" in s and "tag_value IN" in s for s in caller)
    finally:
        store.close()


def test_overlap_off_keeps_every_tier_on_the_caller(tmp_path, monkeypatch):
    from cymatix_context import native

    monkeypatch.setattr(native, "_mod", None)  # trace Python sqlite3 reader
    store = _make(tmp_path, tier_sql_overlap=False)
    try:
        caller = []
        store.read_conn.set_trace_callback(caller.append)
        _snap(store, QUERIES["plain"])
        store.read_conn.set_trace_callback(None)
        assert any(_is_prefix(s) for s in caller)
        assert any(_is_match(s) for s in caller)
        assert store._tier_pool is None
    finally:
        store.close()


def test_fts_error_path_identical(tmp_path, caplog):
    """A MATCH syntax error raised on a worker surfaces exactly like serial."""
    terms = ["alpha", 'ab"cd']
    out = {}
    for overlap in (False, True):
        store = _make(tmp_path / str(overlap), tier_sql_overlap=overlap)
        try:
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="cymatix_context.knowledge_store"):
                out[overlap] = _snap(store, terms)
            assert any("FTS5 query failed" in r.getMessage() for r in caplog.records)
        finally:
            store.close()
    assert out[True] == out[False]


def test_saturated_pool_runs_tasks_inline(tmp_path):
    store = _make(tmp_path, tier_sql_overlap=True)
    try:
        want = _snap(store, QUERIES["plain"])
        pool = store._tier_overlap_pool()
        gate = threading.Event()
        blockers = [pool.submit(gate.wait) for _ in range(pool._max_workers)]
        res = {}
        th = threading.Thread(target=lambda: res.setdefault("v", _snap(store, QUERIES["plain"])))
        th.start()
        th.join(timeout=30)
        gate.set()
        for b in blockers:
            b.result(timeout=10)
        assert not th.is_alive(), "query waited on a saturated pool"
        assert res["v"] == want
    finally:
        store.close()


def test_concurrent_queries_match_serial(tmp_path):
    serial = _make(tmp_path / "s", tier_sql_overlap=False)
    want = {q: _snap(serial, t) for q, t in QUERIES.items()}
    serial.close()
    store = _make(tmp_path / "o", tier_sql_overlap=True)
    errs, got = [], []

    def run(q):
        try:
            for _ in range(5):
                # last_tier_contributions is per-store, so compare ids only.
                docs = store.query_docs(domains=list(QUERIES[q]), entities=[], max_genes=8)
                got.append((q, [d.gene_id for d in docs]))
        except Exception as exc:  # pragma: no cover - surfaced below
            errs.append(exc)

    ths = [threading.Thread(target=run, args=(q,)) for q in list(QUERIES) * 2]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=60)
    try:
        assert not errs, errs
        assert len(got) == len(ths) * 5
        for q, ids in got:
            assert ids == want[q]["ids"], q
    finally:
        store.close()


def test_close_releases_worker_connections(tmp_path):
    store = _make(tmp_path, tier_sql_overlap=True)
    _snap(store, QUERIES["plain"])
    assert store._tier_pool is not None
    store.close()
    db = tmp_path / "g.db"
    for p in (db, db.with_name("g.db-wal"), db.with_name("g.db-shm")):
        if p.exists():
            os.remove(p)  # PermissionError on Windows while a handle is open
    assert not db.exists()


def test_memory_store_stays_serial():
    store = KnowledgeStore(":memory:", tier_sql_overlap=True)
    assert store._tier_overlap_pool() is None
    store.close()


@pytest.mark.parametrize("val,want", [("0", False), ("off", False), ("1", True)])
def test_env_switch(tmp_path, monkeypatch, val, want):
    monkeypatch.setenv("CYMATIX_TIER_SQL_OVERLAP", val)
    store = KnowledgeStore(str(tmp_path / "e.db"))
    try:
        assert store._tier_sql_overlap is want
    finally:
        store.close()
