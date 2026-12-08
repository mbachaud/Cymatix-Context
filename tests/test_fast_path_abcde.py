"""Unit tests for A/B/C/D/E fast-path escape hatches and know_fast auto-calibration."""
from __future__ import annotations

import pytest

from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.scoring.know_fast import (
    calibrate_store_null,
    extract_fast_know_features,
    score_fast_know,
    split_conformal_quantile,
)
from tests.conftest import make_gene


def test_extract_fast_know_features_ranks_matched_above_unrelated():
    q = "quantum flux capacitor calibration megahertz"
    good_docs = [
        "The quantum flux capacitor calibration runs at 88 megahertz.",
        "Secondary notes on capacitor drift.",
    ]
    bad_docs = [
        "Quarterly bakery inventory and sourdough starter hydration.",
        "Weekly garden watering schedule for indoor ferns.",
    ]
    f_good = extract_fast_know_features(
        q, good_docs, [0.9, 0.2], [{"fts5": 1.0, "tag_exact": 1.0}, {"fts5": 0.5}],
    )
    f_bad = extract_fast_know_features(
        q, bad_docs, [0.21, 0.20], [{"fts5": 0.2}, {}],
    )
    assert f_good["top1_cov"] > f_bad["top1_cov"]
    assert f_good["top12_max_cov"] > f_bad["top12_max_cov"]
    assert score_fast_know(f_good) > score_fast_know(f_bad) + 0.3


def test_split_conformal_quantile_finite_sample_bound():
    vals = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
    assert split_conformal_quantile(vals, 0.10) == 1.0
    assert split_conformal_quantile(vals, 0.50) == 0.6


def test_calibrate_store_null_and_three_state_gate(tmp_path):
    db = tmp_path / "cal.db"
    store = KnowledgeStore(str(db), cover_index_autobuild=False, bm25_shortlist_enabled=True)
    try:
        topics = [
            ("g1", "alpha beta gamma delta epsilon zeta", ["alpha", "beta"]),
            ("g2", "theta iota kappa lambda mu nu xi", ["theta", "kappa"]),
            ("g3", "omicron pi rho sigma tau upsilon", ["omicron", "sigma"]),
            ("g4", "phi chi psi omega quartz granite", ["quartz", "granite"]),
            ("g5", "cobalt nickel copper silver platinum", ["cobalt", "platinum"]),
            ("g6", "maple birch cedar redwood sequoia", ["redwood", "sequoia"]),
        ]
        for gid, txt, doms in topics:
            store.upsert_doc(make_gene(gene_id=gid, content=txt, domains=doms))

        cal = calibrate_store_null(store, n_queries=24, seed=7)
        assert cal.n_null == 24
        assert cal.buckets and set(cal.buckets.keys()) == {4, 8, 16, 24}
        assert 0.0 <= cal.tau_miss <= cal.tau_know <= 1.0
        assert cal.classify(1.0, query="alpha beta gamma delta") == "know"
        assert cal.classify(0.0, query="alpha beta gamma delta") == "miss"
    finally:
        store.close()


def test_shortlist_rescue_tag_cap_rescues_tag_hit_outside_bm25(tmp_path, monkeypatch):
    db = tmp_path / "rescue.db"
    store = KnowledgeStore(
        str(db),
        cover_index_autobuild=False,
        bm25_shortlist_enabled=True,
        bm25_shortlist_size=1,
    )
    try:
        # g_bm25 matches BM25 text; g_tag matches exact tags only (different body words)
        store.upsert_doc(make_gene(
            gene_id="g_bm25",
            content="alpha bravo charlie delta echo foxtrot golf hotel",
            domains=["other"],
        ))
        store.upsert_doc(make_gene(
            gene_id="g_tag",
            content="completely unrelated prose about maritime navigation",
            domains=["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"],
        ))

        terms = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
        # Without rescue: shortlist size 1 keeps only g_bm25
        monkeypatch.delenv("CYMATIX_SHORTLIST_RESCUE_MIN_TERMS", raising=False)
        monkeypatch.delenv("CYMATIX_SHORTLIST_RESCUE_TAG_CAP", raising=False)
        docs_off = store.query_docs(domains=terms, entities=[], query_text=" ".join(terms), max_genes=5)
        assert [d.gene_id for d in docs_off] == ["g_bm25"]

        # With rescue (min_terms=8, tag_cap=5): g_tag is rescued into shortlist!
        monkeypatch.setenv("CYMATIX_SHORTLIST_RESCUE_MIN_TERMS", "8")
        monkeypatch.setenv("CYMATIX_SHORTLIST_RESCUE_TAG_CAP", "5")
        docs_on = store.query_docs(domains=terms, entities=[], query_text=" ".join(terms), max_genes=5)
        assert "g_tag" in {d.gene_id for d in docs_on}
    finally:
        store.close()


def test_shipped_fast_path_retrieval_defaults():
    from cymatix_context.config import RetrievalConfig, load_config
    from pathlib import Path

    rc = RetrievalConfig()
    assert rc.fts5_weight == 12.0
    assert rc.tag_exact_weight == 1.0
    assert rc.tag_prefix_weight == 0.5
    assert rc.lex_anchor_weight == 0.75
    assert rc.rerank_enabled is True
    assert rc.rerank_model == "coverage"
    assert rc.rerank_depth == 50
    assert rc.filing_scope_enabled is False
    assert rc.long_query_fts5_min_terms == 10
    # Off since the 2026-12-06 lean ERB A/B: 20x p50 for a net -3 delivered needles.
    assert rc.long_query_fts5_fallback is False
    import inspect
    assert inspect.signature(KnowledgeStore.__init__).parameters["long_query_fts5_fallback"].default is False

    shipped = load_config(str(Path(__file__).resolve().parents[1] / "cymatix.toml"))
    assert shipped.retrieval.fts5_weight == 12.0
    assert shipped.retrieval.rerank_enabled is True
    assert shipped.retrieval.rerank_model == "coverage"
    assert shipped.retrieval.filing_scope_enabled is False
    assert shipped.retrieval.long_query_fts5_min_terms == 10
    assert shipped.retrieval.long_query_fts5_fallback is False


def test_filing_scope_resolves_entity_and_period(tmp_path):
    from cymatix_context.scoring.filing_scope import resolve_filing_scope_gene_ids

    db = tmp_path / "filings.db"
    store = KnowledgeStore(str(db), cover_index_autobuild=False, filing_scope_enabled=True)
    try:
        for gid, content, src in [
            ("g_3m_2018", "Capital expenditures for FY2018 were 1577 million.", "3M_2018_10K/page_42.txt"),
            ("g_3m_2022", "Capital expenditures for FY2022 were 1749 million.", "3M_2022_10K/page_42.txt"),
            ("g_aapl_2018", "Capital expenditures for Apple FY2018 were 13313 million.", "AAPL_2018_10K/page_10.txt"),
        ]:
            g = make_gene(gene_id=gid, content=content)
            g.source_id = src
            store.upsert_doc(g)
        scoped = resolve_filing_scope_gene_ids(store, "What is 3M FY2018 capital expenditure from the 10-K?")
        assert scoped == {"g_3m_2018"}
    finally:
        store.close()
