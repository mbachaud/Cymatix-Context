"""#563: the cover-index builder thread must never touch the writer's connection.

The writer connection carries a Python trace callback (commit counting). SQLite
runs it inside ``sqlite3_step`` while holding the connection mutex, and it needs
the GIL. A second thread executing on that same connection takes the two locks
in the opposite order, and both threads stop forever. The builder used to
restore the writer's busy timeout from its own thread when the build ended, so
an ingest in flight at that moment hung with 0 CPU.

Fix: the builder only marks itself finished; the thread that owns the store
restores the timeout on its next write.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
import threading

from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.storage import ddl

from tests.test_tier_sql_rank_identical import _make


class _RecordingConn:
    """Stands in for the writer connection; records which thread ran what."""

    def __init__(self, busy_ms=30000):
        self.calls = []
        self.busy_ms = busy_ms
        self.lock = threading.Lock()

    def execute(self, sql):
        with self.lock:
            self.calls.append((threading.get_ident(), sql))
        if sql.strip().upper() == "PRAGMA BUSY_TIMEOUT":
            busy = self.busy_ms

            class _R:
                def fetchone(self_inner):
                    return (busy,)
            return _R()
        if sql.upper().startswith("PRAGMA BUSY_TIMEOUT="):
            self.busy_ms = int(sql.split("=", 1)[1])
        return None


def test_builder_thread_never_executes_on_writer_connection(monkeypatch):
    monkeypatch.setattr(ddl, "_run_cover_index_build", lambda *a, **kw: True)
    conn = _RecordingConn(busy_ms=30000)
    b = ddl.CoverIndexBuilder("k563", "unused.db", 1, writer_conn=conn)
    b.raise_writer_timeout()  # caller's (owner's) thread, before start
    b.thread.start()
    b.thread.join(5)
    assert not b.thread.is_alive()
    builder_ident = b.thread.ident
    assert [sql for t, sql in conn.calls if t == builder_ident] == []
    assert conn.busy_ms == ddl._WRITER_BUILD_BUSY_MS  # not restored yet

    # The owner restores it, exactly once.
    assert b.restore_writer_timeout_if_finished() is True
    assert conn.busy_ms == 30000
    assert b.restore_writer_timeout_if_finished() is False
    assert all(t == threading.get_ident() for t, _ in conn.calls)


def test_store_restores_timeout_on_its_next_write(tmp_path, monkeypatch):
    monkeypatch.setattr(ddl, "COVER_INDEX_HINT_MIN_ROWS", 5)
    monkeypatch.delenv("CYMATIX_COVER_INDEX_AUTOBUILD", raising=False)
    s = _make(tmp_path)
    s.conn.commit()
    s.close()
    store = KnowledgeStore(str(tmp_path / "g.db"))
    try:
        b = store._cover_index_builder
        assert b is not None
        b.thread.join(15)
        assert not b.thread.is_alive()
        busy = lambda: store.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        # The builder finished but left the writer's connection alone.
        assert busy() == ddl._WRITER_BUILD_BUSY_MS
        with store.deferred_commits():
            pass
        assert busy() == 30000
        assert store._cover_index_builder is None
    finally:
        store.close()


_RACE = textwrap.dedent(r"""
    import sys, threading, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[2])
    from cymatix_context.knowledge_store import KnowledgeStore
    from cymatix_context.storage import ddl

    ddl._run_cover_index_build = lambda *a, **kw: True   # build ends at once
    store = KnowledgeStore(str(Path(sys.argv[1]) / "race.db"),
                           cover_index_autobuild=False)
    conn = store.conn
    stop = threading.Event()

    def writer():
        i = 0
        with store.deferred_commits():
            while not stop.is_set():
                conn.execute("CREATE TABLE IF NOT EXISTS race_t (k TEXT, v TEXT)")
                conn.execute("INSERT INTO race_t VALUES (?, ?)", (str(i), "x" * 200))
                i += 1

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    time.sleep(0.2)
    # Many builds finishing while the writer is mid-statement on its connection.
    for n in range(400):
        b = ddl.CoverIndexBuilder(f"race{n}", "unused.db", 1, writer_conn=conn)
        b._prior_busy_ms = 30000  # as if raised at open, on the owner's thread
        b.thread.start()
        b.thread.join()
    stop.set()
    t.join(10)
    print("NO DEADLOCK")
""")


def test_finishing_builds_do_not_deadlock_a_busy_writer(tmp_path):
    """A GIL deadlock freezes in-process watchdogs too, so run it in a child."""
    import cymatix_context
    from pathlib import Path
    root = str(Path(cymatix_context.__file__).resolve().parent.parent)
    script = tmp_path / "race.py"
    script.write_text(_RACE, encoding="utf-8")
    try:
        out = subprocess.run(
            [sys.executable, str(script), str(tmp_path), root],
            capture_output=True, text=True, timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise AssertionError("writer and cover-index builder deadlocked (#563)")
    assert out.returncode == 0, out.stderr[-2000:]
    assert "NO DEADLOCK" in out.stdout
