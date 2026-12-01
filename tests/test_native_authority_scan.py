"""Native authority scan: SQLite read + scoring in Rust (#552 prototype).

``cymatix_native.authority_scan`` opens its own read-only connection to the
store file, runs the same index-only head query in the same 500-id batches,
scores each row with the exact kernel and returns only the rows that matter:
``(row position, gene_id, boost)`` for a positive boost, ``(pos, gene_id,
None)`` where Python must decide. Python never builds the other rows.

Contract pinned here: whole-call outputs (values and insertion order) equal
the legacy full-row computation; the scan is really used when it can be;
every reason it cannot (no index, selectivity, replica, error) falls back to
the Python path with identical results.
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.storage import ddl

from tests.test_authority_head_index import TERMS, _legacy, _ordered, _rows
from tests.test_native_authority import NOW, _need_native


def _file_db(tmp_path, with_index=True):
    path = str(tmp_path / "g.db")
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)")
    con.executemany("INSERT INTO genes VALUES (?,?,?,?)", _rows())
    if with_index:
        con.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    con.commit()
    con.close()
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    return path, ro


def _fake(path, con, **kw):
    base = dict(path=path, read_conn=con, _authority_path_selectivity=False,
                _replication_mgr=None, _reader_fit_size=None,
                _sqlite_plan=SimpleNamespace(reader_cache_size=-65536))
    base.update(kw)
    return SimpleNamespace(**base)


def _apply(fake, con, terms, monkeypatch, spy=None):
    monkeypatch.setattr("time.time", lambda: NOW)
    if spy is not None:
        real = native.authority_scan

        def wrapped(*a, **k):
            out = real(*a, **k)
            spy.append(out)
            return out

        monkeypatch.setattr(native, "authority_scan", wrapped)
    scores = {r[0]: 1.0 for r in _rows()}
    add, contrib, by_class = {}, {}, {}
    KnowledgeStore._apply_authority_boosts(
        fake, con.cursor(), scores, terms,
        rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class)
    monkeypatch.undo()
    return scores, add, contrib, by_class


def _want(con, terms):
    return _ordered(_legacy(con, {r[0]: 1.0 for r in _rows()}, terms))


def test_shim_returns_none_without_native(monkeypatch):
    monkeypatch.setattr(native, "_mod", None)
    assert native.authority_scan("x.db", "SELECT", ["a"], [], NOW, 1.0, -2000, 500) is None


@pytest.mark.parametrize("terms", TERMS)
def test_scan_identical_to_legacy(tmp_path, monkeypatch, terms):
    _need_native()
    path, con = _file_db(tmp_path)
    spy: list = []
    got = _apply(_fake(path, con), con, terms, monkeypatch, spy=spy)
    assert _ordered(got) == _want(con, terms)
    assert spy and spy[0] is not None  # the Rust path actually ran


def test_scan_returns_only_rows_that_matter(tmp_path):
    _need_native()
    from cymatix_context.knowledge_store import _authority_head_select

    path, con = _file_db(tmp_path)
    ids = [r[0] for r in _rows()]
    hits = native.authority_scan(path, _authority_head_select(True), ids,
                                 ["fusion", "rank"], NOW, 48 * 3600.0, -65536, 500)
    assert hits is not None and 0 < len(hits) < len(ids)
    positions = [h[0] for h in hits]
    assert positions == sorted(positions) and len(set(positions)) == len(positions)
    assert all(h[2] is None or h[2] > 0 for h in hits)
    assert any(h[2] is None for h in hits)  # adversarial rows go back to Python


def test_no_index_skips_scan(tmp_path, monkeypatch):
    _need_native()
    path, con = _file_db(tmp_path, with_index=False)
    spy: list = []
    got = _apply(_fake(path, con), con, ["fusion"], monkeypatch, spy=spy)
    assert not spy
    assert _ordered(got) == _want(con, ["fusion"])


def test_selectivity_skips_scan(tmp_path, monkeypatch):
    _need_native()
    path, con = _file_db(tmp_path)
    spy: list = []
    _apply(_fake(path, con, _authority_path_selectivity=True), con, ["fusion"],
           monkeypatch, spy=spy)
    assert not spy


def test_replica_and_memory_stores_skip_scan(tmp_path, monkeypatch):
    _need_native()
    path, con = _file_db(tmp_path)
    for fake in (_fake(path, con, _replication_mgr=object()), _fake(":memory:", con),
                 _fake(None, con)):
        spy: list = []
        got = _apply(fake, con, ["fusion"], monkeypatch, spy=spy)
        assert not spy
        assert _ordered(got) == _want(con, ["fusion"])


def test_scan_error_falls_back(tmp_path, monkeypatch):
    _need_native()
    path, con = _file_db(tmp_path)
    monkeypatch.setattr(native, "authority_scan", lambda *a, **k: None)
    got = _apply(_fake(path, con), con, ["fusion", "rank"], monkeypatch)
    assert _ordered(got) == _want(con, ["fusion", "rank"])


def test_store_close_releases_scan_connections(tmp_path):
    """After close, the store file can be deleted (Windows refuses while open)."""
    _need_native()
    import os

    from cymatix_context.knowledge_store import _authority_head_select

    path = str(tmp_path / "store.db")
    KnowledgeStore(path, cover_index_autobuild=False).close()
    c = sqlite3.connect(path)
    c.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    c.commit()
    c.close()
    store = KnowledgeStore(path, read_only=True, cover_index_autobuild=False)
    assert native.authority_scan(path, _authority_head_select(True), ["g00001"], ["x"],
                                 NOW, 1.0, -2000, 500) == []  # opened a pooled connection
    store.close()
    for suffix in ("-wal", "-shm", ""):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)  # PermissionError on Windows if a handle leaked
    assert not os.path.exists(path)


def test_bad_path_returns_none(tmp_path):
    _need_native()
    from cymatix_context.knowledge_store import _authority_head_select

    got = native.authority_scan(str(tmp_path / "missing.db"), _authority_head_select(True),
                                ["a"], ["x"], NOW, 1.0, -2000, 500)
    assert got is None
