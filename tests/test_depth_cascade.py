"""Unit tests for deterministic multi-pass neural depth cascade."""
from __future__ import annotations

from cymatix_context.config import RetrievalConfig, load_config
from cymatix_context.retrieval.depth_cascade import DepthCascadeConfig, run_depth_cascade


def test_depth_cascade_stops_on_pass1_when_confident():
    ids = [f"g{i}" for i in range(1, 201)]
    calls = []

    def _fetch(slice_ids, pass_idx):
        calls.append((pass_idx, len(slice_ids)))
        return [f"text_{g}" for g in slice_ids]

    def _score(_q, texts):
        return [5.0 if t == "text_g3" else 0.5 for t in texts]

    res = run_depth_cascade("q", ids, _fetch, _score, config=DepthCascadeConfig(depths=(24, 50, 200), tau_gate=3.6))
    assert res.passes_used == 1
    assert res.total_scored == 24
    assert calls == [(0, 24)]
    assert res.ranked_ids[0] == "g3"
    assert res.tight_decision.selected_ids == ["g3"]


def test_depth_cascade_rescues_gold_in_pass2_and_stops_before_pass3():
    ids = [f"g{i}" for i in range(1, 201)]
    calls = []

    def _fetch(slice_ids, pass_idx):
        calls.append((pass_idx, len(slice_ids)))
        return [f"text_{g}" for g in slice_ids]

    def _score(_q, texts):
        return [4.8 if t == "text_g40" else 1.2 for t in texts]

    res = run_depth_cascade("q", ids, _fetch, _score, config=DepthCascadeConfig(depths=(24, 50, 200), tau_gate=3.6))
    assert res.passes_used == 2
    assert res.total_scored == 50
    assert calls == [(0, 24), (1, 26)]
    assert res.ranked_ids[0] == "g40"


def test_depth_cascade_reaches_pass3_and_rescues_rank_150():
    ids = [f"g{i}" for i in range(1, 201)]
    calls = []

    def _fetch(slice_ids, pass_idx):
        calls.append((pass_idx, len(slice_ids)))
        return [f"text_{g}" for g in slice_ids]

    def _score(_q, texts):
        return [4.9 if t == "text_g150" else 1.0 for t in texts]

    res = run_depth_cascade("q", ids, _fetch, _score, config=DepthCascadeConfig(depths=(24, 50, 200), tau_gate=3.6))
    assert res.passes_used == 3
    assert res.total_scored == 200
    assert calls == [(0, 24), (1, 26), (2, 150)]
    assert res.ranked_ids[0] == "g150"
    assert "g150" in res.tight_decision.selected_ids


def test_no_dead_depth_cascade_config_knobs():
    """run_depth_cascade is an offline helper with no pipeline caller; the
    pipeline cascade is configured by [retrieval] rerank_cascade_depths /
    rerank_cascade_tau (retrieval/xenc_cascade.py). A depth_cascade_* key would
    be read and then ignored, so setting it would silently do nothing."""
    rc = RetrievalConfig()
    assert not [f for f in vars(rc) if f.startswith("depth_cascade")]
    cfg = load_config(None)
    assert not [f for f in vars(cfg.retrieval) if f.startswith("depth_cascade")]
    from pathlib import Path

    toml_text = (Path(__file__).resolve().parents[1] / "cymatix.toml").read_text(encoding="utf-8")
    assert "depth_cascade_" not in toml_text


def test_depth_cascade_stops_when_scorer_returns_wrong_count():
    """A scorer reply whose length does not match the slice is a failure: stop
    and keep the prefix already scored (the xenc_cascade.run_cascade contract),
    never zip-truncate and keep widening."""
    ids = [f"g{i}" for i in range(1, 201)]
    calls = []

    def _fetch(slice_ids, pass_idx):
        calls.append((pass_idx, len(slice_ids)))
        return [f"text_{g}" for g in slice_ids]

    def _score(_q, texts):
        if len(texts) == 24:
            return [1.0] * 24
        return [1.0] * (len(texts) - 1)  # short reply on pass 2

    res = run_depth_cascade("q", ids, _fetch, _score, config=DepthCascadeConfig(depths=(24, 50, 200), tau_gate=3.6))
    assert res.passes_used == 1
    assert res.total_scored == 24
    assert calls == [(0, 24), (1, 26)]


def test_depth_cascade_slices_match_pipeline_run_cascade():
    """Same depths + tau -> the same slices as the wired pipeline cascade."""
    from cymatix_context.retrieval.xenc_cascade import run_cascade

    ids = [f"g{i}" for i in range(1, 121)]
    logit = {f"text_g{i}": (4.0 if i == 77 else 0.5) for i in range(1, 121)}
    helper_calls = []

    def _fetch(slice_ids, pass_idx):
        helper_calls.append((pass_idx, len(slice_ids)))
        return [f"text_{g}" for g in slice_ids]

    def _score(_q, texts):
        return [logit[t] for t in texts]

    res = run_depth_cascade("q", ids, _fetch, _score, config=DepthCascadeConfig(depths=(24, 50, 200), tau_gate=3.6))

    pipe_calls = []

    def _slice(start, end, pass_idx):
        pipe_calls.append((pass_idx, end - start))
        return [logit[f"text_{g}"] for g in ids[start:end]]

    pipe = run_cascade(len(ids), [24, 50, 200], 3.6, _slice)
    assert helper_calls == pipe_calls
    assert res.passes_used == pipe.passes
    assert res.total_scored == pipe.scored
