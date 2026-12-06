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


def test_depth_cascade_config_defaults():
    rc = RetrievalConfig()
    assert rc.depth_cascade_enabled is False
    assert rc.depth_cascade_depths == [24, 50, 200]
    assert rc.depth_cascade_tau_gate == 3.6
    cfg = load_config(None)
    assert cfg.retrieval.depth_cascade_enabled is False
