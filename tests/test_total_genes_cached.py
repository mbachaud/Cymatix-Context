"""total_genes() on the request path reuses the corpus_size() memo.

Profiled 2026-12-03 on ERB 947k: ``_compute_health`` called ``total_genes()``
on every query, an uncached ``SELECT COUNT(*) FROM genes`` (plus a writer
commit under the write lock) costing ~23 ms of a ~485 ms query. The count only
feeds the reported ``genes_available`` and the empty-store check, so it can
share ``corpus_size()``'s memo: exact after this store's own writes, other
processes' writes seen within ``_CORPUS_SIZE_TTL``. ``exact=True`` keeps the
fresh count for admin routes.
"""
from __future__ import annotations

import sqlite3

from cymatix_context.knowledge_store import KnowledgeStore

from tests.test_tier_sql_rank_identical import _make


def _store(tmp_path):
    s = _make(tmp_path)
    s.conn.commit()
    s.close()
    return KnowledgeStore(str(tmp_path / "g.db"), cover_index_autobuild=False)


def _external_delete_one(db_path):
    c = sqlite3.connect(db_path)
    try:
        gid = c.execute("SELECT gene_id FROM genes LIMIT 1").fetchone()[0]
        c.execute("DELETE FROM genes WHERE gene_id = ?", (gid,))
        c.commit()
    finally:
        c.close()


def test_request_path_count_is_memoized(tmp_path):
    store = _store(tmp_path)
    try:
        n = store.total_genes()
        assert n > 0
        _external_delete_one(str(tmp_path / "g.db"))
        # Another process's write: the memo is reused within the TTL ...
        assert store.total_genes() == n
        # ... and exact=True always recounts.
        assert store.total_genes(exact=True) == n - 1
    finally:
        store.close()


def test_own_delete_is_seen_immediately(tmp_path):
    store = _store(tmp_path)
    try:
        n = store.total_genes()
        gid = store.read_conn.execute("SELECT gene_id FROM genes LIMIT 1").fetchone()[0]
        store.delete_gene(gid)
        assert store.total_genes() == n - 1
    finally:
        store.close()


def test_sharded_adapter_accepts_exact():
    import inspect
    from cymatix_context.sharding import ShardedGenomeAdapter
    assert "exact" in inspect.signature(ShardedGenomeAdapter.total_genes).parameters
