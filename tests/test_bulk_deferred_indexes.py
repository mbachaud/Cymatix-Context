"""Bulk-build mode: defer secondary indexes, rebuild once at the end.

A bulk build into a large store spends most of its writer time maintaining
random-key B-tree indexes (2026-12-02 writer profile at 947k: 8.36 ms/gene,
3.04 ms/gene with the deferrable indexes dropped). ``deferred_secondary_indexes``
drops them for the duration of a bulk write and recreates them on exit.

The contract these tests pin:
- the deferrable indexes are absent inside the scope and restored, with the
  same definitions, on exit (also when the scope raises);
- the store a bulk build produces is row-for-row identical to a normal build,
  including re-upserts and cross-source duplicate content;
- inside the scope, write-path DELETEs never need a dropped index (a new gene
  issues none; a re-upsert uses primary-key-served forms).
"""
from __future__ import annotations

import sqlite3

import pytest

from cymatix_context.genome import Genome
from cymatix_context.storage.bulk import (
    DEFERRABLE_INDEXES,
    deferred_secondary_indexes,
)
from tests.conftest import make_gene


def _store(path) -> Genome:
    return Genome(path=str(path), synonym_map={}, splade_enabled=False, entity_graph=True,
                  entity_autolink=False, pki_write=False)


def _index_sql(conn: sqlite3.Connection) -> dict:
    return {n: s for n, s in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}


def _genes(n: int = 30):
    """A deterministic mix: fresh genes, a re-upsert with new tags, and the same
    content arriving from a second source (content-addressed dedup)."""
    out = []
    for i in range(n):
        g = make_gene(
            content=f"document {i} about service {i % 4} and the {i % 3} rollout plan",
            domains=[f"Domain{i % 5}", "Ops"],
            entities=[f"Entity{i % 7}", f"Person{i % 3}", "Acme"],
        )
        g.source_id = f"/corpus/team{i % 3}/notes_{i}.md"
        out.append(g)
    if n < 6:
        return out
    # Re-upsert gene 3 with different tags (prior row exists).
    again = make_gene(content=out[3].content, domains=["Changed"], entities=["NewEntity", "Acme"])
    again.source_id = out[3].source_id
    out.append(again)
    # Same content as gene 5 from another source (provenance overwrite path).
    dup = make_gene(content=out[5].content, domains=["Domain0"], entities=["Entity5"])
    dup.source_id = "/corpus/other/report_5.txt"
    out.append(dup)
    return out


def _snapshot(conn: sqlite3.Connection) -> dict:
    q = {
        "genes": "SELECT gene_id, content, source_id, chromatin, promoter, content_hash "
                 "FROM genes ORDER BY gene_id",
        "promoter_index": "SELECT gene_id, tag_type, tag_value FROM promoter_index ORDER BY 1, 2, 3",
        "entity_graph": "SELECT entity, gene_id FROM entity_graph ORDER BY 1, 2",
        "filename_index": "SELECT filename_stem, gene_id FROM filename_index ORDER BY 1, 2",
        "fts_docs": "SELECT COUNT(*) FROM genes_fts_docsize",
        "fts_hits": "SELECT gene_id FROM genes_fts WHERE genes_fts MATCH 'rollout' ORDER BY gene_id",
    }
    return {k: [tuple(r) for r in conn.execute(s).fetchall()] for k, s in q.items()}


def test_deferrable_indexes_dropped_inside_and_restored_after(tmp_path):
    g = _store(tmp_path / "a.db")
    before = _index_sql(g.conn)
    present = [n for n in DEFERRABLE_INDEXES if n in before]
    assert present, "fixture store should carry deferrable indexes"
    with deferred_secondary_indexes(g) as report:
        inside = _index_sql(g.conn)
        for n in present:
            assert n not in inside
        assert sorted(report["dropped"]) == sorted(present)
        assert "idx_promoter_gene" in inside  # the FTS5 source view needs it per insert
    assert _index_sql(g.conn) == before
    g.close()


def test_indexes_restored_when_scope_raises(tmp_path):
    g = _store(tmp_path / "a.db")
    before = _index_sql(g.conn)
    with pytest.raises(RuntimeError):
        with deferred_secondary_indexes(g):
            g.upsert_doc(_genes(1)[0])
            raise RuntimeError("boom")
    assert _index_sql(g.conn) == before
    g.close()


def test_bulk_build_is_row_identical_to_normal_build(tmp_path):
    normal, bulk = _store(tmp_path / "normal.db"), _store(tmp_path / "bulk.db")
    for gene in _genes():
        normal.upsert_doc(gene.model_copy(deep=True))
    with deferred_secondary_indexes(bulk):
        with bulk.deferred_commits():
            for gene in _genes():
                bulk.upsert_doc(gene.model_copy(deep=True))
    assert _snapshot(bulk.conn) == _snapshot(normal.conn)
    assert _index_sql(bulk.conn) == _index_sql(normal.conn)
    normal.close()
    bulk.close()


def test_bulk_writes_never_need_a_dropped_index(tmp_path):
    """Every write-path DELETE inside the scope must be served by a surviving
    index (EXPLAIN QUERY PLAN shows no full SCAN of the table)."""
    g = _store(tmp_path / "a.db")
    seen: list[str] = []
    with deferred_secondary_indexes(g):
        g.conn.set_trace_callback(seen.append)
        try:
            for gene in _genes():
                g.upsert_doc(gene)
        finally:
            g._install_commit_trace()
        deletes = sorted({s for s in seen if s.lstrip().upper().startswith("DELETE")})
        for sql in deletes:
            plan = " ".join(r[-1] for r in g.conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall())
            assert "SCAN" not in plan.replace("SCAN CONSTANT", ""), (sql, plan)
    g.close()


def test_new_gene_issues_no_index_deletes_in_bulk_mode(tmp_path):
    g = _store(tmp_path / "a.db")
    seen: list[str] = []
    with deferred_secondary_indexes(g):
        g.conn.set_trace_callback(seen.append)
        try:
            g.upsert_doc(_genes(1)[0])
        finally:
            g._install_commit_trace()
    for table in ("promoter_index", "entity_graph", "filename_index"):
        assert not [s for s in seen if s.lstrip().upper().startswith(f"DELETE FROM {table.upper()}")
                    or f"DELETE FROM {table}" in s], table
    g.close()


def test_normal_mode_unchanged_outside_scope(tmp_path):
    """Outside the scope the historical delete-then-insert path runs."""
    g = _store(tmp_path / "a.db")
    seen: list[str] = []
    g.conn.set_trace_callback(seen.append)
    try:
        g.upsert_doc(_genes(1)[0])
    finally:
        g._install_commit_trace()
    assert any("DELETE FROM entity_graph WHERE gene_id" in s for s in seen)
    assert any("DELETE FROM promoter_index WHERE gene_id" in s for s in seen)
    g.close()


def test_memory_store_is_a_noop(tmp_path):
    g = Genome(path=":memory:", synonym_map={})
    with deferred_secondary_indexes(g) as report:
        assert report["dropped"] == []
    g.close()
