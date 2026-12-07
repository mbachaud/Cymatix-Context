"""Opt-in cross-encoder depth cascade on the ``query_docs`` rerank seam.

The cascade scores the fused head in slices (default 1-24, 25-50, 51-200) and
stops widening once the best score reaches ``rerank_cascade_tau``. Only the
scored prefix is reordered; everything below it keeps the fused order. With
``rerank_cascade_depths`` empty (the default) the seam is unchanged.

No model is loaded: a fake scorer is injected through ``rerank_scorer``.
"""
from __future__ import annotations

import pytest

from cymatix_context.config import RetrievalConfig, load_config
from cymatix_context.genome import Genome
from cymatix_context.retrieval.xenc_cascade import (
    cascade_pair_text,
    query_terms,
    query_window,
    run_cascade,
)
from cymatix_context.schemas import (
    ChromatinState, EpigeneticMarkers, Gene, PromoterTags,
)

_POOL = 60


def _gid(i: int) -> str:
    return f"g-{i:02d}"


def _gene(i: int, word: str) -> Gene:
    content = f"Document {i:02d} body. It discusses {word} at length in plain prose."
    return Gene(
        gene_id=_gid(i), content=content, complement="", codons=[],
        promoter=PromoterTags(domains=["topic"], entities=[], summary=content),
        epigenetics=EpigeneticMarkers(), chromatin=ChromatinState.OPEN,
        is_fragment=False, source_id=f"src/{i:02d}.md",
    )


def _store(marker_idx: int) -> Genome:
    store = Genome(path=":memory:", dense_embedding_enabled=False, fusion_mode="rrf")
    for i in range(_POOL):
        store.upsert_gene(_gene(i, "zebra" if i == marker_idx else f"filler{i:02d}"), apply_gate=False)
    return store


def _recording_scorer(hit_score: float, miss_score: float = -5.0):
    calls: list[list[str]] = []

    def score(query, texts):
        calls.append(list(texts))
        return [hit_score if "zebra" in t else miss_score for t in texts]

    return score, calls


# ── pure helpers ────────────────────────────────────────────────────────


def test_run_cascade_stops_when_first_pass_is_confident():
    seen = []

    def score_slice(a, b, pass_idx):
        seen.append((a, b, pass_idx))
        return [5.0] + [0.0] * (b - a - 1)

    out = run_cascade(200, (24, 50, 200), 3.6, score_slice)
    assert seen == [(0, 24, 0)]
    assert out.scored == 24 and out.passes == 1 and len(out.scores) == 24


def test_run_cascade_widens_until_tau_or_depth_exhausted():
    seen = []

    def score_slice(a, b, pass_idx):
        seen.append((a, b))
        return [1.0] * (b - a)

    out = run_cascade(120, (24, 50, 200), 3.6, score_slice)
    assert seen == [(0, 24), (24, 50), (50, 120)]
    assert out.scored == 120 and out.passes == 3


def test_run_cascade_keeps_scored_prefix_when_a_later_pass_fails():
    def score_slice(a, b, pass_idx):
        return None if pass_idx == 1 else [0.5] * (b - a)

    out = run_cascade(200, (24, 50, 200), 3.6, score_slice)
    assert out.scored == 24 and out.passes == 1


def test_run_cascade_first_pass_failure_scores_nothing():
    out = run_cascade(200, (24, 50, 200), 3.6, lambda a, b, p: None)
    assert out.scored == 0 and out.scores == []


def test_query_terms_drops_stopwords_short_tokens_and_duplicates():
    assert query_terms("What is the Budget for the budget of Q3 2026?") == ["budget", "2026"]


def test_query_window_centres_on_query_terms():
    body = "x " * 2000 + "budget review meeting " + "y " * 2000
    w = query_window(body, ["budget", "meeting"], 200)
    assert len(w) == 200 and "budget review meeting" in w


def test_query_window_returns_short_text_whole():
    assert query_window("short  text\nhere", ["budget"], 200) == "short text here"


def test_cascade_pair_text_prefixes_source():
    g = _gene(3, "zebra")
    assert cascade_pair_text(g, ["zebra"], 1600).startswith("[src/03.md] ")


# ── store seam ──────────────────────────────────────────────────────────


def _ids(docs):
    return [d.gene_id for d in docs]


def test_cascade_off_by_default_is_unchanged():
    store = _store(marker_idx=40)
    try:
        assert store._rerank_cascade_depths == ()
        score, calls = _recording_scorer(9.0)
        store._rerank_enabled, store._rerank_scorer = True, score
        store.query_docs(["topic"], [], max_genes=12, query_text="unrelated question")
        assert len(calls) == 1 and len(calls[0]) == min(store._rerank_depth, _POOL)
    finally:
        store.close()


def test_cascade_confident_first_pass_scores_one_slice():
    store = _store(marker_idx=5)
    try:
        score, calls = _recording_scorer(9.0)
        store._rerank_enabled, store._rerank_scorer = True, score
        store._rerank_cascade_depths, store._rerank_cascade_tau = (24, 50, 200), 3.6
        out = store.query_docs(["topic"], [], max_genes=12, query_text="unrelated question")
        assert [len(c) for c in calls] == [24]
        assert _ids(out)[0] == _gid(5)
        assert len(out) == len(store.query_docs(["topic"], [], max_genes=12))
    finally:
        store.close()


def test_cascade_widens_to_reach_a_deep_document():
    store = _store(marker_idx=40)
    try:
        off = _ids(store.query_docs(["topic"], [], max_genes=12))
        assert _gid(40) not in off
        score, calls = _recording_scorer(9.0)
        store._rerank_enabled, store._rerank_scorer = True, score
        store._rerank_cascade_depths, store._rerank_cascade_tau = (24, 50, 200), 3.6
        out = store.query_docs(["topic"], [], max_genes=12, query_text="unrelated question")
        assert [len(c) for c in calls] == [24, 26]
        assert _ids(out)[0] == _gid(40)
        assert len(out) == len(off)
        assert store.last_signal_timings.get("xenc_passes") == 2
    finally:
        store.close()


def test_cascade_query_window_pair_text():
    store = _store(marker_idx=5)
    try:
        score, calls = _recording_scorer(9.0)
        store._rerank_enabled, store._rerank_scorer = True, score
        store._rerank_cascade_depths = (24,)
        store._rerank_pair_text = "query_window"
        store.query_docs(["topic"], [], max_genes=12, query_text="unrelated question")
        assert all(t.startswith("[src/") for t in calls[0])
    finally:
        store.close()


def test_cascade_ignored_for_coverage_model():
    store = _store(marker_idx=40)
    try:
        store._rerank_enabled, store._rerank_model = True, "coverage"
        store._rerank_cascade_depths = (24, 50, 200)
        out = store.query_docs(["topic"], [], max_genes=12, query_text="unrelated question")
        assert "xenc_passes" not in (store.last_signal_timings or {})
        assert len(out) == len(store.query_docs(["topic"], [], max_genes=12))
    finally:
        store.close()


# ── config ──────────────────────────────────────────────────────────────


def test_config_defaults_are_inert():
    r = RetrievalConfig()
    assert r.rerank_cascade_depths == [] and r.rerank_pair_text == "summary"
    assert r.rerank_cascade_tau == 3.6


@pytest.mark.parametrize("bad", [[0, 24], [50, 24], [24, 24]])
def test_config_rejects_bad_cascade_depths(bad):
    with pytest.raises(ValueError):
        RetrievalConfig(rerank_cascade_depths=bad)


def test_config_rejects_unknown_pair_text():
    with pytest.raises(ValueError):
        RetrievalConfig(rerank_pair_text="raw")


def test_toml_threads_cascade_knobs_into_store(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text(
        "[retrieval]\nrerank_cascade_depths = [24, 50, 200]\n"
        "rerank_cascade_tau = 2.5\nrerank_pair_text = \"query_window\"\n",
        encoding="utf-8",
    )
    cfg = load_config(str(p))
    assert cfg.retrieval.rerank_cascade_depths == [24, 50, 200]
    assert cfg.retrieval.rerank_cascade_tau == 2.5
    assert cfg.retrieval.rerank_pair_text == "query_window"
    from cymatix_context.sharding import build_genome_kwargs
    kw = build_genome_kwargs(cfg)
    assert kw["rerank_cascade_depths"] == (24, 50, 200)
    assert kw["rerank_cascade_tau"] == 2.5
    assert kw["rerank_pair_text"] == "query_window"
