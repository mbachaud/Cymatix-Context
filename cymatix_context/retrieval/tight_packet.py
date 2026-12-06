"""Dynamic tight-packet selection (r@1..3) and rank-prior neural logit pruning.

Built to minimize invalid extra documents (e.g. ERB judge penalty) while
preserving high delivered recall:

1. ``select_tight_packet`` (zero-LLM fast path): uses scale-invariant
   ``know_fast`` coverage + rank-1/rank-2 score separation to cut a 12-doc
   packet down to 1 doc on sharp winners, 2 docs on moderate winners, or 0 docs
   on pure zero-coverage lexical craters.
2. ``fuse_rank_prior_and_logits`` + ``prune_by_relative_margin`` (neural path):
   blends PR #599's fast-path rank prior with cross-encoder logits (so a short-
   context reranker never demotes a strong rank-1 lexical hit) and prunes by
   relative logit drop ``logit_i >= logit_1 - delta`` rather than an
   uncalibrated absolute sigmoid threshold.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from ..scoring.know_fast import extract_fast_know_features


@dataclass(frozen=True)
class TightPacketPolicy:
    """Thresholds for zero-LLM dynamic r@1..2 tight-packet selection."""
    sharp_cov: float = 0.55       # top1_cov >= sharp_cov and sep >= sharp_sep -> ship 1 doc
    sharp_sep: float = 0.08       # relative score separation (s1 - s2) / max(s1, eps)
    moderate_cov: float = 0.35    # top1_cov >= moderate_cov -> ship up to max_moderate_docs
    abstain_cov: float = 0.08     # top12_max_cov < abstain_cov -> abstain (0 docs)
    max_moderate_docs: int = 2    # cap on moderate KNOW (keeps avg invalid-extra < 1.0)
    max_uncertain_docs: int = 2   # cap on uncertain band (keeps avg invalid-extra < 1.0)


@dataclass
class TightPacketResult:
    selected_ids: List[str]
    tier: str                     # "sharp_r1" | "moderate_r2" | "uncertain" | "abstain"
    top1_cov: float
    top12_max_cov: float
    top12_sep: float


def select_tight_packet(
    query: str,
    candidate_ids: Sequence[str],
    candidate_texts: Sequence[str],
    scores: Sequence[float],
    tier_contribs: Optional[Sequence[Dict[str, float]]] = None,
    policy: TightPacketPolicy = TightPacketPolicy(),
) -> TightPacketResult:
    """Zero-LLM dynamic packet pruner: returns 0, 1, or 2 doc IDs."""
    if not candidate_ids:
        return TightPacketResult([], "abstain", 0.0, 0.0, 0.0)

    tcs = list(tier_contribs) if tier_contribs is not None else [{} for _ in candidate_ids]
    feats = extract_fast_know_features(query, candidate_texts, scores, tcs)
    top1_cov = float(feats["top1_cov"])
    top12_max_cov = float(feats["top12_max_cov"])

    sc = [float(s) for s in scores]
    top12_sep = ((sc[0] - sc[1]) / max(abs(sc[0]), 1e-6)) if len(sc) >= 2 else 1.0
    top12_sep = max(0.0, min(1.0, top12_sep))

    # Pure lexical crater -> abstain cleanly (0 invalid extra docs)
    if top12_max_cov < policy.abstain_cov:
        return TightPacketResult([], "abstain", top1_cov, top12_max_cov, top12_sep)

    # Sharp rank-1 winner -> ship r@1 (0 invalid extra docs when rank-1 is gold)
    if top1_cov >= policy.sharp_cov and top12_sep >= policy.sharp_sep:
        return TightPacketResult(
            [candidate_ids[0]], "sharp_r1", top1_cov, top12_max_cov, top12_sep,
        )

    # Moderate confidence -> ship up to max_moderate_docs (default 2)
    if top1_cov >= policy.moderate_cov:
        k = min(len(candidate_ids), max(1, policy.max_moderate_docs))
        return TightPacketResult(
            list(candidate_ids[:k]), "moderate_r2", top1_cov, top12_max_cov, top12_sep,
        )

    # Uncertain -> keep top max_uncertain_docs (default 2)
    k = min(len(candidate_ids), max(1, policy.max_uncertain_docs))
    return TightPacketResult(
        list(candidate_ids[:k]), "uncertain", top1_cov, top12_max_cov, top12_sep,
    )


def fuse_rank_prior_and_logits(
    candidate_ids: Sequence[str],
    xenc_logits: Sequence[float],
    *,
    prior_weight: float = 0.45,
    rrf_k: float = 10.0,
) -> List[Tuple[str, float]]:
    """Fuse fast-path rank prior with z-normalized cross-encoder logits.

    Preserves strong PR #599 lexical rank-1 hits while allowing decisive
    cross-encoder signals to promote buried golds (e.g. SWE-bench).
    """
    n = min(len(candidate_ids), len(xenc_logits))
    if n == 0:
        return []
    logits = [float(x) for x in xenc_logits[:n]]
    mean_l = sum(logits) / n
    var_l = sum((x - mean_l) ** 2 for x in logits) / max(n, 1)
    std_l = max(var_l ** 0.5, 1e-6)

    # Rank prior normalized into [0, 1]
    priors = [1.0 / (rrf_k + i) for i in range(n)]
    p_max = max(priors)
    p_min = min(priors)
    p_span = max(p_max - p_min, 1e-6)

    fused: List[Tuple[str, float]] = []
    for i in range(n):
        z_logit = (logits[i] - mean_l) / std_l
        p_norm = (priors[i] - p_min) / p_span
        score = (1.0 - prior_weight) * z_logit + prior_weight * (2.0 * p_norm - 1.0)
        fused.append((candidate_ids[i], score))
    fused.sort(key=lambda kv: -kv[1])
    return fused


def prune_by_relative_margin(
    fused_ranked: Sequence[Tuple[str, float]],
    *,
    sharp_margin: float = 0.65,
    keep_delta: float = 0.55,
    max_docs: int = 3,
) -> List[str]:
    """Prune fused-ranked docs by relative drop from rank-1 (no raw-sigmoid abstain bug).

    - If rank-1 beats rank-2 by >= ``sharp_margin`` -> ship 1 doc (r@1).
    - Otherwise keep docs within ``keep_delta`` of rank-1, capped at ``max_docs``.
    """
    if not fused_ranked:
        return []
    ordered = sorted(fused_ranked, key=lambda kv: -kv[1])
    s1 = float(ordered[0][1])
    if len(ordered) == 1:
        return [ordered[0][0]]
    s2 = float(ordered[1][1])
    if (s1 - s2) >= sharp_margin:
        return [ordered[0][0]]
    kept = [ordered[0][0]]
    for gid, s in ordered[1 : max(1, max_docs)]:
        if (s1 - float(s)) <= keep_delta:
            kept.append(gid)
    return kept
