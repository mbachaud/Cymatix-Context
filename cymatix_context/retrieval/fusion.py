"""Reciprocal Rank Fusion (RRF) accumulator.

Spec: ``docs/specs/2026-05-08-stage-3-rrf-fusion.md`` §4-§5.

Replaces the additive ``gene_scores[gid] += tier_score`` accumulator in
``Genome.query_docs()`` with rank-level fusion (Cormack 2009).

Per-tier scores are non-commensurate — FTS5 negative-bm25, BGE cosine
∈[-1,1], tags exact ∈ {0, 3.0}, harmonic ∈ {0..3}, filename_anchor
4.0 per match — so summing them lets one over-scaled tier dominate. RRF
operates on ranks, which are scale-invariant.

For each document ``d`` and each participating tier ``t``::

    score(d) = Σ_{t ∈ tiers}  weight_t · 1 / (k + rank_t(d))

where ``rank_t(d)`` is ``d``'s 1-based rank in tier ``t``'s
descending-score-ordered list. Documents not present in tier ``t`` contribute
0. ``k = 60`` is the Cormack default.

Ties: stable rank-by-(score desc, gene_id asc). Documents with bitwise-equal
float scores get adjacent ranks (NOT shared rank — this keeps RRF
monotone in input order and makes the test plan §10 deterministic).

This module is a **pure data structure**. It has no SQL, no KnowledgeStore
coupling, no telemetry side effects. The caller (``genome.py``) drives
it: each tier site computes its raw scores, calls ``add_tier(...)``, and
at the end calls ``top_k(limit)`` for the fused ranking.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Sequence, Tuple


__all__ = ["Fuser", "DEFAULT_RRF_K"]


# Cormack 2009 literature constant. The original IR paper used 60 across
# TREC tracks and showed insensitivity in [10, 100]. NOTE (2026-08-28): this
# is NOT the shipped per-store default any more — wave-1 ranking-under-width
# graduated ``[retrieval] rrf_k`` to 20 (RetrievalConfig.rrf_k, threaded to
# every per-store Fuser at knowledge_store.py ``k=self._rrf_k``). This
# constant still governs the two UNMEASURED bare-construction sites — the
# cross-shard merge fuser (shard_router.py) and Fuser() with no k —
# deliberately left at 60 until a receipt covers them.
DEFAULT_RRF_K: int = 60


@dataclass
class Fuser:
    """Reciprocal Rank Fusion accumulator.

    Lifecycle::

        fuser = Fuser(k=60)
        fuser.add_tier("fts5", [(gid, score), ...], weight=3.0)
        fuser.add_tier("dense", [(gid, cosine), ...], weight=1.0)
        ...
        ranked = fuser.top_k(limit=12)   # [(gid, fused_score), ...]

    Tiers may be added in any order. Documents appearing in multiple tiers
    accumulate independent contributions per spec §8 ("tied-tier
    semantics: independent contribution per tier; no max, no min, no
    per-document cap").

    A tier with ``weight == 0.0`` is silently a no-op — useful for the
    ``test_rrf_with_zero_weights_disables_tier`` case in §10.

    **Rank/score gate (issue #260).** ``gate_top_m`` and ``gate_min_score``
    restrict *which* of a tier's ranked entries are allowed to contribute RRF
    mass, per-arm and independently:

    * ``gate_top_m > 0`` — a tier contributes only for its top-``M`` ranks; its
      rank-(M+1)-and-deeper entries are dropped. This is scale-free (it acts on
      ranks, not raw scores) so a single value is honest across every arm.
    * ``gate_min_score != 0.0`` — a tier's entry contributes only when its raw
      arm score is ``>= gate_min_score``. Raw scores are **non-commensurate
      across arms** (FTS negative-bm25 vs BGE cosine vs tag {0,3}), so a single
      float floor is only meaningful when the operator knows the arm mix; prefer
      ``gate_top_m`` for a mixed-arm store (see issue #260 / the PR).

    Both default to the ungated sentinel (``0`` / ``0.0``), which reproduces the
    pre-gate accumulation **bit-for-bit** — the gate only ever removes deep /
    low-confidence contributions, never reorders or reweights kept ones. The
    motivating failure (829K ERB blob, `docs/research/2026-07-11-overnight-bench-results.md`
    P7'): unconditional RRF let the dense arm's near-random deep-rank signal
    (median gold rank 50,357 in a ~178K pool) demote a gold that lexical ranked
    well — fused gd_id-given-pooled 0.156 (10/64) vs lexical 0.333 (21/63), a
    sign flip below lexical. Gating the dense arm to its trustworthy top ranks
    lets it help when confident and fall back to lexical when it is noise.
    """

    k: int = DEFAULT_RRF_K

    # Issue #260 rank/score gate. Sentinels 0 / 0.0 == ungated (byte-identical
    # to the pre-gate Fuser). See the class docstring for the arm-scale caveat
    # on gate_min_score.
    gate_top_m: int = 0
    gate_min_score: float = 0.0

    # Speed path (ABI v9): a native accumulator that keeps tiers and scores
    # only the ids ``scores_for_ids`` asks for. Exact against the eager one;
    # ``all_scores`` / ``top_k`` / ``len`` replay every tier, so use it only
    # where the caller projects a subset (query_docs' RRF branch).
    lazy: bool = False

    # gene_id -> accumulated fused score
    _scores: Dict[str, float] = field(default_factory=dict)

    # Tiers seen so far (preserved for telemetry / debug introspection;
    # NOT used in the fusion math). Each entry is the tier name, in
    # add_tier call order.
    _tiers_seen: List[str] = field(default_factory=list)

    # Optional Rust RRF accumulator (#552, ABI v5). None when native is off.
    _native: object = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self._scores:
            from .. import native as _native_mod
            self._native = None
            if self.lazy:
                self._native = _native_mod.new_lazy_rrf(
                    self.k, self.gate_top_m, self.gate_min_score,
                )
            if self._native is None:
                self._native = _native_mod.new_rrf_fuser(
                    self.k, self.gate_top_m, self.gate_min_score,
                )

    def add_tier_native(self, tier_name: str, tier: object, weight: float = 1.0) -> None:
        """Register a tier held as a ``NativeTier`` handle.

        Passed to a lazy native accumulator without crossing into Python;
        any other accumulator gets the materialized list via ``add_tier``.
        """
        if weight == 0.0 or not len(tier):
            return
        if self._native is not None and hasattr(self._native, "add_tier_handle"):
            try:
                self._native.add_tier_handle(tier, float(weight))
                self._tiers_seen.append(tier_name)
                return
            except Exception:
                self._scores = self._native.all_scores()
                self._native = None
        self.add_tier(tier_name, tier.to_list(), weight)

    def add_tier(
        self,
        tier_name: str,
        ranked_ids: Sequence[Tuple[str, float]],
        weight: float = 1.0,
    ) -> None:
        """Register a tier's ranked output.

        ``ranked_ids`` is an iterable of ``(gene_id, raw_score)`` pairs.
        It does NOT need to be pre-sorted — the Fuser sorts internally
        by ``(score desc, gene_id asc)`` to guarantee deterministic ranks
        even when callers feed dict-iteration order. This matters because
        Python dict iteration is insertion-ordered, but two callers
        building the same dict in different orders would otherwise
        produce different RRF ranks.

        Documents with bitwise-equal float scores get adjacent ranks broken
        by ``gene_id`` ascending (spec §4: "NOT shared rank — keeps RRF
        monotone in input order"). Tied scores DO get different ranks
        and therefore different ``1/(k+rank)`` contributions. This is
        intentional: shared ranks would create non-monotone behavior on
        zero-weight tier swaps.

        ``weight == 0.0`` short-circuits — the tier contributes nothing,
        which is the contract for ``test_rrf_with_zero_weights_disables_tier``.

        ``ranked_ids`` may be empty (tier didn't fire); this is a no-op.

        Issue #260 gate: when ``gate_top_m > 0`` this tier contributes only for
        its top-``M`` ranks; when ``gate_min_score != 0.0`` it contributes only
        for entries whose raw score is ``>= gate_min_score``. Both gates keep a
        *prefix* of the ``(score desc, gene_id asc)`` order (ranks ascend, scores
        are non-increasing), so a single ``break`` is exact for either. With the
        sentinels (``0`` / ``0.0``) neither branch fires and every entry
        contributes exactly as before.
        """
        if weight == 0.0:
            # Per §7: zero-weight is the operator's "disable this tier"
            # knob. Recording the tier as seen would falsely show it on
            # debug introspection, so skip the bookkeeping too.
            return
        if not ranked_ids:
            return

        if self._native is not None:
            try:
                pairs_list = ranked_ids if isinstance(ranked_ids, list) else list(ranked_ids)
                self._native.add_tier(pairs_list, float(weight))
                self._tiers_seen.append(tier_name)
                return
            except Exception:
                # Fall back to Python seamlessly (e.g. NaN or non-str gene_id).
                self._scores = self._native.all_scores()
                self._native = None

        # Sort by (-score, gene_id) for stable, deterministic ranks.
        # Negating the score flips the natural ascending sort. Tying on
        # gene_id ascending breaks bitwise-equal scores deterministically.
        # We materialize to a list because ``ranked_ids`` may be a
        # generator.
        sorted_pairs = sorted(
            ranked_ids,
            key=lambda pair: (-float(pair[1]), str(pair[0])),
        )

        k = self.k
        # Issue #260 gate thresholds. 0 / 0.0 are the ungated sentinels — the
        # ``if top_m``/``if min_score`` truthiness checks then never fire, so the
        # kept set and every contribution are bit-identical to the pre-gate path.
        top_m = self.gate_top_m
        min_score = self.gate_min_score
        for rank, (gid, _score) in enumerate(sorted_pairs, start=1):
            # sorted_pairs is rank-ascending / score-non-increasing, so once a
            # gate trips no later entry can qualify — break, don't continue.
            if top_m and rank > top_m:
                break
            if min_score and float(_score) < min_score:
                break
            # 1-based rank per Cormack 2009. RRF score contribution for
            # this document from this tier:
            contribution = weight / (k + rank)
            self._scores[gid] = self._scores.get(gid, 0.0) + contribution

        self._tiers_seen.append(tier_name)

    def top_k(self, limit: int) -> List[Tuple[str, float]]:
        """Return the top-``limit`` documents by fused score.

        Output: ``[(gene_id, fused_score), ...]`` sorted descending by
        fused score, ties broken by ``gene_id`` ascending (matches the
        ``add_tier`` tie-break so the global ordering is consistent).

        ``limit <= 0`` returns ``[]``. ``limit > len(scores)`` returns
        all scored documents.
        """
        if limit <= 0:
            return []
        if self._native is not None:
            return self._native.top_k(limit)
        if not self._scores:
            return []

        # Sort by (-fused_score, gene_id) so highest-score wins, ties
        # broken deterministically by gene_id ascending.
        ordered = sorted(
            self._scores.items(),
            key=lambda kv: (-kv[1], kv[0]),
        )
        return ordered[:limit]

    def all_scores(self) -> Dict[str, float]:
        """Return a copy of the full fused-score map.

        Used by genome.py to populate ``last_query_scores`` under the
        ``fusion_mode == "rrf"`` branch (spec §5). Returned dict is a
        copy — mutating it does not affect the Fuser.
        """
        if self._native is not None:
            return self._native.all_scores()
        return dict(self._scores)

    def scores_for_ids(self, ids: Iterable[str]) -> Dict[str, float]:
        """Return fused scores for a specific subset of gene_ids (default 0.0), preserving input order."""
        id_list = ids if isinstance(ids, list) else list(ids)
        if self._native is not None:
            return dict(self._native.scores_for_ids(id_list))
        return {gid: self._scores.get(gid, 0.0) for gid in id_list}

    def tiers_seen(self) -> List[str]:
        """Return the ordered list of tier names that contributed.

        Used by tests (``test_rrf_telemetry_emits_raw_pre_rrf``) and the
        debug log line in ``query_genes``. Read-only snapshot.
        """
        return list(self._tiers_seen)

    def __len__(self) -> int:
        """Number of distinct documents scored across all tiers."""
        if self._native is not None:
            return len(self._native)
        return len(self._scores)

    def __contains__(self, gene_id: str) -> bool:
        """Check whether a document received any tier contribution."""
        if self._native is not None:
            return self._native.scores_for_ids([gene_id])[0][1] != 0.0 or gene_id in self._native.all_scores()
        return gene_id in self._scores


def rank_by_score(
    pairs: Iterable[Tuple[str, float]],
) -> List[Tuple[str, int]]:
    """Helper: return ``[(gene_id, rank), ...]`` sorted by score desc.

    Convenience for callers that want to inspect ranks directly (e.g.
    benchmarks, eval harnesses). Same tie-break as ``Fuser.add_tier``
    so the ranks line up.

    Not used by ``Fuser`` itself — kept here so the rank-computation
    rule lives in one place.
    """
    sorted_pairs = sorted(
        pairs,
        key=lambda pair: (-float(pair[1]), str(pair[0])),
    )
    return [(gid, idx) for idx, (gid, _) in enumerate(sorted_pairs, start=1)]
