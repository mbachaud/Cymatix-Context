"""Server freezes while folder sync re-ingests chunks that already exist.

Seen live 2026-12-16 on a 54k-chunk store with the legacy contentful
``genes_fts``. Three faults stacked up:

1. each re-upsert ran ``DELETE FROM genes_fts WHERE gene_id = ?``, a full scan
   of the FTS table (0.3 s per chunk);
2. ``stats()`` waited on the write lock, which a document transaction holds
   for all of its chunks;
3. ``/health`` called ``stats()`` on the event loop, so one waiting health
   check stopped every request.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

import cymatix_context.server as server_mod
from cymatix_context.config import GenomeConfig
from cymatix_context.genome import Genome
from cymatix_context.server import create_app
from cymatix_context.storage.ddl import FTS_SOURCE_VIEW
from cymatix_context.write_queue import GenomeWriter

from tests.conftest import MockCompressorBackend, make_cymatix_config, make_gene

HOLD_S = 1.0        # how long another thread holds the write lock
HEARTBEAT_S = 0.05  # loop heartbeat that must not be delayed
MAX_LAG_S = 0.5     # well under HOLD_S, generous for a busy CI box


# ── helpers ──────────────────────────────────────────────────────────


def _to_legacy(path: Path) -> None:
    """Rebuild genes_fts in the pre-#338 contentful form."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("DROP TABLE IF EXISTS genes_fts_vocab")
        conn.execute("DROP TABLE IF EXISTS genes_fts")
        conn.execute(f"DROP VIEW IF EXISTS {FTS_SOURCE_VIEW}")
        conn.execute("CREATE VIRTUAL TABLE genes_fts USING fts5(gene_id, content, complement)")
        _fill_legacy(conn)
        conn.commit()
    finally:
        conn.close()


def _fill_legacy(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO genes_fts(gene_id, content, complement) "
        "SELECT g.gene_id, COALESCE(g.source_id,'') || ' ' || "
        "COALESCE((SELECT GROUP_CONCAT(pi.tag_value, ' ') FROM promoter_index pi "
        "WHERE pi.gene_id = g.gene_id), '') || ' ' || g.content, "
        "COALESCE(g.complement, '') FROM genes g"
    )


def _legacy_store(path: Path, n: int) -> Genome:
    Genome(path=str(path), synonym_map={}).close()
    _to_legacy(path)
    g = Genome(path=str(path), synonym_map={})
    assert g._fts_available and not g._fts_external
    for i in range(n):
        g.upsert_doc(_doc(i), apply_gate=False)
    return g


def _doc(i: int, word: str = "original"):
    return make_gene(f"{word} body number{i}", domains=[f"dom{i}"],
                     entities=[f"ent{i}"], gene_id=f"{i:016x}")


def _fts_rows(g: Genome, gene_id: str) -> list:
    """Rows for *gene_id*, read from the FTS content table itself."""
    return [tuple(r) for r in g.conn.execute(
        "SELECT c0, c1 FROM genes_fts_content WHERE c0 = ?", (gene_id,))]


def _ops(conn: sqlite3.Connection, fn) -> int:
    """SQLite virtual-machine steps *fn* costs: a scan costs some per row."""
    count = [0]

    def tick():
        count[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        fn()
    finally:
        conn.set_progress_handler(None, 0)
    return count[0]


# ── 1. legacy FTS delete ─────────────────────────────────────────────


@pytest.mark.parametrize("operation", ["re-upsert", "delete"])
def test_legacy_fts_delete_does_not_scan(tmp_path, operation):
    cost = {}
    for n in (40, 1200):
        g = _legacy_store(tmp_path / f"s{n}.db", n)
        try:
            if operation == "re-upsert":
                def fn():
                    g.upsert_doc(_doc(7, "changed"), apply_gate=False)
            else:
                def fn():
                    g.delete_gene(_doc(7).gene_id)
            cost[n] = _ops(g.conn, fn)
        finally:
            g.close()
    assert cost[1200] < cost[40] * 2, f"{operation} cost grows with the store: {cost}"


def test_legacy_reupsert_leaves_one_row_and_same_ranking(tmp_path):
    g = _legacy_store(tmp_path / "s.db", 30)
    try:
        for i in range(0, 30, 3):
            g.upsert_doc(_doc(i, "changed"), apply_gate=False)
        for i in range(30):
            assert len(_fts_rows(g, _doc(i).gene_id)) == 1

        def ranked():
            return [
                [(r[0], round(r[1], 12)) for r in g.conn.execute(
                    "SELECT gene_id, rank FROM genes_fts WHERE genes_fts MATCH ? "
                    "ORDER BY rank, gene_id", (q,))]
                for q in ("original", "changed", "body", "number7", "dom3 OR ent4")
            ]

        after = ranked()
        assert {r[0] for r in after[1]} == {_doc(i).gene_id for i in range(0, 30, 3)}
        # Same hits and BM25 scores as an index built from scratch.
        g.conn.execute("DELETE FROM genes_fts")
        _fill_legacy(g.conn)
        g.conn.commit()
        assert ranked() == after
        g.conn.execute("INSERT INTO genes_fts(genes_fts) VALUES ('integrity-check')")
    finally:
        g.close()


def test_legacy_reupsert_clears_old_duplicates(tmp_path):
    """Stores written before 2026-07-18 can hold several rows per gene."""
    g = _legacy_store(tmp_path / "s.db", 5)
    try:
        gid = _doc(2).gene_id
        for _ in range(3):
            g.conn.execute(
                "INSERT INTO genes_fts(gene_id, content, complement) VALUES (?, 'leftover', '')",
                (gid,))
        g.conn.commit()
        g.upsert_doc(_doc(2, "changed"), apply_gate=False)
        rows = _fts_rows(g, gid)
        assert len(rows) == 1 and "changed" in rows[0][1]
    finally:
        g.close()


@pytest.mark.parametrize("gid", [
    "plain-id-01", 'quote"d id', "---", "ünï-cödé", "MixedCase", "a* OR b", "NEAR(x y)", "日本語",
])
def test_legacy_reupsert_custom_ids(tmp_path, gid):
    """Ids that tokenize oddly: the right rows go, look-alikes stay."""
    g = _legacy_store(tmp_path / "s.db", 3)
    others = [gid + "-extra", "pre " + gid, gid.swapcase() + " "]
    try:
        for i in [gid, *others]:
            g.upsert_doc(make_gene(f"first text {i}", gene_id=i), apply_gate=False)
        g.upsert_doc(make_gene("second text", gene_id=gid), apply_gate=False)
        rows = _fts_rows(g, gid)
        assert len(rows) == 1 and "second text" in rows[0][1]
        for i in others:
            assert len(_fts_rows(g, i)) == 1, i
        g.delete_gene(gid)
        assert _fts_rows(g, gid) == []
        for i in others:
            assert len(_fts_rows(g, i)) == 1, i
    finally:
        g.close()


def test_legacy_unindexed_gene_id_column_still_deletes(tmp_path):
    """A hand-built table whose gene_id is UNINDEXED cannot use the index."""
    path = tmp_path / "s.db"
    Genome(path=str(path), synonym_map={}).close()
    _to_legacy(path)
    conn = sqlite3.connect(str(path))
    conn.execute("DROP TABLE genes_fts_vocab") if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='genes_fts_vocab'").fetchone() else None
    conn.execute("DROP TABLE genes_fts")
    conn.execute(
        "CREATE VIRTUAL TABLE genes_fts USING fts5(gene_id UNINDEXED, content, complement)")
    conn.commit()
    conn.close()
    g = Genome(path=str(path), synonym_map={})
    try:
        g.upsert_doc(_doc(1), apply_gate=False)
        g.upsert_doc(_doc(1, "changed"), apply_gate=False)
        rows = _fts_rows(g, _doc(1).gene_id)
        assert len(rows) == 1 and "changed" in rows[0][1]
    finally:
        g.close()


def test_write_queue_legacy_reupsert_leaves_one_row(tmp_path):
    path = tmp_path / "s.db"
    _legacy_store(path, 3).close()
    conn = sqlite3.connect(str(path))
    gid = _doc(1).gene_id
    values = conn.execute("SELECT * FROM genes WHERE gene_id = ?", (gid,)).fetchone()
    writer = GenomeWriter(str(path), flush_interval=0.05)
    try:
        writer.submit_gene_row(values, [], (gid, "queued text", "")).result(timeout=15)
        writer.flush()
    finally:
        writer.close()
    try:
        rows = conn.execute(
            "SELECT c1 FROM genes_fts_content WHERE c0 = ?", (gid,)).fetchall()
        assert rows == [("queued text",)]
    finally:
        conn.close()


# ── 2. stats() and the write lock ────────────────────────────────────


class _Holder:
    """Another thread holds the store's write lock for HOLD_S seconds.

    It lets go by itself, so a regression fails an assertion instead of
    hanging the run.
    """

    def __init__(self, genome, body=None, hold_s: float = HOLD_S):
        self._genome, self._body, self._hold_s = genome, body, hold_s
        self._ready = threading.Event()
        self.error = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            with self._genome.deferred_commits():
                if self._body is not None:
                    self._body()
                self._ready.set()
                time.sleep(self._hold_s)
        except BaseException as exc:  # noqa: BLE001 - re-raised by __exit__
            self.error = exc
            self._ready.set()

    def __enter__(self):
        self._thread.start()
        assert self._ready.wait(10)
        return self

    def __exit__(self, *exc):
        self._thread.join(30)
        assert not self._thread.is_alive()
        if self.error is not None:
            raise self.error


@pytest.mark.parametrize("reader", ["stats", "total_genes_exact", "refresh"])
def test_readers_do_not_wait_for_the_write_lock(tmp_path, reader):
    g = Genome(path=str(tmp_path / "s.db"), synonym_map={})
    try:
        g.upsert_doc(_doc(0), apply_gate=False)
        call = {
            "stats": lambda: g.stats()["total_genes"],
            "total_genes_exact": lambda: g.total_genes(exact=True),
            "refresh": lambda: (g.refresh(), 1)[1],
        }[reader]
        with _Holder(g, lambda: g.upsert_doc(_doc(1), apply_gate=False)):
            t0 = time.perf_counter()
            seen = call()
            waited = time.perf_counter() - t0
        assert waited < MAX_LAG_S, f"{reader} waited {waited:.2f}s for the write lock"
        assert seen == 1, "must see committed rows only"
        assert g.stats()["total_genes"] == 2, "and the new row once it commits"
    finally:
        g.close()


# ── 3. routes and the event loop ─────────────────────────────────────


@pytest.fixture
def app(tmp_path, monkeypatch):
    # No upstream here; the real probe would add its timeout to /health.
    monkeypatch.setattr(
        server_mod, "_probe_upstream",
        lambda _url, timeout_s=1.0: {"reachable": True, "probe": "/", "status_code": 200})
    application = create_app(make_cymatix_config(
        genome=GenomeConfig(path=str(tmp_path / "server.db"), cold_start_threshold=5)))
    cymatix = application.state.cymatix
    cymatix.ribosome.backend = MockCompressorBackend()
    for i in range(3):
        cymatix.genome.upsert_doc(_doc(i), apply_gate=False)
    yield application
    cymatix.genome.close()


def _request(app, method, path, body=None, before=None):
    """Send one request; return (response, request seconds, loop lag)."""

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 5000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1", timeout=60,
        ) as client:
            t0 = time.perf_counter()
            task = asyncio.create_task(client.request(method, path, json=body))
            worst = 0.0
            while not task.done():
                beat = time.perf_counter()
                await asyncio.sleep(HEARTBEAT_S)
                worst = max(worst, time.perf_counter() - beat - HEARTBEAT_S)
            return await task, time.perf_counter() - t0, worst

    return asyncio.run(scenario())


def _warm(app):
    """Pay first-request imports before anything is timed."""
    _request(app, "GET", "/health")
    _request(app, "POST", "/context", {"query": "original body number1"})
    _request(app, "POST", "/context/packet", {"query": "original body number1"})
    _request(app, "POST", "/fingerprint", {"query": "original body number1"})


def test_health_answers_while_write_lock_is_held(app):
    _warm(app)
    with _Holder(app.state.cymatix.genome):
        resp, took, lag = _request(app, "GET", "/health")
    assert resp.status_code == 200
    assert resp.json()["genes"] == 3
    assert resp.json()["checks"]["genome_ready"] is True
    assert took < MAX_LAG_S, f"/health took {took:.2f}s while the write lock was held"
    assert lag < MAX_LAG_S


def test_health_answers_while_many_requests_wait_for_the_lock(app):
    """Requests stuck behind the lock must not use up /health's threads."""
    _warm(app)

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 5000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1", timeout=60,
        ) as client:
            stuck = [
                asyncio.create_task(client.post("/admin/checkpoint")) for _ in range(60)
            ]
            await asyncio.sleep(0.2)
            t0 = time.perf_counter()
            resp = await client.get("/health")
            took = time.perf_counter() - t0
            waiting = sum(not t.done() for t in stuck)
            await asyncio.gather(*stuck)
            return resp, took, waiting

    with _Holder(app.state.cymatix.genome, hold_s=2 * HOLD_S):
        resp, took, waiting = asyncio.run(scenario())
    assert resp.status_code == 200
    assert waiting == 60, "the other requests were meant to be waiting"
    assert took < MAX_LAG_S, f"/health took {took:.2f}s behind waiting requests"


# /admin/compact also runs off the loop; it is not listed because it answers 500
# for a reason of its own (it passes compact_genome() arguments that are gone).
ROUTES_THAT_TAKE_THE_LOCK = [
    ("GET", "/stats", None),
    ("GET", "/admin/genome", None),
    ("GET", "/admin/config-dump", None),
    ("POST", "/admin/refresh", None),
    ("POST", "/admin/reload", None),
    ("POST", "/admin/checkpoint", None),
    ("POST", "/admin/compact-pki", None),
    ("POST", "/admin/kv-backfill", None),
    ("POST", "/admin/vacuum", None),
    ("POST", "/admin/genes/tombstone", {"source_id": "nowhere.md"}),
    ("POST", "/context", {"query": "original body number1"}),
    ("POST", "/context/packet", {"query": "original body number1"}),
    ("POST", "/context/refresh-plan", {"query": "original body number1"}),
    ("POST", "/fingerprint", {"query": "original body number1"}),
    ("GET", "/debug/preview?query=original+body", None),
    ("POST", "/ingest", {"content": "a new note about locks"}),
    ("POST", "/sessions/register", {"party_id": "party@local", "handle": "tester"}),
    ("POST", "/sessions/nobody/announce", {"model_id": "m"}),
    ("POST", "/sessions/nobody/heartbeat", None),
    ("POST", "/hitl/emit", {"pause_type": "permission_prompt", "party_id": "party@local"}),
]


@pytest.mark.parametrize("method,path,body", ROUTES_THAT_TAKE_THE_LOCK,
                         ids=[r[1].split("?")[0] for r in ROUTES_THAT_TAKE_THE_LOCK])
def test_waiting_route_does_not_block_the_loop(app, method, path, body):
    _warm(app)
    with _Holder(app.state.cymatix.genome):
        resp, _took, lag = _request(app, method, path, body)
    assert resp.status_code < 500, resp.text
    assert lag < MAX_LAG_S, f"{method} {path} blocked the event loop for {lag:.2f}s"


@pytest.mark.parametrize("path,owner,method_name", [
    ("/health", "genome", "stats"),
    ("/health/history", "genome", "health_history"),
    (f"/genes/{1:016x}", "genome", "get_doc"),
    (f"/documents/{1:016x}", "genome", "get_doc"),
    ("/sessions", "registry", "list_participants"),
    ("/sessions/tester/recent", "registry", "get_recent_by_handle"),
    ("/hitl/recent", "registry", "get_hitl_events"),
])
def test_slow_store_read_does_not_block_the_loop(app, monkeypatch, path, owner, method_name):
    _warm(app)
    target = app.state.cymatix.genome if owner == "genome" else app.state.registry
    real = getattr(target, method_name)

    def slow(*args, **kwargs):
        time.sleep(HOLD_S)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, method_name, slow)
    resp, took, lag = _request(app, "GET", path)
    assert resp.status_code == 200, resp.text
    assert took >= HOLD_S, "the slow call was not used"
    assert lag < MAX_LAG_S, f"GET {path} blocked the event loop for {lag:.2f}s"


def test_context_label_log_does_not_block_the_loop(app, monkeypatch):
    """/context logs its CWoLa row under the write lock after the pipeline."""
    from cymatix_context.identity import cwola

    _warm(app)
    real = cwola.log_query
    calls = []

    def slow(*args, **kwargs):
        calls.append(1)
        time.sleep(HOLD_S)
        return real(*args, **kwargs)

    monkeypatch.setattr(cwola, "log_query", slow)
    resp, _took, lag = _request(app, "POST", "/context", {"query": "original body number1"})
    assert resp.status_code == 200 and calls
    assert lag < MAX_LAG_S, f"/context blocked the event loop for {lag:.2f}s"


@pytest.mark.parametrize("path", [
    f"/context/expand?gene_id={1:016x}", "/session/some-session/manifest",
])
def test_session_read_does_not_block_the_loop(app, monkeypatch, path):
    from cymatix_context.identity import session_delivery
    from cymatix_context.retrieval import expand

    _warm(app)

    def slow(real):
        def call(*args, **kwargs):
            time.sleep(HOLD_S)
            return real(*args, **kwargs)
        return call

    monkeypatch.setattr(expand, "expand_neighbors", slow(expand.expand_neighbors))
    monkeypatch.setattr(
        session_delivery, "session_manifest", slow(session_delivery.session_manifest))
    resp, took, lag = _request(app, "GET", path)
    assert resp.status_code == 200, resp.text
    assert took >= HOLD_S
    assert lag < MAX_LAG_S, f"GET {path} blocked the event loop for {lag:.2f}s"
