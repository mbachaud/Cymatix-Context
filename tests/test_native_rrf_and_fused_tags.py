"""#552 ABI v5: fused Rust tag_exact + lex_anchor scan & native RRF Fuser parity.

Verifies:
1. ``cymatix_native.tag_exact_and_lex_scan`` reproduces Tier-1 ``tag_exact``
   and ``lex_anchor`` scores bit-for-bit (including duplicate query terms,
   ascending gene_id order, cold/orphan DF counting, and exact golden output).
2. ``cymatix_native.RrfFuser`` reproduces ``RRFFuser`` bit-for-bit across
   tied scores, negative BM25 scores, zero-weight tiers, ``gate_top_m``,
   ``gate_min_score``, ``top_k``, ``all_scores``, and ``scores_for_ids``.
"""
from __future__ import annotations

import json
import pytest

from cymatix_context import native
from cymatix_context.retrieval.fusion import Fuser
from tests.test_native_authority import _need_native
from tests.test_tier_sql_rank_identical import CONFIGS, GOLDEN, QUERIES, _make


def _snap(store, terms):
    docs = store.query_docs(domains=list(terms), entities=[], max_genes=8)
    return {
        "ids": [d.gene_id for d in docs],
        "contrib": [[gid, [[k, repr(v)] for k, v in c.items()]]
                    for gid, c in store.last_tier_contributions.items()],
    }


def test_abi5_shims_return_none_without_native(monkeypatch):
    monkeypatch.setattr(native, "_mod", None)
    assert native.tag_exact_and_lex_scan(
        "x.db", "SELECT 1", (), "SELECT 1", (), ["a"], 3.0, 1.5, 100, -2000,
    ) is None
    assert native.new_rrf_fuser(60, 0, 0.0) is None


@pytest.mark.parametrize("cfg", list(CONFIGS))
@pytest.mark.parametrize("q", list(QUERIES))
def test_fused_tag_exact_lex_and_native_rrf_match_golden(tmp_path, cfg, q):
    _need_native()
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    store = _make(tmp_path, tier_sql_overlap=True, **CONFIGS[cfg])
    try:
        assert _snap(store, QUERIES[q]) == golden[f"{cfg}/{q}"]
    finally:
        store.close()


@pytest.mark.parametrize("gate_top_m,gate_min_score", [
    (0, 0.0),
    (3, 0.0),
    (0, 1.5),
    (4, 1.0),
])
def test_native_rrf_fuser_bit_identical_to_python(monkeypatch, gate_top_m, gate_min_score):
    _need_native()
    tiers = [
        ("tag_exact", [("g03", 3.0), ("g01", 3.0), ("g02", 6.0), ("g04", 0.0), ("g05", -0.0)], 3.0),
        ("tag_prefix", [("g02", 1.5), ("g06", 1.5), ("g01", 4.5)], 1.5),
        ("fts5", [("g01", -1.2), ("g03", -0.5), ("g07", -0.5)], 2.0),
        ("zero_w", [("g01", 99.0)], 0.0),
        ("empty", [], 1.0),
    ]

    # Native ON
    f_nat = Fuser(k=60, gate_top_m=gate_top_m, gate_min_score=gate_min_score)
    assert f_nat._native is not None
    for name, pairs, w in tiers:
        f_nat.add_tier(name, pairs, weight=w)

    # Pure Python (native OFF)
    monkeypatch.setattr(native, "_mod", None)
    f_py = Fuser(k=60, gate_top_m=gate_top_m, gate_min_score=gate_min_score)
    assert f_py._native is None
    for name, pairs, w in tiers:
        f_py.add_tier(name, pairs, weight=w)

    assert f_nat.tiers_seen() == f_py.tiers_seen()
    assert len(f_nat) == len(f_py)
    assert f_nat.all_scores() == f_py.all_scores()
    assert f_nat.top_k(5) == f_py.top_k(5)
    assert f_nat.top_k(0) == []
    subset = ["g03", "g01", "g_missing"]
    assert list(f_nat.scores_for_ids(subset).items()) == list(f_py.scores_for_ids(subset).items())


@pytest.mark.parametrize("tag_idf_enabled", [False, True])
@pytest.mark.parametrize("tag_df_cap", [0.0, 0.25])
@pytest.mark.parametrize("q", list(QUERIES))
def test_fused_tag_exact_idf_and_df_cap_match_python(tmp_path, monkeypatch, tag_idf_enabled, tag_df_cap, q):
    """ABI v7: tag_exact_and_lex_scan with tag_idf_enabled / tag_df_cap matches Python bit-for-bit."""
    _need_native()
    store = _make(
        tmp_path,
        tier_sql_overlap=True,
        tag_idf_enabled=tag_idf_enabled,
        tag_df_cap=tag_df_cap,
    )
    try:
        nat = _snap(store, QUERIES[q])
        nat_scores = [[g, repr(v)] for g, v in store.last_query_scores.items()]

        monkeypatch.setattr(native, "_mod", None)
        py = _snap(store, QUERIES[q])
        py_scores = [[g, repr(v)] for g, v in store.last_query_scores.items()]

        assert nat == py
        assert nat_scores == py_scores
    finally:
        store.close()
