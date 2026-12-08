"""Model-free coverage rerank (``[retrieval] rerank_model = "coverage"``).

The #341 pre-cap rerank seam with a scorer that needs no model: IDF-weighted
query-term coverage over each candidate's full content, plus a reciprocal-rank
prior on the fused position, ``cov + K / (K + pos + 1)`` with ``K = 20``.
"""
from __future__ import annotations

import math
import random

import pytest

from cymatix_context import native
from cymatix_context.genome import Genome
from cymatix_context.retrieval import coverage_rerank as cr
from cymatix_context.schemas import (
    ChromatinState,
    EpigeneticMarkers,
    Gene,
    PromoterTags,
)


def test_terms_lowercase_ascii_runs_drop_short_and_stopwords():
    assert cr.terms("The Kelvin-scale ID x9 FOO2bar") == ["kelvin", "scale", "foo2bar"]


def test_features_match_hand_computation():
    docs = ["alpha beta gamma", "alpha xx yy zz beta", "nothing here"]
    f = cr.coverage_features_py("alpha beta", docs)
    assert f[0] == (1.0, 0.5)
    assert f[1] == (1.0, 0.5)  # 2-char tokens are dropped, so the window is 1
    assert f[2] == (0.0, 0.0)
    g = cr.coverage_features_py("alpha gamma", docs)
    idf_a = math.log(1 + 3 / 2)
    idf_g = math.log(1 + 3 / 1)
    assert g[1][0] == idf_a / (idf_a + idf_g)
    assert g[1][1] == 1.0


def test_scores_add_rank_prior_on_input_position():
    docs = ["nothing", "alpha beta"]
    s = cr.coverage_scores("alpha beta", docs)
    assert s[0] == pytest.approx(0.0 + 20 / 21)
    assert s[1] == pytest.approx(1.0 + 20 / 22)


def test_empty_query_terms_keep_fused_order():
    s = cr.coverage_scores("the and of", ["x", "y", "z"])
    assert s == sorted(s, reverse=True)


@pytest.mark.skipif(
    not (native.AVAILABLE and native.has("coverage_features")),
    reason="native coverage_features not built",
)
def test_native_matches_python_bit_for_bit():
    rng = random.Random(7)
    vocab = ["alpha", "beta", "gamma", "delta", "Kelvin", "the", "of", "x9", "rate", "2026"]
    for _ in range(200):
        q = " ".join(rng.choice(vocab) for _ in range(rng.randint(0, 6)))
        docs = [" ".join(rng.choice(vocab) for _ in range(rng.randint(0, 40)))
                for _ in range(rng.randint(1, 30))]
        assert native.coverage_features(q, docs) == cr.coverage_features_py(q, docs)


# ── store-level: the #341 seam with rerank_model = "coverage" ──────────────

POOL = 30
TARGET = 25  # fused position 25 of 30: below the max_genes cut without rerank
MAX_GENES = 12


def _gene(i: int, content: str) -> Gene:
    return Gene(
        gene_id=f"g-{i:02d}",
        content=content,
        complement="",
        codons=[],
        promoter=PromoterTags(domains=["topic"], entities=[], summary=f"doc {i}"),
        epigenetics=EpigeneticMarkers(),
        chromatin=ChromatinState.OPEN,
        is_fragment=False,
    )


def _store(rerank_on: bool) -> Genome:
    store = Genome(
        path=":memory:",
        dense_embedding_enabled=False,
        fusion_mode="rrf",
        rerank_enabled=rerank_on,
        rerank_depth=POOL,
        rerank_model="coverage",
        fts5_weight=0.0,
    )
    for i in range(POOL):
        body = f"Document {i:02d} covers the subject matter at hand in prose. "
        if i == TARGET:
            # Past the cross-encoder's 2,000-char text cap: coverage must read
            # the full content, not the truncated pair text.
            body += "padding " * 400 + "zircon quorum walrus"
        store.upsert_gene(_gene(i, body), apply_gate=False)
    return store


def _delivered(store: Genome) -> list:
    docs = store.query_docs(["topic"], [], max_genes=MAX_GENES,
                            query_text="zircon quorum walrus", use_harmonic=False)
    return [d.gene_id for d in docs]


def test_coverage_rerank_lifts_full_coverage_doc(monkeypatch):
    from cymatix_context.backends import rerank_backend

    def _no_model(*a, **k):
        raise AssertionError("coverage rerank must not load a model")

    monkeypatch.setattr(rerank_backend, "score_pairs", _no_model)
    off = _store(False)
    on = _store(True)
    try:
        off_ids = _delivered(off)
        on_ids = _delivered(on)
    finally:
        off.close()
        on.close()
    target = f"g-{TARGET:02d}"
    assert target not in off_ids
    assert on_ids[0] == target
    assert len(on_ids) == len(off_ids)


def test_rerank_publishes_scores_that_agree_with_its_order():
    """Downstream (context_manager refiners, tier cuts) re-sorts candidates by
    last_query_scores; if those stay in fused order the rerank is undone.
    The seam permutes the head's own score values onto the reranked order:
    same multiset (gates see the same numbers), order now agrees."""
    off = _store(False)
    on = _store(True)
    try:
        _delivered(off)
        off_scores = dict(off.last_query_scores)
        on_ids = _delivered(on)
        on_scores = dict(on.last_query_scores)
    finally:
        off.close()
        on.close()
    head = [on_scores[g] for g in on_ids]
    assert head == sorted(head, reverse=True)
    assert sorted(on_scores.values()) == sorted(off_scores.values())
