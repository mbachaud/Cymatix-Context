"""Read connections must not hoard compiled statements.

Python's sqlite3 keeps the last 128 distinct statements per connection, with
their bound values. Retrieval builds ``IN (?, ?, ...)`` lists whose length
changes with every query, so nearly every one was a new entry. At 947k
documents that kept about 40 MB per question on a 101-shard store and about
5 MB on a single file.
"""

from __future__ import annotations

import gc
import sqlite3
import threading

import pytest

from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.persistence import ReplicationManager

DISTINCT_QUERIES = 60
#: Far below DISTINCT_QUERIES and the sqlite3 default of 128.
MAX_KEPT = 16


def _live_statements() -> int:
    gc.collect()
    return sum(
        type(o).__module__ == "sqlite3" and type(o).__name__ == "Statement"
        for o in gc.get_objects()
    )


def _kept_after_varied_reads(conn) -> int:
    before = _live_statements()
    for n in range(1, DISTINCT_QUERIES + 1):
        marks = ",".join("?" * n)
        conn.execute(
            f"SELECT gene_id FROM genes WHERE gene_id IN ({marks})",
            [f"g{i}" for i in range(n)],
        ).fetchall()
    return _live_statements() - before


@pytest.fixture
def store(tmp_path):
    ks = KnowledgeStore(path=str(tmp_path / "genome.db"))
    yield ks
    ks.close()


def test_probe_sees_statements_a_default_connection_keeps(store):
    """Guards the probe: it must count what sqlite3's default cache keeps."""
    conn = sqlite3.connect(store.path)
    try:
        assert _kept_after_varied_reads(conn) == DISTINCT_QUERIES
    finally:
        conn.close()


def test_owner_thread_reader_keeps_few_statements(store):
    assert store.read_conn is not store.conn
    assert _kept_after_varied_reads(store.read_conn) <= MAX_KEPT


def test_other_thread_reader_keeps_few_statements(store):
    seen = {}

    def work():
        conn = store.read_conn
        seen["own"] = conn is not store._reader
        seen["kept"] = _kept_after_varied_reads(conn)

    t = threading.Thread(target=work)
    t.start()
    t.join(timeout=60)
    assert seen["own"]
    assert seen["kept"] <= MAX_KEPT


def test_replica_reader_keeps_few_statements(store, tmp_path):
    mgr = ReplicationManager(store.path, [str(tmp_path / "replica.db")])
    try:
        mgr.sync_now()
        assert _kept_after_varied_reads(mgr.get_reader()) <= MAX_KEPT
    finally:
        mgr.close()
