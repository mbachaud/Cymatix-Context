"""Access-rate tiebreaker answered from idx_genes_authority (#552 follow-up).

The tiebreaker drops every candidate whose epigenetics contains
``"recent_accesses":[]`` before parsing (they can never earn a bonus). That
filter used to read each candidate's full epigenetics JSON. The authority
index now also holds ``instr(epigenetics, '"recent_accesses":[]')``: an exact
occurrence implies the original ``NOT LIKE`` filter drops the row, so those
rows are dropped from the index alone, and only the rest are read in full
and filtered exactly as before.

Pinned: outputs (bonuses and dict insertion order) equal the legacy block,
with and without the index; the index-only step is a covering-index search.
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from cymatix_context.knowledge_store import KnowledgeStore, _iter_in_batches
from cymatix_context.schemas import DocumentSignals
from cymatix_context.storage import ddl

NOW = 1_800_000_000.0


def _epi(accesses, **kw):
    return DocumentSignals(created_at=NOW - 10, last_accessed=NOW - 10,
                           recent_accesses=accesses, **kw).model_dump_json()


_EPIS = [
    _epi([]),                                   # the common case: dropped
    _epi([NOW - 60]),                           # one recent access
    _epi([NOW - 60] * 7),                       # bonus capped at 5/h
    _epi([NOW - 7200]),                         # outside the 1 h window
    _epi([NOW - 30, NOW - 4000]),
    None,                                       # NULL: dropped
    "",
    '{"created_at":1,"recent_accesses":[]}',
    '{"created_at":1, "recent_accesses": []}',  # spaced: kept by LIKE, parsed
    '{"RECENT_ACCESSES":[],"recent_accesses":[1799999990]}',  # LIKE is case-blind
    '{"recentXaccesses":[],"recent_accesses":[1799999990]}',  # LIKE "_" wildcard
    '{"note":"\\"recent_accesses\\":[]","recent_accesses":[1799999990]}',
    "{not json",
    b'{"recent_accesses":[1799999990]}',
    b'{"recent_accesses":[]}',
    12345,
]


def _db(with_index: bool) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)")
    rows = [(f"g{i:04d}", f"s/{i}", None, e) for i, e in enumerate(_EPIS * 40)]
    con.executemany("INSERT INTO genes VALUES (?,?,?,?)", rows)
    if with_index:
        con.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    return con


def _ids(con):
    return [r[0] for r in con.execute("SELECT gene_id FROM genes ORDER BY rowid DESC")]


def _legacy(cur, gene_scores, tier_contrib, rerank_additive, rerank_by_class):
    """The pre-index block from query_docs, verbatim."""
    from cymatix_context.knowledge_store import parse_epigenetics

    rate_ids = list(gene_scores.keys())
    epi_rows = []
    for _ph, _batch in _iter_in_batches(rate_ids):
        epi_rows.extend(cur.execute(
            f"SELECT gene_id, epigenetics FROM genes "
            f"WHERE gene_id IN ({_ph}) AND epigenetics IS NOT NULL "
            f"AND epigenetics NOT LIKE '%\"recent_accesses\":[]%'",
            _batch,
        ).fetchall())
    for er in epi_rows:
        try:
            epi = parse_epigenetics(er["epigenetics"])
            rate = epi.access_rate(3600.0)
            if rate > 0:
                bonus = 0.05 * min(rate * 3600.0, 5.0)
                gid = er["gene_id"]
                gene_scores[gid] += bonus
                tier_contrib.setdefault(gid, {})["access_rate"] = bonus
                rerank_additive[gid] = rerank_additive.get(gid, 0.0) + bonus
                c = rerank_by_class.setdefault("access_rate", {})
                c[gid] = c.get(gid, 0.0) + bonus
        except Exception:
            continue


def _ordered(scores, contrib, add, by_class):
    return (list(scores.items()), [(k, list(v.items())) for k, v in contrib.items()],
            list(add.items()), [(k, list(v.items())) for k, v in by_class.items()])


def _run(fn, con, ids, monkeypatch):
    monkeypatch.setattr("time.time", lambda: NOW)
    scores = {g: 1.0 for g in ids}
    contrib, add, by_class = {}, {}, {}
    fn(con.cursor(), scores, contrib, add, by_class)
    monkeypatch.undo()
    return _ordered(scores, contrib, add, by_class)


@pytest.mark.parametrize("with_index", [False, True])
def test_access_rate_identical_to_legacy(monkeypatch, with_index):
    con = _db(with_index)
    ids = _ids(con) + ["missing_gene"]
    want = _run(_legacy, con, ids, monkeypatch)
    fake = SimpleNamespace()
    got = _run(lambda *a: KnowledgeStore._apply_access_rate_boosts(fake, *a),
               con, ids, monkeypatch)
    assert got == want
    assert any(v != 1.0 for _, v in want[0])  # some bonuses were earned


def test_access_rate_empty_pool_is_noop():
    con = _db(True)
    scores, contrib, add, by_class = {}, {}, {}, {}
    KnowledgeStore._apply_access_rate_boosts(SimpleNamespace(), con.cursor(),
                                             scores, contrib, add, by_class)
    assert (scores, contrib, add, by_class) == ({}, {}, {}, {})


def test_authority_index_holds_the_empty_accesses_flag():
    assert ddl.AUTHORITY_EMPTY_ACCESSES_SQL in ddl.GENES_AUTHORITY_INDEX_SQL


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 41, 0),
                    reason="indexed expressions cover queries from SQLite 3.41")
def test_index_step_is_covering():
    from cymatix_context.knowledge_store import _access_rate_index_select

    con = _db(True)
    plan = " ".join(r[3] for r in con.execute(
        "EXPLAIN QUERY PLAN " + _access_rate_index_select() + "?,?)", ("g0001", "g0002")))
    # Covering observed on SQLite 3.49.1 (Windows CI) and 3.50.4 (local); the
    # older Ubuntu CI SQLite SEARCHes the index but reads the row. Below the
    # lowest version seen covering, require the index SEARCH only.
    want = "COVERING INDEX" if sqlite3.sqlite_version_info >= (3, 49, 1) else "INDEX"
    assert f"{want} {ddl.GENES_AUTHORITY_INDEX}" in plan, (sqlite3.sqlite_version, plan)
    assert "SCAN" not in plan, (sqlite3.sqlite_version, plan)


def test_index_step_reads_only_rows_with_accesses(monkeypatch):
    """Guard: model-serialized rows with no accesses are never read in full."""
    con = _db(True)
    seen = []

    class Spy:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, *a):
            if "epigenetics NOT LIKE" in sql:
                seen.extend(a[0])
            return self._cur.execute(sql, *a)

    monkeypatch.setattr("time.time", lambda: NOW)
    ids = _ids(con)
    KnowledgeStore._apply_access_rate_boosts(
        SimpleNamespace(), Spy(con.cursor()), {g: 1.0 for g in ids}, {}, {}, {})
    full = {r[0]: r[1] for r in con.execute("SELECT gene_id, epigenetics FROM genes")}
    exact_empty = [g for g in ids if isinstance(full[g], str)
                   and '"recent_accesses":[]' in full[g]]
    assert exact_empty and not set(exact_empty) & set(seen)
    assert seen  # the rest still get the exact full-row filter
