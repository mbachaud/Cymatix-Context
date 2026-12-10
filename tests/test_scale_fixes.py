"""Gates for the 2026-08-03 ERB-scale fixes (see
docs/benchmarks/2026-08-03-erb-step-curve.md).

Three fixes, each measured on the 829k-gene / 49GB ERB blob before landing:

1. stats() off the hot path — _compute_health/_build_abstain_window/proxy
   munge only ever used ``total_genes``, yet paid COUNT + chromatin GROUP BY
   + SUM(LENGTH(content)) + SUM(LENGTH(complement)) full scans: 11.1s warm /
   72.7s cold per request at 829k genes. New ``total_genes()`` accessor is a
   bare COUNT (29ms at 829k).
2. tag_prefix tier — planner chose SCAN genes → probe idx_promoter_gene →
   LIKE per tag (35-44s at 829k; ANALYZE does NOT fix it). Rewritten to
   drive prefix range scans on promoter_index, plus a covering
   (tag_value, gene_id) index.
3. SPLADE tier — 147M-row splade_terms with a non-covering index: 43s at
   829k; covering (term, gene_id, weight) index measured 40× (end-to-end
   receipt erb_step_full_c1_covidx.json). Plus a query-side DF cap
   (splade_df_cap_fraction, #327 tag_df_cap pattern): one real query vector
   touched 5.06M posting rows dominated by terms present in >70% of docs.
   The SPLADE tier and its gates were removed with SPLADE (#593).
"""

from __future__ import annotations

import inspect

import pytest

from cymatix_context.context_manager import CymatixContextManager
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.schemas import ChromatinState

from tests.conftest import make_gene


# ── Fix 1: stats() off the hot path ─────────────────────────────────


def test_total_genes_matches_stats(tmp_path):
    store = KnowledgeStore(str(tmp_path / "g.db"))
    for i in range(3):
        store.upsert_doc(make_gene(content=f"doc {i}", domains=["alpha"]))
    assert store.total_genes() == 3
    assert store.total_genes() == store.stats()["total_genes"]


def test_total_genes_sees_committed_writes(tmp_path):
    store = KnowledgeStore(str(tmp_path / "g.db"))
    assert store.total_genes() == 0
    store.upsert_doc(make_gene(content="late arrival", domains=["alpha"]))
    assert store.total_genes() == 1


def test_hot_path_does_not_call_full_stats():
    """The request path must never pay stats()'s SUM(LENGTH()) scans.

    Source-level gate (same style as the write-lock coverage meta-test):
    the three request-path call sites use total_genes(), not stats().
    """
    for fn in (
        CymatixContextManager._compute_health,
        CymatixContextManager._build_abstain_window,
    ):
        src = inspect.getsource(fn)
        assert "genome.stats()" not in src, (
            f"{fn.__name__} still calls genome.stats() on the hot path"
        )
        assert "total_genes()" in src


def test_proxy_munge_path_does_not_call_full_stats():
    from cymatix_context.server import routes_context

    src = inspect.getsource(routes_context)
    assert "genome.stats()[" not in src, (
        "routes_context still pays full stats() per proxied request"
    )


# ── Fix 2: tag_prefix tier ───────────────────────────────────────────


def test_promoter_covering_index_created(tmp_path):
    store = KnowledgeStore(str(tmp_path / "g.db"))
    names = {
        r[0]
        for r in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )
    }
    assert "idx_promoter_cover" in names


def test_tag_prefix_semantics_pinned(tmp_path):
    """Equivalence gate for the SQL rewrite: match counts, chromatin
    exclusion, and weighting must be identical to the legacy tier.

    gene_a: two tags matching 'server%' -> match_count 2
    gene_b: one tag matching 'conf%'    -> match_count 1
    gene_c: no prefix match             -> no tag_prefix contribution
    gene_d: matching tag but HETEROCHROMATIN -> excluded entirely
    """
    store = KnowledgeStore(str(tmp_path / "g.db"))
    a = make_gene(content="a", domains=["serverconfig", "server_api"])
    b = make_gene(content="b", domains=["confluence"])
    c = make_gene(content="c", domains=["unrelated"])
    d = make_gene(
        content="d",
        domains=["serverfarm"],
        chromatin=ChromatinState.HETEROCHROMATIN,
    )
    for g in (a, b, c, d):
        store.upsert_doc(g)

    store.query_docs(domains=["server", "conf"], entities=[], max_genes=8)
    contrib = store.last_tier_contributions

    assert contrib[a.gene_id]["tag_prefix"] == pytest.approx(2 * 1.5)
    assert contrib[b.gene_id]["tag_prefix"] == pytest.approx(1 * 1.5)
    assert "tag_prefix" not in contrib.get(c.gene_id, {})
    assert "tag_prefix" not in contrib.get(d.gene_id, {})


def test_tag_prefix_drives_promoter_index(tmp_path):
    """Plan gate: the rewritten tier must not SCAN the genes table.

    The 829k-gene plan was `SCAN g` + per-gene probes of
    idx_promoter_gene — 35-44s. The rewrite drives prefix range scans
    from the promoter side.
    """
    store = KnowledgeStore(str(tmp_path / "g.db"))
    store.upsert_doc(make_gene(content="a", domains=["serverconfig"]))
    sql, params = store._tag_prefix_sql(["server", "conf"])
    plan = " | ".join(
        r[3] for r in store.conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)
    )
    assert "SCAN g" not in plan and "SCAN genes" not in plan, plan
    # LIKE disables index range use on BINARY-collation indexes
    # (case_sensitive_like=OFF) — the branch degraded to a full covering-
    # index SCAN, 6.2s at 100k genes. Require true range SEARCHes.
    assert "SCAN promoter_index" not in plan, plan
    assert "SEARCH promoter_index" in plan and "tag_value>" in plan, plan
