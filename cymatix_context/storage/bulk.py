"""Bulk-build mode: defer secondary indexes, rebuild each once at the end.

At depth a bulk build's writer cost is dominated by random-key B-tree index
maintenance, not by Python. 2026-12-02 writer profile, 2,871 ERB genes upserted
into a copy of the 947,531-gene lean bed (``bulk_load`` mem profile, 5,000-gene
commit scopes): 8.36 ms/gene normally, 3.04 ms/gene with the indexes below
dropped; rebuilding all of them afterwards took 115 s. On an empty store the
same writes cost 0.82 ms/gene, so the gap is the index B-trees outgrowing the
page cache.

``deferred_secondary_indexes(store)`` drops the deferrable indexes that exist,
switches the store's upsert onto delete paths that never need them, and on exit
(normal or exceptional) recreates every dropped index from its original
definition. The rows written are identical to a normal build; only the order in
which index pages are built changes.

Not deferred, on purpose:
- primary-key autoindexes (cannot be dropped; they enforce identity),
- ``idx_promoter_gene``: the external-content FTS5 source view reads a gene's
  tags by ``gene_id`` on every insert, so dropping it costs a full
  ``promoter_index`` scan per gene,
- ``idx_genes_source``: read by ``source_id`` lookups during ingest.

Crash safety: every deferrable index except the two genes cover indexes is
recreated by the DDL bootstrap (``CREATE INDEX IF NOT EXISTS``) on the next
writable open, and the cover indexes are rebuilt by the background autobuild or
``scripts/migrate_genes_cover_index.py``. A killed bulk build therefore leaves a
store that heals itself; nothing partial is left in any index.
"""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Iterator

log = logging.getLogger(__name__)

#: Secondary indexes a bulk build may drop and rebuild. Order is the rebuild order.
DEFERRABLE_INDEXES = (
    "idx_genes_last_seen",
    "idx_genes_id_chromatin",
    "idx_genes_authority",
    "idx_promoter_value",
    "idx_promoter_cover",
    "idx_entity_graph_entity",
    "idx_entity_graph_gene",
    "idx_filename_stem",
    "idx_filename_gene",
)


def _index_sql(conn, names) -> dict:
    marks = ",".join("?" * len(names))
    return {n: s for n, s in conn.execute(
        f"SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL "
        f"AND name IN ({marks})", tuple(names))}


@contextmanager
def deferred_secondary_indexes(store) -> Iterator[dict]:
    """Drop the deferrable secondary indexes for a bulk write; restore on exit.

    ``store`` is a writable ``KnowledgeStore``. Must be entered and exited
    outside any open write transaction on ``store.conn``. Yields a report dict
    (``dropped`` names, ``drop_s``; ``rebuild_s`` per index is filled on exit).
    An in-memory or read-only store is a no-op.
    """
    report: dict = {"dropped": [], "drop_s": 0.0, "rebuild_s": {}}
    path = getattr(store, "path", "") or ""
    if getattr(store, "read_only", False) or path in ("", ":memory:") or path.startswith("file:"):
        yield report
        return
    conn = store.conn
    with store._write_lock:
        saved = _index_sql(conn, DEFERRABLE_INDEXES)
        order = [n for n in DEFERRABLE_INDEXES if n in saved]
        t0 = time.perf_counter()
        for name in order:
            conn.execute(f"DROP INDEX IF EXISTS {name}")
        conn.commit()
        report["dropped"] = order
        report["drop_s"] = time.perf_counter() - t0
        store._bulk_deferred_indexes = True
    log.info("bulk mode: deferred %d secondary indexes (%s) in %.1fs",
             len(order), ", ".join(order), report["drop_s"])
    try:
        yield report
    finally:
        with store._write_lock:
            store._bulk_deferred_indexes = False
            if conn.in_transaction:
                conn.commit()
            for name in order:
                t = time.perf_counter()
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                                (name,)).fetchone() is None:
                    conn.execute(saved[name])
                    conn.commit()
                report["rebuild_s"][name] = round(time.perf_counter() - t, 3)
        log.info("bulk mode: rebuilt %d secondary indexes in %.1fs (%s)", len(order),
                 sum(report["rebuild_s"].values()),
                 ", ".join(f"{n}={s:.1f}s" for n, s in report["rebuild_s"].items()))
