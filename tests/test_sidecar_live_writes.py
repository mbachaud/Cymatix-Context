"""Writes after a sidecar build must not turn the Tantivy path off.

``storage/ddl.py`` logs every changed document in ``sidecar_delta``; queries
keep reading the stamped ``<db>.tantivy`` with those documents masked and
scored from an in-memory overlay (main-index statistics), and the server's
``SidecarRefresher`` rebuilds existing sidecars once writes go quiet.
"""
from __future__ import annotations

import os
import sqlite3
import threading

import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.storage.sidecars import build_all_sidecars, build_bm25_index
from tests.conftest import make_gene
from tests.test_native_authority import _need_native


def _need_overlay():
    _need_native()
    if not native.has("Bm25Overlay"):
        pytest.fail("cymatix_native without Bm25Overlay; rebuild the extension")


def _store(path, **kw):
    return KnowledgeStore(str(path), cover_index_autobuild=False, **kw)


def _add(store, gid, content, domains=("misc",), source_id=None):
    g = make_gene(gene_id=gid, content=content, domains=list(domains))
    if source_id is not None:
        g.source_id = source_id
    store.upsert_doc(g)


def _seed(store, n=40):
    for i in range(n):
        _add(store, f"g{i:03d}", f"widget report number {i} about turbine blade {i % 7}")


def _search(store, terms, limit=100):
    """BM25 hits the way the query path gets them; None = FTS5 fallback."""
    src = store._tantivy_source(store.path)
    return None if src is None else store._tantivy_search(src, list(terms), limit)


def _state(path):
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT gen, dirty FROM tagidx_state").fetchone()
    finally:
        c.close()


@pytest.fixture
def built(tmp_path):
    _need_overlay()
    path = tmp_path / "s.db"
    store = _store(path)
    _seed(store)
    rep = build_all_sidecars(str(path))
    assert not rep["errors"], rep
    yield path, store
    store.close()


# ── serving after writes ────────────────────────────────────────────────

def test_insert_keeps_tantivy_and_finds_the_new_document(built):
    path, store = built
    before = _search(store, ["turbine"])
    _add(store, "new1", "zebra quartz turbine memo")
    assert _state(path)[1] == 1  # the tag index is still correctly marked dirty
    hits = _search(store, ["zebra", "quartz"])
    assert hits is not None, "fell back to FTS5 after one insert"
    assert [g for g, _ in hits] == ["new1"]
    after = dict(_search(store, ["turbine"]))
    assert "new1" in after
    # Existing documents keep their exact scores.
    assert {g: s for g, s in after.items() if g != "new1"} == dict(before)


def test_query_docs_uses_the_overlay_not_fts5(built, monkeypatch):
    _path, store = built
    _add(store, "new1", "zebra quartz memo", domains=["zebra"])
    calls = []
    real = store._tantivy_search
    monkeypatch.setattr(
        store, "_tantivy_search",
        lambda *a, **k: calls.append(1) or real(*a, **k), raising=True)
    docs = store.query_docs(domains=["zebra"], entities=[], max_genes=4)
    assert docs and docs[0].gene_id == "new1"
    assert calls


def test_replaced_document_serves_only_its_new_text(built):
    _path, store = built
    _add(store, "g003", "completely rewritten about marmalade")
    assert [g for g, _ in _search(store, ["marmalade"])] == ["g003"]
    assert "g003" not in dict(_search(store, ["turbine"]))


def test_second_edit_of_the_same_document_is_seen(built):
    _path, store = built
    _add(store, "new1", "first version marmalade")
    assert _search(store, ["marmalade"])
    _add(store, "new1", "second version persimmon")
    assert _search(store, ["marmalade"]) == []
    assert [g for g, _ in _search(store, ["persimmon"])] == ["new1"]


def test_in_place_content_update_is_seen(built):
    """UPDATE OF content never marked the sidecars dirty, so it was served stale."""
    _path, store = built
    store.conn.execute("UPDATE genes SET content = 'persimmon only', complement = '' WHERE gene_id = 'g004'")
    store.conn.commit()
    assert [g for g, _ in _search(store, ["persimmon"])] == ["g004"]
    assert "g004" not in dict(_search(store, ["turbine"]))


def test_metadata_update_is_not_a_change(built):
    _path, store = built
    store.conn.execute("UPDATE genes SET last_seen = 1.0, content = content")
    store.conn.commit()
    assert store.conn.execute("SELECT COUNT(*) FROM sidecar_delta").fetchone()[0] == 0


def test_deleted_document_disappears_and_the_page_stays_full(built):
    _path, store = built
    top = [g for g, _ in _search(store, ["turbine"], 5)]
    store.conn.execute("DELETE FROM genes WHERE gene_id = ?", (top[0],))
    store.conn.commit()
    got = [g for g, _ in _search(store, ["turbine"], 5)]
    assert top[0] not in got
    assert len(got) == 5
    assert got[:4] == top[1:]


def test_overlay_scores_match_a_rebuild_up_to_statistics(built):
    """New documents score on the main index's scale, so they rank as a rebuild would."""
    path, store = built
    _add(store, "new1", "turbine turbine blade")
    live = _search(store, ["turbine", "blade"], 100)
    store.close()
    build_bm25_index(str(path))
    s2 = _store(path)
    try:
        rebuilt = _search(s2, ["turbine", "blade"], 100)
    finally:
        s2.close()
    assert live[0][0] == rebuilt[0][0] == "new1"
    assert {g for g, _ in live} == {g for g, _ in rebuilt}
    lv, rb = dict(live), dict(rebuilt)
    for g in lv:
        assert lv[g] == pytest.approx(rb[g], rel=0.10)


def test_v1_sidecar_overlay(tmp_path):
    _need_overlay()
    path = tmp_path / "v1.db"
    store = _store(path)
    try:
        _seed(store, 10)
        build_bm25_index(str(path), schema="v1")
        _add(store, "new1", "zebra quartz memo")
        assert [g for g, _ in _search(store, ["zebra"])] == ["new1"]
    finally:
        store.close()


def test_writes_from_another_connection_are_seen(built):
    path, store = built
    assert _search(store, ["zebra"]) == []
    other = _store(path)
    try:
        _add(other, "new1", "zebra quartz memo")
    finally:
        other.close()
    assert [g for g, _ in _search(store, ["zebra"])] == ["new1"]


# ── when the old index must NOT be used ─────────────────────────────────

def test_too_many_changes_fall_back(built, monkeypatch):
    _path, store = built
    monkeypatch.setattr("cymatix_context.storage.sidecars.OVERLAY_MAX_DOCS", 3)
    for i in range(3):
        _add(store, f"n{i}", f"zebra {i}")
    assert _search(store, ["zebra"]) is not None
    _add(store, "n3", "zebra 3")
    assert _search(store, ["zebra"]) is None


def test_store_dirty_before_tracking_existed_falls_back(built):
    """Changes made before the log was installed are unknown."""
    path, store = built
    store.close()
    c = sqlite3.connect(str(path))
    for (name,) in c.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND name LIKE 'trg_sidecar_delta_%'").fetchall():
        c.execute(f"DROP TRIGGER {name}")
    c.execute("DROP TABLE sidecar_delta")
    c.execute("DROP TABLE sidecar_delta_state")
    c.execute("UPDATE tagidx_state SET dirty = 1")
    c.commit()
    c.close()
    s2 = _store(path)
    try:
        assert _search(s2, ["turbine"]) is None
        build_all_sidecars(str(path))
        assert _search(s2, ["turbine"])
        _add(s2, "new1", "zebra")
        assert [g for g, _ in _search(s2, ["zebra"])] == ["new1"]
    finally:
        s2.close()


def test_clean_store_upgrade_keeps_serving(built):
    path, store = built
    store.close()
    c = sqlite3.connect(str(path))
    for (name,) in c.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND name LIKE 'trg_sidecar_delta_%'").fetchall():
        c.execute(f"DROP TRIGGER {name}")
    c.execute("DROP TABLE sidecar_delta")
    c.execute("DROP TABLE sidecar_delta_state")
    c.commit()
    c.close()
    s2 = _store(path)
    try:
        assert _search(s2, ["turbine"])
        _add(s2, "new1", "zebra")
        assert [g for g, _ in _search(s2, ["zebra"])] == ["new1"]
    finally:
        s2.close()


def test_never_built_store_logs_nothing(tmp_path):
    store = _store(tmp_path / "n.db")
    try:
        _seed(store, 5)
        assert store.conn.execute("SELECT COUNT(*) FROM sidecar_delta").fetchone()[0] == 0
    finally:
        store.close()


# ── rebuilds ────────────────────────────────────────────────────────────

def test_rebuild_absorbs_and_prunes_the_log(built):
    path, store = built
    _add(store, "new1", "zebra quartz memo")
    assert _search(store, ["zebra"])
    rep = build_all_sidecars(str(path))
    assert not rep["errors"], rep
    assert store.conn.execute("SELECT COUNT(*) FROM sidecar_delta").fetchone()[0] == 0
    assert [g for g, _ in _search(store, ["zebra"])] == ["new1"]


def test_tag_index_only_rebuild_keeps_the_bm25_log(built):
    path, store = built
    _add(store, "new1", "zebra quartz memo")
    rep = build_all_sidecars(str(path), build_tantivy=False)
    assert not rep["errors"], rep
    assert _state(path)[1] == 0
    assert [g for g, _ in _search(store, ["zebra"])] == ["new1"]


def test_rebuild_while_queries_run(built):
    """The swap must succeed with this process's readers busy (Windows mmaps)."""
    path, store = built
    stop, errors, misses = threading.Event(), [], []

    def reader():
        try:
            while not stop.is_set():
                if not store.query_docs(domains=["turbine"], entities=[], max_genes=4):
                    misses.append(1)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for i in range(4):
            _add(store, f"new{i}", f"zebra {i}")
            rep = build_all_sidecars(str(path), num_threads=1, heap_mb=64)
            assert not rep["errors"], rep
    finally:
        stop.set()
        for t in threads:
            t.join(30)
    assert not errors and not misses
    assert len(_search(store, ["zebra"])) == 4


# ── background refresh ──────────────────────────────────────────────────

class _Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def _refresher(store, clock, **kw):
    from cymatix_context.storage.sidecar_refresh import SidecarRefresher
    return SidecarRefresher(lambda: store, quiet_s=30.0, clock=clock, **kw)


def test_refresher_waits_for_quiet_then_rebuilds(built):
    path, store = built
    clock = _Clock()
    r = _refresher(store, clock)
    assert r.tick() is None  # clean store
    _add(store, "new1", "zebra quartz memo")
    assert r.tick() is None  # change seen, not quiet yet
    clock.t += 20
    _add(store, "new2", "zebra second memo")
    assert r.tick() is None  # a new write restarts the wait
    clock.t += 20
    assert r.tick() is None
    clock.t += 15
    rep = r.tick()
    assert rep and not rep["errors"]
    assert _state(path)[1] == 0
    assert {g for g, _ in _search(store, ["zebra"])} == {"new1", "new2"}


def test_refresher_rebuilds_only_the_tag_index_for_a_small_change(built):
    path, store = built
    clock = _Clock()
    r = _refresher(store, clock)
    _add(store, "new1", "zebra quartz memo")  # 1 of 41 documents
    r.tick()
    clock.t += 31
    rep = r.tick()
    assert rep["tagidx"] and rep["tantivy"] is None


def test_refresher_never_creates_a_missing_sidecar(tmp_path):
    _need_overlay()
    path = tmp_path / "plain.db"
    store = _store(path)
    try:
        _seed(store, 5)
        clock = _Clock()
        r = _refresher(store, clock)
        r.tick()
        clock.t += 1000
        assert r.tick() is None
        assert not os.path.exists(f"{path}.tantivy")
        assert not os.path.exists(f"{path}.tagidx")
    finally:
        store.close()


def test_refresher_skips_a_read_only_store(built):
    _path, store = built
    clock = _Clock()
    r = _refresher(store, clock)
    _add(store, "new1", "zebra")
    store.read_only = True
    r.tick()
    clock.t += 1000
    assert r.tick() is None


def test_refresher_backs_off_after_a_failure(built, monkeypatch):
    _path, store = built
    clock = _Clock()
    r = _refresher(store, clock)
    calls = []
    monkeypatch.setattr(
        "cymatix_context.storage.sidecar_refresh.build_all_sidecars",
        lambda *a, **k: calls.append(1) or {"errors": [{"sidecar": "tagidx", "error": "x"}]})
    _add(store, "new1", "zebra")
    r.tick()
    clock.t += 31
    r.tick()
    r.tick()
    assert len(calls) == 1
    clock.t += 59
    r.tick()
    assert len(calls) == 1
    # A quick failure (a write landed during the build) is retried soon.
    clock.t += 5
    r.tick()
    assert len(calls) == 2


def test_build_removes_leftovers_of_a_killed_build(built):
    path, _store_ = built
    old, new = f"{path}.tantivy.tmp-999991", f"{path}.tantivy.tmp-999992"
    for d in (old, new):
        os.makedirs(d)
    long_ago = os.path.getmtime(old) - 7 * 3600
    os.utime(old, (long_ago, long_ago))
    rep = build_all_sidecars(str(path), num_threads=1, heap_mb=64)
    assert not rep["errors"], rep
    assert not os.path.exists(old)
    assert os.path.exists(new)  # may belong to a build running elsewhere


def test_server_starts_and_stops_the_refresher(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from cymatix_context.config import CymatixConfig
    from cymatix_context.server import create_app

    cfg = CymatixConfig()
    cfg.genome.path = str(tmp_path / "srv.db")
    assert cfg.ingestion.sidecar_refresh_quiet_s == 30.0
    app = create_app(cfg)
    with TestClient(app):
        r = app.state.sidecar_refresher
        assert r is not None and r.thread.is_alive()
    assert not r.thread.is_alive()

    cfg2 = CymatixConfig()
    cfg2.genome.path = str(tmp_path / "srv2.db")
    cfg2.ingestion.sidecar_refresh_quiet_s = 0
    assert create_app(cfg2).state.sidecar_refresher is None
