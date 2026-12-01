"""Native Rust tag_exact/tag_prefix postings scan + lex_anchor batching (#552).

Verifies:
1. ``cymatix_native.tag_postings_scan`` reproduces ``KnowledgeStore._tag_postings``
   identically (keys, values, duplicate postings, ascending gene_id order) and
   returns exact ``term_df`` matching ``SELECT COUNT(DISTINCT gene_id) FROM
   promoter_index WHERE tag_value = ?``.
2. ``cymatix_native.tag_prefix_scan`` reproduces Tier-2 prefix rows and scores
   identically (including exact SQLite row order).
3. End-to-end ``query_docs`` matches the pre-change golden identically with
   native ON vs OFF and with ``tier_sql_overlap`` ON vs OFF.
4. ``lex_anchor`` runs zero per-term SQL queries when native provides
   ``term_df``, and runs a single batched ``GROUP BY tag_value`` query (never
   N serial per-term queries) on the pure-Python path.
5. Live read-write WAL visibility and clean Windows handle release on close.
"""
from __future__ import annotations

import json
import os

import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import KnowledgeStore
from tests.test_native_authority import _need_native
from tests.test_tier_sql_rank_identical import CONFIGS, GOLDEN, QUERIES, _make


def _snap(store, terms):
    docs = store.query_docs(domains=list(terms), entities=[], max_genes=8)
    return {
        "ids": [d.gene_id for d in docs],
        "contrib": [[gid, [[k, repr(v)] for k, v in c.items()]]
                    for gid, c in store.last_tier_contributions.items()],
    }


def test_shims_return_none_without_native(monkeypatch):
    monkeypatch.setattr(native, "_mod", None)
    assert native.tag_postings_scan("x.db", "SELECT 1", (), "SELECT 1", (), -2000) is None
    assert native.tag_prefix_scan("x.db", "SELECT 1", (), 1.5, -2000) is None


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("cfg", list(CONFIGS))
@pytest.mark.parametrize("q", list(QUERIES))
def test_native_tag_scans_match_golden_exactly(tmp_path, cfg, q, overlap):
    _need_native()
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    store = _make(tmp_path, tier_sql_overlap=overlap, **CONFIGS[cfg])
    try:
        assert _snap(store, QUERIES[q]) == golden[f"{cfg}/{q}"]
    finally:
        store.close()


def test_tag_postings_scan_parity_and_term_df(tmp_path):
    _need_native()
    store = _make(tmp_path)
    try:
        terms = ["alpha", "beta", "zeta", "nonexistent", "epsilon"]
        uniq = sorted(set(terms))
        (rows_sql, valid_sql), (rows_params, valid_params) = store._tag_postings_sql(uniq)

        res = native.tag_postings_scan(
            store.path, rows_sql, rows_params, valid_sql, valid_params, -2000,
        )
        assert res is not None
        got_postings, got_df = res

        # Compare postings against pure-Python reference (native disabled).
        orig = native._mod
        native._mod = None
        try:
            ref_postings = store._tag_postings(store.read_conn.cursor(), terms)
        finally:
            native._mod = orig
        assert got_postings == ref_postings

        # Compare term_df against per-term COUNT(DISTINCT gene_id) (includes cold/orphans!).
        for t in uniq:
            want_df = store.read_conn.execute(
                "SELECT COUNT(DISTINCT gene_id) FROM promoter_index WHERE tag_value = ?",
                (t,),
            ).fetchone()[0]
            assert got_df.get(t, 0) == want_df, t
        # Verify cold/orphan rows WERE counted in term_df even though excluded from live postings.
        assert got_df["alpha"] > len(set(got_postings["alpha"]))
    finally:
        store.close()


def test_tag_prefix_scan_parity(tmp_path):
    _need_native()
    store = _make(tmp_path)
    try:
        terms = ["alp", "bet", "eps"]
        tp_sql, tp_params = store._tag_prefix_sql(terms)
        got = native.tag_prefix_scan(
            store.path, tp_sql, tp_params, store._tag_prefix_weight, -2000,
        )
        assert got is not None
        ref = [
            (r["gene_id"], r["match_count"] * store._tag_prefix_weight)
            for r in store.read_conn.execute(tp_sql, tp_params).fetchall()
        ]
        assert got == ref
        assert len(got) > 0
    finally:
        store.close()


def test_lex_anchor_uses_single_grouped_query_in_python_and_zero_in_native(tmp_path, monkeypatch):
    store = _make(tmp_path, tier_sql_overlap=False)
    try:
        # 1) Pure-Python path: must use batched GROUP BY, never per-term WHERE tag_value = ?
        monkeypatch.setattr(native, "_mod", None)
        py_sqls = []
        store.read_conn.set_trace_callback(py_sqls.append)
        try:
            py_snap = _snap(store, QUERIES["plain"])
        finally:
            store.read_conn.set_trace_callback(None)
        per_term = [
            s for s in py_sqls
            if "COUNT(DISTINCT gene_id)" in s and "tag_value =" in s
        ]
        grouped = [
            s for s in py_sqls
            if "COUNT(DISTINCT gene_id)" in s and "GROUP BY tag_value" in s
        ]
        assert per_term == [], f"lex_anchor still ran per-term queries: {per_term}"
        assert len(grouped) == 1, f"expected 1 grouped lex_anchor query, got {grouped}"

        # 2) Native path: lex_anchor reuses term_df from tag_postings_scan -> 0 DF queries!
        monkeypatch.undo()
        if native.AVAILABLE:
            nat_sqls = []
            store.read_conn.set_trace_callback(nat_sqls.append)
            try:
                nat_snap = _snap(store, QUERIES["plain"])
            finally:
                store.read_conn.set_trace_callback(None)
            assert nat_snap == py_snap
            df_queries = [s for s in nat_sqls if "COUNT(DISTINCT gene_id)" in s]
            assert df_queries == [], f"native path ran redundant lex_anchor DF queries: {df_queries}"
    finally:
        store.close()


def test_tag_scans_actually_invoked_and_close_releases_handles(tmp_path, monkeypatch):
    _need_native()
    store = _make(tmp_path, tier_sql_overlap=True)
    fused_calls, pref_calls = [], []
    real_fused = native.tag_exact_and_lex_scan
    real_pref = native.tag_prefix_scan

    monkeypatch.setattr(
        native, "tag_exact_and_lex_scan",
        lambda *a, **k: (fused_calls.append(1), real_fused(*a, **k))[1],
    )
    monkeypatch.setattr(
        native, "tag_prefix_scan",
        lambda *a, **k: (pref_calls.append(1), real_pref(*a, **k))[1],
    )
    _snap(store, QUERIES["plain"])
    assert len(fused_calls) == 1
    assert len(pref_calls) == 1

    store.close()
    db = tmp_path / "g.db"
    for p in (db, db.with_name("g.db-wal"), db.with_name("g.db-shm")):
        if p.exists():
            os.remove(p)  # PermissionError on Windows if any handle leaked
    assert not db.exists()


def test_empty_valid_returns_none_term_df_and_live_wal_visibility(tmp_path):
    """Empty valid returns term_df=None; subsequent WAL commits are immediately visible."""
    _need_native()
    from tests.conftest import make_gene

    store = _make(tmp_path, tier_sql_overlap=True)
    try:
        # 1) Cold-only / nonexistent term -> empty valid -> term_df is None
        (rows_sql, valid_sql), (rows_params, valid_params) = store._tag_postings_sql(["no_such_tag"])
        res = native.tag_postings_scan(
            store.path, rows_sql, rows_params, valid_sql, valid_params, -2000,
        )
        assert res == ({}, None)

        # 2) Warm native pool, then commit a new doc via WAL and verify immediate visibility
        _snap(store, ["alpha"])
        store.upsert_doc(make_gene(
            gene_id="g_wal_new",
            content="fresh wal tag_scan visibility",
            domains=["brandnewtag", "brandnewprefix"],
        ))
        docs = store.query_docs(domains=["brandnewtag"], entities=[], max_genes=5)
        assert [d.gene_id for d in docs] == ["g_wal_new"]
        docs_pref = store.query_docs(domains=["brandnew"], entities=[], max_genes=5)
        assert [d.gene_id for d in docs_pref] == ["g_wal_new"]
    finally:
        store.close()
    db = tmp_path / "g.db"
    for p in (db, db.with_name("g.db-wal"), db.with_name("g.db-shm")):
        if p.exists():
            os.remove(p)
    assert not db.exists()
