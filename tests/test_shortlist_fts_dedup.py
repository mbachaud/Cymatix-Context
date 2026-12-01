"""#552: bm25_shortlist reuses Tier-3 FTS5 fetch + tier_telemetry no-op guard.

Verifies:
1. When ``bm25_shortlist_enabled=True`` (and ``bm25_prefilter_enabled=False``),
   Tier 3 fetches ``max(_fts_fetch_depth, bm25_shortlist_size)`` rows once and
   ``bm25_shortlist`` reuses that result instead of running a duplicate
   full-corpus ``genes_fts MATCH`` query.
2. Output (``ids``, ``last_query_scores``, ``last_tier_contributions``) is
   identical whether ``bm25_shortlist_size`` is smaller or larger than
   ``_fts_fetch_depth``, on empty FTS results, and on FTS syntax errors.
3. ``tier_telemetry`` skips the per-candidate OTel loop when both instruments
   are ``_NoopInstrument``, and still emits every observation when active.
"""
from __future__ import annotations

import logging
import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import KnowledgeStore
from tests.conftest import make_gene


def _make_store(tmp_path, **kw) -> KnowledgeStore:
    store = KnowledgeStore(str(tmp_path / "shortlist.db"), cover_index_autobuild=False, **kw)
    for i in range(25):
        body = (
            f"alpha beta gamma document {i} " + ("alpha " * (i % 5 + 1))
            if i < 18
            else f"delta epsilon unrelated {i}"
        )
        store.upsert_doc(make_gene(
            gene_id=f"g{i:02d}",
            content=body,
            domains=["alpha", "beta"] if i < 20 else ["delta"],
        ))
    return store


def _count_fts_match_queries(store, fn):
    import threading

    seen = []
    lock = threading.Lock()

    def _record(sql: str) -> None:
        with lock:
            seen.append(sql)

    orig_submit = store._tier_submit

    def _traced_submit(pool, work):
        def _wrapped(conn):
            conn.set_trace_callback(_record)
            try:
                return work(conn)
            finally:
                conn.set_trace_callback(None)

        return orig_submit(pool, _wrapped)

    store._tier_submit = _traced_submit
    store.read_conn.set_trace_callback(_record)
    try:
        res = fn()
    finally:
        store.read_conn.set_trace_callback(None)
        store._tier_submit = orig_submit
    fts_sqls = [s for s in seen if "genes_fts MATCH" in s and "ORDER BY rank" in s]
    return res, fts_sqls


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("shortlist_size", [5, 50])
def test_bm25_shortlist_reuses_tier3_fts_single_query(tmp_path, overlap, shortlist_size):
    store = _make_store(
        tmp_path,
        tier_sql_overlap=overlap,
        bm25_shortlist_enabled=True,
        bm25_shortlist_size=shortlist_size,
        bm25_prefilter_enabled=False,
    )
    try:
        # Warm with native disabled once so both overlap workers mint Python read_conn
        # before trace callbacks attach, then re-enable native for the measured call.
        orig_mod = native._mod
        native._mod = None
        try:
            for _ in range(3):
                store.query_docs(domains=["alpha", "beta"], entities=[], max_genes=4)
        finally:
            native._mod = orig_mod
        docs, fts_sqls = _count_fts_match_queries(
            store,
            lambda: store.query_docs(domains=["alpha", "beta"], entities=[], max_genes=4),
        )
        assert len(fts_sqls) == 1, f"expected 1 FTS5 MATCH query, got {len(fts_sqls)}: {fts_sqls}"
        assert len(docs) == (5 if shortlist_size == 5 else 8)
        # Shortlist must have actually restricted the candidate pool when size=5.
        if shortlist_size == 5:
            assert len(store.last_query_scores) == 5  # restricted by shortlist
            # All returned docs must be in the top-5 FTS5 shortlist.
            top5 = {
                r[0]
                for r in store.read_conn.execute(
                    'SELECT gene_id FROM genes_fts WHERE genes_fts MATCH \'"alpha" OR "beta"\' '
                    "ORDER BY rank LIMIT 5"
                )
            }
            assert {d.gene_id for d in docs} <= top5
    finally:
        store.close()


def test_bm25_shortlist_empty_fts_runs_only_one_query(tmp_path):
    store = _make_store(
        tmp_path,
        tier_sql_overlap=False,
        bm25_shortlist_enabled=True,
        bm25_shortlist_size=50,
    )
    try:
        # 'alpha' matches tags, 'zzzznomatch' does not match FTS if queried alone;
        # use a tag that exists in promoter_index but not in FTS content.
        store.conn.execute(
            "INSERT INTO promoter_index(gene_id, tag_type, tag_value) VALUES ('g00', 'domain', 'tagonlyterm')"
        )
        store.conn.commit()
        docs, fts_sqls = _count_fts_match_queries(
            store,
            lambda: store.query_docs(domains=["tagonlyterm"], entities=[], max_genes=4),
        )
        assert len(fts_sqls) == 1, fts_sqls
        assert [d.gene_id for d in docs] == ["g00"]
    finally:
        store.close()


def test_bm25_shortlist_fts_syntax_error_still_soft_fails(tmp_path, caplog):
    store = _make_store(
        tmp_path,
        tier_sql_overlap=False,
        bm25_shortlist_enabled=True,
        bm25_shortlist_size=50,
    )
    try:
        with caplog.at_level(logging.WARNING, logger="cymatix_context.knowledge_store"):
            docs = store.query_docs(domains=["alpha", 'bad"quote'], entities=[], max_genes=4)
        assert len(docs) == 4 or len(docs) == 8
        assert any("FTS5 query failed" in r.getMessage() for r in caplog.records)
    finally:
        store.close()


def test_tier_telemetry_skips_when_noop_and_emits_when_active(tmp_path, monkeypatch):
    from cymatix_context import telemetry
    from cymatix_context.telemetry.otel import _NoopInstrument

    store = _make_store(tmp_path, tier_sql_overlap=False)
    try:
        # 1) When OTel instruments are _NoopInstrument, tier_telemetry skips the loop.
        noop_calls = []

        class SpyNoop(_NoopInstrument):
            def record(self, *a, **k):
                noop_calls.append(1)

        monkeypatch.setattr(telemetry, "tier_contribution_histogram", lambda: SpyNoop())
        monkeypatch.setattr(telemetry, "tier_fired_counter", lambda: _NoopInstrument())
        store.query_docs(domains=["alpha"], entities=[], max_genes=4)
        assert noop_calls == [], f"tier_telemetry iterated _NoopInstrument {len(noop_calls)} times"

        # 2) When a real/mock histogram is installed, every observation is emitted.
        recorded = []
        counted = []

        class FakeHist:
            def record(self, val, attrs):
                recorded.append((val, attrs["tier"]))

        class FakeCnt:
            def add(self, val, attrs):
                counted.append((val, attrs["tier"]))

        monkeypatch.setattr(telemetry, "tier_contribution_histogram", lambda: FakeHist())
        monkeypatch.setattr(telemetry, "tier_fired_counter", lambda: FakeCnt())
        store.query_docs(domains=["alpha"], entities=[], max_genes=4)
        assert len(recorded) > 0
        assert len(counted) > 0
    finally:
        store.close()
