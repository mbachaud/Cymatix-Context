"""Authority head index: identical boosts from a narrow index (#552 follow-up).

``_apply_authority_boosts`` reads the full ``source_id`` plus short heads of
``promoter`` and ``epigenetics`` (``storage.ddl.AUTHORITY_*_SQL``) instead of
the whole JSON columns, and re-reads in full any row whose heads do not
settle the answer. ``idx_genes_authority`` indexes exactly those heads, so on
a large store the fetch never touches the big rows.

Contract pinned here: every output (scores, rerank maps, tier contributions,
and their insertion order) equals the legacy full-row computation, with the
index present or absent, native kernel on or off, selectivity on or off.
"""
from __future__ import annotations

import itertools
import sqlite3
from types import SimpleNamespace

import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import (
    KnowledgeStore,
    _authority_head_boost,
    _authority_row_boost,
    _iter_in_batches,
)
from cymatix_context.storage import ddl

from tests.test_native_authority import (
    NOW, WINDOW, _EPIS, _PROMOTERS, _SOURCES, _epi, _need_native, _prom,
)

# Heads cut short, non-text column values, and huge lists: the cases where
# the head must NOT decide (or must decide exactly like the full value).
_LONG_DOMAINS = '{"domains":[' + ",".join(f'"d{i}"' for i in range(300)) + ',"fusion"]}'
_EXTRA_PROMOTERS = [
    _LONG_DOMAINS,
    _prom(["fusion"] + ["x" * 40 for _ in range(30)]),
    b'{"domains":["fusion"]}', 7, 0,
]
_EXTRA_EPIS = [
    '{"created_at":' + "1" * 40 + "}",              # token ends past the head
    '{"created_at":1799999990.1234567890123456789012345,"x":1}',
    '{"created_at":17999999' + "0" * 26 + "}",        # terminator exactly at 48
    b'{"created_at":1799999990}', 0, 1799999990,
]
PROMOTERS = _PROMOTERS + _EXTRA_PROMOTERS
EPIS = _EPIS + _EXTRA_EPIS
TERMS = [["Fusion", "rank"], ["fusion"], [], ["x"], ["café"], ["d299", "src"]]


def _rows():
    return [
        (f"g{i:05d}", s, p, e)
        for i, (s, p, e) in enumerate(itertools.product(_SOURCES, PROMOTERS, EPIS))
    ]


def _db(with_index: bool) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    # No declared type on the value columns: blobs and integers stay as-is.
    con.execute(
        "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)")
    con.executemany("INSERT INTO genes VALUES (?,?,?,?)", _rows())
    if with_index:
        con.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    return con


def _selectivity(con):
    """Same weight as _apply_authority_boosts' _term_selectivity."""
    total = con.execute("SELECT COUNT(*) FROM genes").fetchone()[0]

    def w(term):
        hits = con.execute(
            "SELECT COUNT(*) FROM genes WHERE lower(source_id) LIKE ?", (f"%{term}%",)
        ).fetchone()[0]
        frac = hits / total
        return 0.0 if frac >= 0.5 else max(0.0, 1.0 - (frac / 0.5))

    return w


def _legacy(con, scores, terms, selectivity=False):
    """The pre-index computation: full rows, reference boost, in row order."""
    lower = [t.lower() for t in terms]
    tw = _selectivity(con) if selectivity else None
    add, contrib, by_class = {}, {}, {}
    rows = []
    for ph, b in _iter_in_batches(list(scores)):
        rows.extend(con.execute(
            f"SELECT gene_id, source_id, promoter, epigenetics FROM genes WHERE gene_id IN ({ph})",
            b).fetchall())
    for r in rows:
        boost = _authority_row_boost(r[1], r[2], r[3], lower, NOW, WINDOW, term_weight=tw)
        if boost > 0:
            gid = r[0]
            scores[gid] += boost
            add[gid] = add.get(gid, 0.0) + boost
            a = by_class.setdefault("authority", {})
            a[gid] = a.get(gid, 0.0) + boost
            contrib.setdefault(gid, {})["authority"] = (
                contrib.get(gid, {}).get("authority", 0.0) + boost)
    return scores, add, contrib, by_class


def _new(con, scores, terms, monkeypatch, selectivity=False):
    monkeypatch.setattr("time.time", lambda: NOW)
    add, contrib, by_class = {}, {}, {}
    fake = SimpleNamespace(_authority_path_selectivity=selectivity, read_conn=con)
    KnowledgeStore._apply_authority_boosts(
        fake, con.cursor(), scores, terms,
        rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class)
    monkeypatch.undo()
    return scores, add, contrib, by_class


def _ordered(out):
    scores, add, contrib, by_class = out
    return (list(scores.items()), list(add.items()),
            [(k, list(v.items())) for k, v in contrib.items()],
            [(k, list(v.items())) for k, v in by_class.items()])


def _native_off(monkeypatch):
    monkeypatch.setattr(native, "authority_boosts", lambda *a, **k: None)


# ── row level ───────────────────────────────────────────────────────


@pytest.mark.parametrize("terms", TERMS)
def test_head_boost_equals_reference_whenever_it_decides(terms):
    con = _db(with_index=False)
    lower = [t.lower() for t in terms]
    heads = {
        r[0]: (r[1], r[2], r[3])
        for r in con.execute(
            "SELECT gene_id, " + ddl.AUTHORITY_SOURCE_SQL + ", "
            + ddl.AUTHORITY_PROMOTER_HEAD_SQL + ", " + ddl.AUTHORITY_EPI_HEAD_SQL
            + " FROM genes")
    }
    decided = undecided = 0
    for gid, s, p, e in _rows():
        h = _authority_head_boost(*heads[gid], lower, NOW, WINDOW)
        if h is None:
            undecided += 1
            continue
        decided += 1
        assert h == _authority_row_boost(s, p, e, lower, NOW, WINDOW), (s, p, e, heads[gid])
    assert decided and undecided  # both paths are exercised


def test_heads_decide_model_serialized_rows():
    """Guard: real rows are settled from the heads, not re-read in full."""
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)")
    con.executemany("INSERT INTO genes VALUES (?,?,?,?)", [
        (f"g{i}", f"repo/src/mod_{i}.py",
         _prom(["fusion", f"d{i}", "rank"] + [f"extra{j}" for j in range(i % 9)], entities=["E"]),
         _epi(NOW - i * 3600.0, access_count=i, recent_accesses=[NOW] * (i % 5)))
        for i in range(200)])
    rows = con.execute(
        "SELECT " + ddl.AUTHORITY_SOURCE_SQL + ", " + ddl.AUTHORITY_PROMOTER_HEAD_SQL
        + ", " + ddl.AUTHORITY_EPI_HEAD_SQL + " FROM genes").fetchall()
    assert all(
        _authority_head_boost(*r, ["fusion", "mod_7"], NOW, WINDOW) is not None for r in rows)


# ── whole call ──────────────────────────────────────────────────────


@pytest.mark.parametrize("with_index", [False, True])
@pytest.mark.parametrize("terms", TERMS)
def test_apply_identical_to_legacy(monkeypatch, with_index, terms):
    _native_off(monkeypatch)
    con = _db(with_index)
    want = _legacy(con, {r[0]: 1.0 for r in _rows()}, terms)
    got = _new(con, {r[0]: 1.0 for r in _rows()}, terms, monkeypatch)
    assert _ordered(got) == _ordered(want)


@pytest.mark.parametrize("with_index", [False, True])
def test_apply_identical_to_legacy_with_selectivity(monkeypatch, with_index):
    _native_off(monkeypatch)
    con = _db(with_index)
    terms = ["fusion", "src"]
    want = _legacy(con, {r[0]: 1.0 for r in _rows()}, terms, selectivity=True)
    got = _new(con, {r[0]: 1.0 for r in _rows()}, terms, monkeypatch, selectivity=True)
    assert _ordered(got) == _ordered(want)


@pytest.mark.parametrize("with_index", [False, True])
def test_apply_identical_to_legacy_native_on(monkeypatch, with_index):
    _need_native()
    con = _db(with_index)
    for terms in TERMS:
        want = _legacy(con, {r[0]: 1.0 for r in _rows()}, terms)
        got = _new(con, {r[0]: 1.0 for r in _rows()}, terms, monkeypatch)
        assert _ordered(got) == _ordered(want), terms


def test_candidates_missing_from_genes_are_ignored(monkeypatch):
    _native_off(monkeypatch)
    con = _db(with_index=True)
    scores = {"nope": 1.0, "g00001": 1.0}
    want = _legacy(con, dict(scores), ["fusion"])
    got = _new(con, dict(scores), ["fusion"], monkeypatch)
    assert _ordered(got) == _ordered(want)


def test_index_dropped_after_check_falls_back(monkeypatch):
    """A concurrent DROP INDEX between the check and the fetch is harmless."""
    _native_off(monkeypatch)
    con = _db(with_index=True)
    want = _legacy(con, {r[0]: 1.0 for r in _rows()}, ["fusion"])

    class DropOnFirstHint:
        def __init__(self, cur):
            self._cur, self._dropped = cur, False

        def execute(self, sql, *a):
            if "INDEXED BY" in sql and not self._dropped:
                self._dropped = True
                con.execute(f"DROP INDEX {ddl.GENES_AUTHORITY_INDEX}")
            return self._cur.execute(sql, *a)

    monkeypatch.setattr("time.time", lambda: NOW)
    scores = {r[0]: 1.0 for r in _rows()}
    add, contrib, by_class = {}, {}, {}
    fake = SimpleNamespace(_authority_path_selectivity=False, read_conn=con)
    KnowledgeStore._apply_authority_boosts(
        fake, DropOnFirstHint(con.cursor()), scores, ["fusion"],
        rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class)
    assert _ordered((scores, add, contrib, by_class)) == _ordered(want)


# ── index shape ─────────────────────────────────────────────────────


def _plan(con, sql, args=()):
    return " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql, args))


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 41, 0),
                    reason="indexed expressions cover queries from SQLite 3.41")
def test_authority_fetch_is_answered_from_the_index():
    from cymatix_context.knowledge_store import _authority_head_select

    con = _db(with_index=True)
    plan = _plan(con, _authority_head_select(True) + "?,?)", ("g00001", "g00002"))
    # Covering observed on SQLite 3.49.1 (Windows CI) and 3.50.4 (local); the
    # older Ubuntu CI SQLite SEARCHes the index but reads the row. Below the
    # lowest version seen covering, require the index SEARCH only.
    want = "COVERING INDEX" if sqlite3.sqlite_version_info >= (3, 49, 1) else "INDEX"
    assert f"{want} {ddl.GENES_AUTHORITY_INDEX}" in plan, (sqlite3.sqlite_version, plan)
    assert "SCAN" not in plan, (sqlite3.sqlite_version, plan)


def test_index_never_covers_plain_column_queries(tmp_path):
    """Unordered scans elsewhere must keep their plans (and row order)."""
    store = KnowledgeStore(str(tmp_path / "g.db"))
    try:
        con = store.conn
        before = {}
        queries = [
            "SELECT gene_id FROM genes",
            "SELECT source_id FROM genes",
            "SELECT gene_id, source_id FROM genes",
            "SELECT gene_id, source_id FROM genes WHERE source_id LIKE '%a%'",
            "SELECT COUNT(*) FROM genes",
            "SELECT gene_id, promoter FROM genes",
            "SELECT gene_id, epigenetics FROM genes",
        ]
        for q in queries:
            before[q] = _plan(con, q)
        con.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
        for q in queries:
            assert _plan(con, q) == before[q], q
    finally:
        store.close()


# ── build plumbing ──────────────────────────────────────────────────


def test_cover_indexes_include_authority_index():
    names = [n for n, _ in ddl.GENES_COVER_INDEXES]
    assert names == [ddl.GENES_COVER_INDEX, ddl.GENES_AUTHORITY_INDEX]


def test_cover_build_creates_both_and_exists_needs_both(tmp_path):
    import threading

    db = tmp_path / "g.db"
    KnowledgeStore(str(db), cover_index_autobuild=False).close()
    con = sqlite3.connect(str(db))
    con.execute(ddl.GENES_COVER_INDEX_SQL)  # an older store: only the first
    con.commit()
    assert not ddl._cover_index_exists(con)
    con.close()
    assert ddl._run_cover_index_build(str(db), threading.Event()) is True
    con = sqlite3.connect(str(db))
    try:
        assert ddl._cover_index_exists(con)
        assert ddl._index_exists(con, ddl.GENES_AUTHORITY_INDEX)
    finally:
        con.close()


def test_migration_script_builds_authority_index(tmp_path):
    from scripts.migrate_genes_cover_index import migrate

    db = tmp_path / "g.db"
    KnowledgeStore(str(db), cover_index_autobuild=False).close()
    rep = migrate(db)
    assert rep["status"] == "created"
    con = sqlite3.connect(str(db))
    try:
        assert ddl._index_exists(con, ddl.GENES_AUTHORITY_INDEX)
        assert ddl._index_exists(con, ddl.GENES_COVER_INDEX)
    finally:
        con.close()
    assert migrate(db)["status"] == "already_present"
