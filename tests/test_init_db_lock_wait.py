"""#573: a writable open waits for another connection's index build instead of crashing.

Opening a store writable runs the DDL bootstrap, which recreates missing
secondary indexes with ``CREATE INDEX IF NOT EXISTS``. On a large store the
first opener holds the write lock for minutes doing that; every concurrent
opener used to give up after the writer busy timeout and raise
``sqlite3.OperationalError: database is locked`` from ``init_db``.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time

import pytest

from cymatix_context import knowledge_store as ks
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.storage import ddl

from tests.test_tier_sql_rank_identical import _make


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    monkeypatch.delenv("CYMATIX_INIT_DB_LOCK_WAIT_S", raising=False)


def _store_missing_index(tmp_path):
    s = _make(tmp_path)
    s.conn.commit()
    s.close()
    db = str(tmp_path / "g.db")
    c = sqlite3.connect(db)
    c.execute("DROP INDEX IF EXISTS idx_promoter_value")
    c.commit()
    c.close()
    return db


def _hold_write_lock(db, seconds, started):
    c = sqlite3.connect(db, isolation_level=None, check_same_thread=False)

    def run():
        c.execute("BEGIN IMMEDIATE")  # another opener mid index build
        started.set()
        time.sleep(seconds)
        c.execute("COMMIT")
        c.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def _has_index(db, name):
    c = sqlite3.connect(db)
    try:
        return c.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                         (name,)).fetchone() is not None
    finally:
        c.close()


def test_single_open_waits_behind_a_held_lock(tmp_path):
    """Already true before #573 (SQLite's busy handler); pinned so it stays."""
    db = _store_missing_index(tmp_path)
    started = threading.Event()
    holder = _hold_write_lock(db, 1.0, started)
    assert started.wait(5)
    store = KnowledgeStore(db, cover_index_autobuild=False)
    try:
        assert _has_index(db, "idx_promoter_value")
    finally:
        store.close()
        holder.join(5)


class _AlwaysLocked:
    """Connection stub whose every statement fails as if another writer held the lock."""

    def __init__(self, msg="database is locked"):
        self.msg = msg
        self.attempts = 0
        self.rollbacks = 0

    def cursor(self):
        outer = self

        class _Cur:
            def execute(self, *a, **kw):
                outer.attempts += 1
                raise sqlite3.OperationalError(outer.msg)
        return _Cur()

    def rollback(self):
        self.rollbacks += 1


def test_init_db_retries_lock_errors_until_the_deadline(monkeypatch):
    monkeypatch.setattr(ddl, "INIT_DB_LOCK_WAIT_S", 0.6, raising=False)
    monkeypatch.setattr(ddl, "_INIT_DB_RETRY_FIRST_S", 0.05, raising=False)
    conn = _AlwaysLocked()
    t0 = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        ddl.init_db(conn)
    assert time.monotonic() - t0 >= 0.5
    assert conn.attempts >= 3          # it retried
    assert conn.rollbacks >= 2         # and dropped its stale snapshot each time


def test_env_zero_restores_fail_fast(monkeypatch):
    monkeypatch.setenv("CYMATIX_INIT_DB_LOCK_WAIT_S", "0")
    conn = _AlwaysLocked()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        ddl.init_db(conn)
    assert conn.attempts == 1


def test_env_bounds_the_wait(monkeypatch):
    monkeypatch.setenv("CYMATIX_INIT_DB_LOCK_WAIT_S", "0.3")
    monkeypatch.setattr(ddl, "_INIT_DB_RETRY_FIRST_S", 0.05, raising=False)
    conn = _AlwaysLocked()
    t0 = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        ddl.init_db(conn)
    assert 0.25 <= time.monotonic() - t0 < 2.0


def test_init_db_does_not_retry_other_errors():
    conn = _AlwaysLocked("no such table: nope")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        ddl.init_db(conn)
    assert conn.attempts == 1


def test_concurrent_opens_all_succeed(tmp_path, monkeypatch, caplog):
    """Several openers race on the same missing index; none crashes.

    The busy timeout is shortened to 100 ms so the held lock (1.5 s) outlasts
    it, the way a minutes-long index build outlasts the shipped 30 s.
    """
    db = _store_missing_index(tmp_path)
    monkeypatch.setattr(ks, "WRITER_BUSY_MS", 100)
    monkeypatch.setattr(ddl, "INIT_DB_LOCK_WAIT_S", 30.0, raising=False)
    caplog.set_level(logging.WARNING)
    started = threading.Event()
    holder = _hold_write_lock(db, 1.5, started)
    assert started.wait(5)
    errors, stores = [], []

    def opener():
        try:
            stores.append(KnowledgeStore(db, cover_index_autobuild=False))
        except Exception as exc:  # noqa: BLE001 - the test records any failure
            errors.append(exc)

    threads = [threading.Thread(target=opener) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    holder.join(5)
    for s in stores:
        s.close()
    assert errors == []
    assert len(stores) == 3
    assert _has_index(db, "idx_promoter_value")
