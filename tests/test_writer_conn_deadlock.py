"""No SQLite callback into Python on the shared writer connection.

Found 2026-12-15 on a live server: ``GET /stats`` (event-loop thread, in
``KnowledgeStore.health_summary``) and a folder-sync ingest (worker thread, in
``sync_entity_graph``) were both inside ``store.conn`` and neither ever
returned. The commit counter was a ``set_trace_callback`` hook: SQLite calls it
from ``sqlite3_step`` with the connection mutex held, and it needs the GIL. The
other thread held the GIL while it waited for that mutex in
``sqlite3_bind_text``. Issue #563 is the same deadlock from another caller.

The hammers run in a child process: the hang holds the GIL, so no in-process
watchdog can report it and the child has to be killed.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from cymatix_context.genome import Genome

REPO = Path(__file__).resolve().parents[1]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_HAMMER = textwrap.dedent("""
    import sys, threading, time
    from cymatix_context.genome import Genome

    g = Genome(path=sys.argv[1])
    g.log_health("seed", 1.0, 1.0, 1.0, 1.0, 1, 1, "ok")
    read = {
        "health_summary": g.health_summary,
        "health_history": g.health_history,
        # Any reader still on the shared writer connection.
        "raw_writer_read": lambda: g.conn.execute(
            "SELECT COUNT(*) FROM health_log WHERE query = ?", ("seed",)).fetchone(),
    }[sys.argv[2]]
    stop = threading.Event()
    errors = []

    def ingest():
        try:
            while not stop.is_set():
                with g._write_lock:
                    for i in range(50):
                        g.conn.execute(
                            "INSERT INTO entity_graph (entity, gene_id) VALUES (?, ?)",
                            (f"e{i}", str(time.perf_counter_ns())))
                    g.conn.rollback()
        except Exception as exc:
            errors.append(repr(exc))

    t = threading.Thread(target=ingest, daemon=True)
    t.start()
    end = time.monotonic() + 5
    reads = 0
    while time.monotonic() < end:
        read()
        reads += 1
    stop.set()
    t.join(30)
    alive = t.is_alive()
    g.close()
    print("ERRORS" if errors or alive else "OK", reads, errors[:2])
    sys.exit(1 if errors or alive or not reads else 0)
""")


@pytest.mark.concurrency
@pytest.mark.parametrize("reader", ["health_summary", "health_history", "raw_writer_read"])
def test_reads_during_ingest_do_not_deadlock(tmp_path, reader):
    env = dict(os.environ, PYTHONPATH=str(REPO))
    try:
        r = subprocess.run([sys.executable, "-c", _HAMMER, str(tmp_path / "dl.db"), reader],
                           cwd=str(REPO), env=env, capture_output=True, text=True,
                           timeout=60, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        pytest.fail(f"{reader} vs ingest deadlocked on the writer connection; child killed after 60 s")
    assert r.returncode == 0, f"rc={r.returncode} stdout={r.stdout[-500:]!r} stderr={r.stderr[-1500:]!r}"


@pytest.mark.parametrize("path", ["file", ":memory:"])
def test_store_registers_no_trace_callback(tmp_path, monkeypatch, path):
    """The contract behind the hammers, checked across every writer reopen."""
    registered = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        base = kwargs.get("factory", sqlite3.Connection)

        class Recording(base):
            def set_trace_callback(self, cb):
                registered.append(cb)
                return super().set_trace_callback(cb)

        return real_connect(*args, **{**kwargs, "factory": Recording})

    monkeypatch.setattr(sqlite3, "connect", connect)
    g = Genome(path=path if path == ":memory:" else str(tmp_path / "t.db"))
    try:
        if path != ":memory:":
            g.vacuum()
        assert [cb for cb in registered if cb is not None] == []
    finally:
        g.close()


def test_health_reads_stay_off_the_writer(tmp_path):
    g = Genome(path=str(tmp_path / "h.db"))
    g.log_health("q", 0.5, 0.5, 0.5, 0.5, 2, 3, "ok")
    writer_sql: list[str] = []
    got: list = []
    g.conn.set_trace_callback(writer_sql.append)
    try:
        t = threading.Thread(
            target=lambda: got.extend([g.health_summary(), g.health_history(5)]), daemon=True)
        t.start()
        t.join(timeout=30)
        assert not t.is_alive()
    finally:
        g.conn.set_trace_callback(None)
        g.close()
    assert got[0]["total_queries"] == 1 and got[0]["status_counts"] == {"ok": 1}
    assert [h["query"] for h in got[1]] == ["q"]
    assert not [s for s in writer_sql if "health_log" in s], writer_sql


@pytest.mark.parametrize("path", ["file", ":memory:"])
def test_commit_count_matches_real_commits(tmp_path, path):
    """What the trace hook counted: one per COMMIT that ends a transaction."""
    g = Genome(path=path if path == ":memory:" else str(tmp_path / "c.db"))
    try:
        g.conn.execute("CREATE TABLE _probe (x INTEGER)")
        g.conn.commit()
        c0 = g.commit_count
        g.conn.commit()  # nothing open: SQLite runs no COMMIT
        assert g.commit_count == c0
        g.conn.execute("INSERT INTO _probe VALUES (1)")
        g.conn.rollback()
        assert g.commit_count == c0
        g.conn.execute("INSERT INTO _probe VALUES (2)")
        g.conn.commit()
        assert g.commit_count == c0 + 1
        with g.conn:
            g.conn.execute("INSERT INTO _probe VALUES (3)")
        assert g.commit_count == c0 + 2
        with pytest.raises(ValueError):
            with g.conn:
                g.conn.execute("INSERT INTO _probe VALUES (4)")
                raise ValueError
        assert g.commit_count == c0 + 2
        g.conn.execute("INSERT INTO _probe VALUES (5)")
        g.conn.executescript("SELECT 1;")  # commits the open transaction first
        assert g.commit_count == c0 + 3
        assert g.conn.execute("SELECT COUNT(*) FROM _probe").fetchone()[0] == 3
    finally:
        g.close()
