"""Scale-invariant dense-free know/miss scorer + zero-label per-store null calibrator.

Designed for the Rust fast path (Tantivy + .tagidx + coverage_features) where
dense retrieval is off and raw RRF scores vary across corpus sizes.

Features (all bounded/dimensionless, zero external models):
1. ``top1_cov``          — distinct query-term coverage of rank-1 doc in [0, 1]
2. ``top1_prox``         — term proximity score of rank-1 doc in [0, 1]
3. ``top12_max_cov``     — max query-term coverage across delivered top-12 in [0, 1]
                           (prevents flagging r@3..12 delivered golds as miss!)
4. ``bm25_tag_agree``    — fraction of top-12 docs backed by BOTH fts5 and a tag tier
5. ``normalized_margin`` — (top1 - median_top12) / max(top1 - min_top12, 1e-6) in [0, 1]

Per-store unsupervised calibration (``calibrate_store_null``):
Samples random chunks from the store, synthesizes mismatched cross-doc queries
(guaranteed misses), and records empirical null quantiles so any store sizes
its own ``tau_miss`` / ``tau_know`` without human labels or corpus overfitting.
"""
from __future__ import annotations

import math
import random
import re
import statistics
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .. import native
from ..request_scoped import own_last

_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}", re.IGNORECASE)
_STOP = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was",
    "were", "not", "but", "can", "all", "one", "has", "had", "you", "your",
    "they", "their", "will", "would", "could", "should", "about", "into",
    "than", "then", "them", "these", "those", "which", "when", "where", "what",
    "who", "how", "why", "also", "been", "being", "some", "such", "only", "more",
})

FEATURE_NAMES = (
    "top1_cov",
    "top1_prox",
    "top12_max_cov",
    "bm25_tag_agree",
    "normalized_margin",
)

# Default monotone prior weights (strictly positive on every evidence feature).
DEFAULT_WEIGHTS = (0.30, 0.15, 0.35, 0.12, 0.08)


def _py_coverage_features(query: str, docs: Sequence[str]) -> List[Tuple[float, float]]:
    """Pure-Python fallback mirroring native.coverage_features for tests without ABI 9."""
    q_terms = sorted({t.lower() for t in _TOKEN_RE.findall(query) if t.lower() not in _STOP})
    if not q_terms:
        return [(0.0, 0.0) for _ in docs]
    q_set = set(q_terms)
    out: List[Tuple[float, float]] = []
    for doc in docs:
        toks = [t.lower() for t in _TOKEN_RE.findall(doc)]
        pos: Dict[str, List[int]] = {}
        for idx, tok in enumerate(toks):
            if tok in q_set:
                pos.setdefault(tok, []).append(idx)
        cov = len(pos) / len(q_set)
        if len(pos) < 2:
            prox = 1.0 if len(pos) == 1 and len(q_set) == 1 else 0.0
        else:
            # Minimum span covering one occurrence of each matched term (greedy first positions)
            firsts = sorted(v[0] for v in pos.values())
            span = max(firsts[-1] - firsts[0] + 1, 1)
            prox = min(1.0, len(pos) / span)
        out.append((cov, prox))
    return out


def extract_fast_know_features(
    query: str,
    doc_texts: Sequence[str],
    scores: Sequence[float],
    tier_contribs: Optional[Sequence[Dict[str, float]]] = None,
) -> Dict[str, float]:
    """Compute the 5 scale-invariant dense-free know/miss features."""
    if not doc_texts:
        return {k: 0.0 for k in FEATURE_NAMES}

    top_texts = list(doc_texts[:12])
    if native.has("coverage_features"):
        cov_pairs = native.coverage_features(query, top_texts)
    else:
        cov_pairs = _py_coverage_features(query, top_texts)

    top1_cov = float(cov_pairs[0][0]) if cov_pairs else 0.0
    top1_prox = float(cov_pairs[0][1]) if cov_pairs else 0.0
    top12_max_cov = max((float(c) for c, _ in cov_pairs), default=0.0)

    bm25_tag_agree = 0.0
    if tier_contribs:
        top_tc = list(tier_contribs[:12])
        agreed = sum(
            1
            for tc in top_tc
            if ("fts5" in tc) and ("tag_exact" in tc or "tag_prefix" in tc or "lex_anchor" in tc)
        )
        bm25_tag_agree = agreed / max(len(top_tc), 1)

    top_scores = [float(s) for s in scores[:12]]
    if len(top_scores) >= 2:
        hi = top_scores[0]
        lo = min(top_scores)
        med = statistics.median(top_scores)
        denom = hi - lo
        normalized_margin = max(0.0, min(1.0, (hi - med) / denom)) if denom > 1e-9 else 0.0
    else:
        normalized_margin = 1.0 if top_scores else 0.0

    return {
        "top1_cov": round(top1_cov, 6),
        "top1_prox": round(top1_prox, 6),
        "top12_max_cov": round(top12_max_cov, 6),
        "bm25_tag_agree": round(bm25_tag_agree, 6),
        "normalized_margin": round(normalized_margin, 6),
    }


def score_fast_know(
    features: Dict[str, float],
    weights: Sequence[float] = DEFAULT_WEIGHTS,
) -> float:
    """Linear monotone composite score in [0, 1]."""
    total_w = sum(weights) or 1.0
    raw = sum(float(features.get(name, 0.0)) * float(w) for name, w in zip(FEATURE_NAMES, weights))
    return max(0.0, min(1.0, raw / total_w))


@dataclass
class NullCalibration:
    """Per-store empirical null distribution for split-conformal know/miss gating."""
    n_null: int
    null_p50: float
    null_p80: float
    null_p90: float
    null_p95: float
    tau_miss: float
    tau_know: float
    buckets: Optional[Dict[int, Tuple[float, float]]] = None  # length -> (tau_miss, tau_know)

    def thresholds_for_query(self, query: str) -> Tuple[float, float]:
        """Return length-matched (tau_miss, tau_know) for *query*."""
        if not self.buckets:
            return (self.tau_miss, self.tau_know)
        q_len = max(1, len({t.lower() for t in _TOKEN_RE.findall(query) if t.lower() not in _STOP}))
        nearest = min(self.buckets.keys(), key=lambda b: abs(b - q_len))
        return self.buckets[nearest]

    def classify(self, score: float, query: str = "") -> str:
        """Three-state decision: 'know' | 'uncertain' | 'miss'."""
        t_miss, t_know = self.thresholds_for_query(query) if query else (self.tau_miss, self.tau_know)
        if score >= t_know:
            return "know"
        if score <= t_miss:
            return "miss"
        return "uncertain"


def split_conformal_quantile(values: Sequence[float], alpha: float) -> float:
    """Finite-sample split-conformal (1 - alpha) upper quantile."""
    if not values:
        return 1.0
    s = sorted(float(v) for v in values)
    n = len(s)
    idx = min(n - 1, max(0, math.ceil((n + 1) * (1.0 - alpha)) - 1))
    return s[idx]


def calibrate_store_null(
    store,
    *,
    n_queries: int = 96,
    seed: int = 42,
    alpha_know: float = 0.10,
    alpha_miss: float = 0.50,
    length_buckets: Sequence[int] = (4, 8, 16, 24),
    weights: Sequence[float] = DEFAULT_WEIGHTS,
) -> NullCalibration:
    """Zero-label per-store calibration using length-matched mismatched null queries.

    Constructs synthetic mismatched queries across ``length_buckets`` (each term
    drawn from a distinct random document) so live queries of any length are
    compared against a null distribution of the *same* query length.
    """
    rng = random.Random(seed)
    rows = store.read_conn.execute(
        "SELECT gene_id, content FROM genes WHERE compression_tier != 'heterochromatin' LIMIT 2000"
    ).fetchall()
    if len(rows) < 4:
        return NullCalibration(0, 0.0, 0.0, 0.0, 0.0, tau_miss=0.25, tau_know=0.55)

    doc_tokens: List[List[str]] = []
    for r in rows:
        toks = list({
            t.lower() for t in _TOKEN_RE.findall(str(r["content"] or "")[:1500])
            if t.lower() not in _STOP and len(t) >= 4
        })
        if len(toks) >= 3:
            doc_tokens.append(toks)
    if len(doc_tokens) < 4:
        return NullCalibration(0, 0.0, 0.0, 0.0, 0.0, tau_miss=0.25, tau_know=0.55)

    buckets_list = [max(2, int(b)) for b in length_buckets]
    per_bucket = max(4, n_queries // max(len(buckets_list), 1))
    all_scores: List[float] = []
    bucket_thresholds: Dict[int, Tuple[float, float]] = {}

    for blen in buckets_list:
        b_scores: List[float] = []
        for _ in range(per_bucket):
            # Sample blen terms from distinct random documents (or with replacement if store is tiny)
            if len(doc_tokens) >= blen:
                picks = rng.sample(doc_tokens, k=blen)
            else:
                picks = [rng.choice(doc_tokens) for _ in range(blen)]
            q_terms = [rng.choice(toks) for toks in picks]
            q = " ".join(q_terms)
            docs = store.query_docs(
                domains=q_terms[:8],
                entities=[],
                query_text=q,
                max_genes=12,
                read_only=True,
            )
            texts = [d.content for d in docs]
            # own_last: this thread's publication, not a concurrent query's.
            score_map = own_last(store, "last_query_scores", {}) or {}
            tc_map = own_last(store, "last_tier_contributions", {}) or {}
            sc = [float(score_map.get(d.gene_id, 0.0)) for d in docs]
            tcs = [tc_map.get(d.gene_id, {}) for d in docs]
            feats = extract_fast_know_features(q, texts, sc, tcs)
            s = score_fast_know(feats, weights=weights)
            b_scores.append(s)
            all_scores.append(s)
        bucket_thresholds[blen] = (
            round(split_conformal_quantile(b_scores, alpha_miss), 4),
            round(split_conformal_quantile(b_scores, alpha_know), 4),
        )

    return NullCalibration(
        n_null=len(all_scores),
        null_p50=round(split_conformal_quantile(all_scores, 0.50), 4),
        null_p80=round(split_conformal_quantile(all_scores, 0.20), 4),
        null_p90=round(split_conformal_quantile(all_scores, 0.10), 4),
        null_p95=round(split_conformal_quantile(all_scores, 0.05), 4),
        tau_miss=round(split_conformal_quantile(all_scores, alpha_miss), 4),
        tau_know=round(split_conformal_quantile(all_scores, alpha_know), 4),
        buckets=bucket_thresholds,
    )
