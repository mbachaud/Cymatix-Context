"""Deterministic multi-pass depth cascade for neural cross-encoder reranking.

Pulls buried golds from deeper Tantivy BM25 ranks (r@25..50 and r@51..200)
into top-12 and tight sub-1 invalid-extra packets without any LLM rephrasing:

- Pass 1: score BM25 ranks ``1..depths[0]`` (default 24).
- Pass 2: if ``max_logit < tau_gate``, score ranks ``depths[0]+1..depths[1]`` (default 25..50).
- Pass 3: if STILL ``max_logit < tau_gate``, score ranks ``depths[1]+1..depths[2]`` (default 51..200).

100% deterministic: every candidate is scored at most once, and high-confidence
Pass-1 hits exit immediately with zero extra passes.

EXPERIMENTAL offline helper: nothing in the request pipeline calls it and it
has no config knobs. The pipeline cascade is ``[retrieval]
rerank_cascade_depths`` / ``rerank_cascade_tau`` (``xenc_cascade.py``); this
helper reuses that slice loop (``run_cascade``) and adds the
``AdaptiveNeuralPolicy`` tight-packet pick on top, for harness use.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from .tight_packet import (
    AdaptiveNeuralDecision,
    AdaptiveNeuralPolicy,
    select_adaptive_neural_packet,
)
from .xenc_cascade import run_cascade


@dataclass(frozen=True)
class DepthCascadeConfig:
    """Configuration for deterministic depth-widening neural rerank cascade."""
    depths: Tuple[int, ...] = (24, 50, 200)
    tau_gate: float = 3.6
    top_k: int = 12


@dataclass
class DepthCascadeResult:
    ranked_ids: List[str]
    ranked_logits: List[float]
    tight_decision: AdaptiveNeuralDecision
    passes_used: int
    total_scored: int
    max_logit: float
    pass_max_logits: List[float] = field(default_factory=list)


def run_depth_cascade(
    query: str,
    all_candidate_ids: Sequence[str],
    fetch_texts_fn: Callable[[Sequence[str], int], List[str]],
    score_fn: Callable[[str, Sequence[str]], List[float]],
    *,
    config: DepthCascadeConfig = DepthCascadeConfig(),
    tight_policy: AdaptiveNeuralPolicy = AdaptiveNeuralPolicy.sweet_spot(),
) -> DepthCascadeResult:
    """Run deterministic depth-widening rerank passes over ``all_candidate_ids``.

    ``fetch_texts_fn(gids, pass_index)`` returns pair-text snippets for the
    novel slice in ``pass_index`` (0-based, allowing tighter snippets on Pass 3).
    ``score_fn(query, texts)`` returns raw cross-encoder logits (e.g. from
    ``cymatix-rerank-daemon`` / ``backends.rerank_backend.score_pairs``).
    """
    if not all_candidate_ids or not config.depths:
        empty_dec = AdaptiveNeuralDecision([], 0, "abstain", -10.0)
        return DepthCascadeResult([], [], empty_dec, 0, 0, -10.0, [])

    ids = list(all_candidate_ids)
    pass_max_logits: List[float] = []

    def _score_slice(start: int, end: int, pass_idx: int) -> Optional[List[float]]:
        got = score_fn(query, fetch_texts_fn(ids[start:end], pass_idx))
        if got is None or len(got) != end - start:
            return None
        out = [float(s) for s in got]
        prior = pass_max_logits[-1] if pass_max_logits else float("-inf")
        pass_max_logits.append(max(prior, max(out)))
        return out

    # Same slicing and stop rule as the pipeline cascade (rerank_cascade_*).
    res = run_cascade(len(ids), config.depths, config.tau_gate, _score_slice)
    pool_ids = ids[: res.scored]
    pool_logits = res.scores
    pool_ranks = list(range(1, res.scored + 1))
    passes_used = res.passes
    max_logit = max(pool_logits) if pool_logits else -10.0

    order = sorted(range(len(pool_ids)), key=lambda i: -pool_logits[i])
    ranked_ids = [pool_ids[i] for i in order[: config.top_k]]
    ranked_logits = [pool_logits[i] for i in order[: config.top_k]]

    tight_dec = select_adaptive_neural_packet(
        pool_ids,
        pool_logits,
        bm25_ranks=pool_ranks,
        policy=tight_policy,
    )

    return DepthCascadeResult(
        ranked_ids=ranked_ids,
        ranked_logits=ranked_logits,
        tight_decision=tight_dec,
        passes_used=passes_used,
        total_scored=len(pool_ids),
        max_logit=max_logit,
        pass_max_logits=pass_max_logits,
    )
