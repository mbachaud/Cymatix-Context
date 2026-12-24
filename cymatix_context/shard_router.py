"""ShardRouter — federated query across category shard .db files.

Task 2 of phase-2 sharding (docs/specs/2026-04-17-knowledge store-sharding-plan.md).

Owns main.db (routing + fingerprint_index) and a lazy cache of KnowledgeStore
instances for each category shard. On query, picks the shards that hold a
query term, fans out the query to each, merges results by score,
returns the top-K.

V1 design decisions:
- **Router fusion**: each shard runs its full query_genes (existing
  fusion math untouched), router merges by raw score. FTS BM25 is
  corpus-local, which means cross-shard scores are not perfectly
  calibrated — accepted for V1, revisit if round-trip validation
  shows regression. (See spec §"Open decisions".)
- **FTS5 placement**: unchanged. Each shard keeps its own FTS; main.db
  has only the fingerprint_index, which locates a document's shard by id.
- **Shard selection**: each shard's own text and tag indexes say whether it
  holds a query term (see ``ShardRouter.route``).

Not in this task:
- Ingest-time routing (Task 6)
- CymatixContextManager integration behind CYMATIX_USE_SHARDS flag (Task 7)
- Cross-shard FTS bloom prefilter (deferred)
"""

from __future__ import annotations

import contextvars
import logging
import math
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from .request_scoped import LastQueryValue, own_last
from typing import Any, Dict, List, Optional, Tuple

from .genome import Genome
from .hardware import sqlite_memory_budget
from .open_files import ensure_for_shards
from .retrieval.profiles import bind_active_profile
from .schemas import Gene
from .shard_schema import list_shards, open_main_db

log = logging.getLogger(__name__)


def _shard_has_tag(shard: Genome, terms: List[str]) -> bool:
    """True if any document in ``shard`` has a tag equal to or starting with a term."""
    try:
        conn = shard.read_conn
        return any(
            conn.execute(
                "SELECT 1 FROM promoter_index WHERE tag_value >= ? AND tag_value < ? LIMIT 1",
                (t, t + "\U0010ffff"),
            ).fetchone() is not None
            for t in terms
        )
    except Exception:
        log.warning("tag probe failed; searching the shard anyway", exc_info=True)
        return True


def shard_fanout_workers(n_shards: Optional[int] = None) -> int:
    """Worker count for concurrent shard fan-out.

    Resolution order (issue #206, 2026-06-12):

    1. ``CYMATIX_SHARD_WORKERS`` set and parseable → that value (explicit env
       always wins; ``CYMATIX_SHARD_WORKERS=1`` forces the serial path). An
       unparseable value keeps the legacy behavior and forces serial.
    2. Env unset/empty and ``n_shards`` (the routed-shard count for this
       query) > 4 → :func:`cymatix_context.parallel.auto_shard_workers`
       sizes the pool from VRAM/CPU headroom. Evidence: the serial default
       measured 5 min/query at 829K genes / 100 shards vs ~55s at 8
       workers (issue #206, 2026-06-12) — an unconfigured large store was
       paying a 5x-plus latency tax for a knob nobody knew existed.
    3. Otherwise ``1`` → serial fan-out, byte-identical to the
       pre-parallel path. Small/monolithic stores (≤4 routed shards) and
       the determinism regression tests keep the serial reference oracle
       by default (``tests/test_shard_router.py`` pins workers explicitly
       via the env var).

    Parallel fan-out only changes *when* each per-shard fetch runs — the
    accumulation/merge stays in deterministic ``shard_names`` order, so
    ranked output is byte-identical at any worker count.
    """
    raw = os.environ.get("CYMATIX_SHARD_WORKERS", "").strip()
    if not raw:
        if n_shards is not None and n_shards > 4:
            try:
                from .parallel import auto_shard_workers
                return max(1, int(auto_shard_workers()))
            except Exception:  # pragma: no cover - sizer probe failure
                log.warning(
                    "auto shard-worker sizing failed; falling back to serial",
                    exc_info=True,
                )
                return 1
        return 1
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


# ── Cross-shard BM25 IDF normalization (#118) ────────────────────────
#
# BM25 IDF is corpus-local: each shard computes IDF over its own docs
# only, so a term that's rare globally but common in one shard gets a
# small IDF locally — and the BM25 contribution that flows into
# Genome.last_query_scores is artificially compressed for that shard.
# When the router merges across shards, those compressed scores compete
# unfairly with shards where the term is rare locally and IDF is large.
#
# The shard-correction multiplier ``m_shard`` rescales a shard's
# scores by the ratio of cumulative global IDF to cumulative local IDF
# (weighted by global IDF so rare terms dominate, mirroring BM25's
# own weighting). Clipped to a bounded range to keep extreme single-term
# l_idf≈0 cases from blowing up the merge.
#
# Note this is an APPROXIMATION — BM25's per-document score is a sum
# over (IDF · TF-normalized) terms, not strictly proportional to the
# IDF aggregate. The approximation is good enough for cross-shard
# RANKING (we only need monotone shifts), as confirmed empirically on
# the medium-sharded bench (#118).
IDF_EPS = 1e-3                # floor for local IDF to avoid divide-by-zero
IDF_CLIP_LO = 0.5             # clip range for m_shard
IDF_CLIP_HI = 3.0


# ── Cross-shard co-activation expansion (#120) ───────────────────────
#
# Blob mode pulls docs reachable via 1-hop ``harmonic_links`` edges from
# the BM25 candidate set into the result (``KnowledgeStore._expand_coactivated``
# → ``storage.co_activation.expand_coactivated``). That is how a
# README.md / CLAUDE.md doc surfaces even when its direct keyword match
# is weak — it is linked from a more-specific doc that DOES match.
#
# Sharded mode's ``harmonic_links`` table is intra-shard only, and the
# router has no cross-shard expansion pass, so a gold doc reachable only
# via a harmonic link from a doc in a DIFFERENT shard never surfaces.
# The pass below is the sharded equivalent: after the IDF-corrected RRF
# merge produces a top-K candidate set, each candidate's harmonic links
# are read from its owning shard, the linked gene_ids are resolved to
# their shards via ``fingerprint_index``, and the linked docs are merged
# in at a discounted score so they can be re-ranked into the result.
#
# Mirrors blob's semantics: 1-hop only, a small per-source neighbour cap
# (blob uses 5), and linked docs that are already in the candidate set
# are not re-scored down (highest score wins on collision).
COACT_LINK_BOOST = 0.5        # linked-doc score = boost × source-doc score
COACT_MAX_LINKS_PER_DOC = 5   # 1-hop fan-out cap per candidate (blob: [:5])


# ── Intra-shard doc-type ranking boost (#121) ────────────────────────
#
# Sharded retrieval ranks each shard's candidates with that shard's own
# corpus-local statistics. High-level summary docs (README.md,
# CLAUDE.md, INDEX.md) state answers in conceptual terms; within a
# shard they are routinely out-ranked by more-specific files that
# mention the query terms more densely. The IDF correction (above)
# fixes cross-shard *scale* mismatch but not this *intra-shard rank*
# gap — so a README that holds the answer can sit at intra-shard rank
# ~7 and never clear the cross-shard merge truncation to top-K.
#
# ``DOC_TYPE_BOOST`` is a small multiplicative bump applied to the
# IDF-corrected score of candidates whose source path basename matches
# one of ``DOC_TYPE_BOOST_BASENAMES``. It is deliberately small: it
# only re-orders candidates that are already near-tied. A specific
# implementation file that genuinely out-scores a README by a wide
# margin keeps its lead — a 15% bump cannot overtake a 2× score gap —
# so the boost cannot regress queries whose gold IS a deep file (the
# explicit risk called out in #121's approach (a)).
#
# Applied ONLY on the genuine cross-shard merge path (≥2 shards),
# mirroring the IDF correction's gate. The single-shard fast path stays
# byte-identical to a bare ``Genome.query_docs`` call, and blob mode
# never constructs a ShardRouter at all — so blob behavior is unchanged
# by construction.
DOC_TYPE_BOOST = 1.15
DOC_TYPE_BOOST_BASENAMES = frozenset({
    "readme.md",
    "claude.md",
    "index.md",
})

# Valid modes for the #264 doc-type boost knob. See _apply_doc_type_boost.
DOC_TYPE_BOOST_MODES = ("additive", "rank", "off")

# #264 "rank" mode: the doc-type lift becomes an extra rank-domain tier fed
# into the cross-shard Fuser (rather than a magnitude multiply on the
# IDF-corrected score). weight == the shard tiers' unit weight so an eligible
# summary doc contributes exactly one rank hit at its corrected-rank — enough
# to reorder genuine rank near-ties (the RRF regime #121 was meant to help),
# never enough to leapfrog a doc that already dominates the per-shard ranks.
DOC_TYPE_RANK_TIER_WEIGHT = 1.0


def _doc_type_boost_for(source_id: Optional[str]) -> float:
    """Return the doc-type score multiplier for a candidate's source path.

    A path whose basename (case-insensitively) is one of
    ``DOC_TYPE_BOOST_BASENAMES`` gets ``DOC_TYPE_BOOST``; everything
    else gets ``1.0`` (identity — no change). Handles both ``/`` and
    ``\\`` separators so Windows-ingested paths match too. A missing
    or empty ``source_id`` gets the identity multiplier.

    Used by :meth:`ShardRouter.query_genes` on the cross-shard merge
    path only.
    """
    if not source_id:
        return 1.0
    # Basename only — split on both separators so a path ingested on
    # Windows (back-slashes) is treated the same as a POSIX path.
    basename = source_id.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if basename in DOC_TYPE_BOOST_BASENAMES:
        return DOC_TYPE_BOOST
    return 1.0


def _compute_shard_idf_correction(
    query_terms: List[str],
    shard_n: Dict[str, int],
    shard_dfs: Dict[str, Dict[str, int]],
) -> Dict[str, float]:
    """Compute a per-shard score-correction multiplier for IDF mismatch.

    For each query term ``t``::

        local_idf(t, shard)  = log((N_shard - df_shard(t) + 0.5) /
                                   (df_shard(t) + 0.5) + 1.0)
        global_idf(t)        = log((Σ N_shard - Σ df_shard(t) + 0.5) /
                                   (Σ df_shard(t) + 0.5) + 1.0)

    The per-shard multiplier is the global-IDF-weighted mean of
    ``global_idf(t) / max(local_idf(t), IDF_EPS)``, clipped to
    ``[IDF_CLIP_LO, IDF_CLIP_HI]``. A shard where query terms are
    over-represented locally (small local IDF → BM25 score artificially
    compressed) gets ``m_shard > 1`` and its candidates are amplified
    in the cross-shard ranking. A shard where terms are rarer locally
    (large local IDF → BM25 score artificially inflated) gets
    ``m_shard < 1`` and its candidates are deflated.

    Used by ``ShardRouter.query_genes`` to renormalize each shard's
    ``last_query_scores`` before the cross-shard merge.

    Args:
        query_terms: list of query terms (after dedup, before per-shard
            synonym expansion — we use the unexpanded set so multipliers
            are consistent across shards).
        shard_n: ``{shard_name: doc_count}``.
        shard_dfs: ``{shard_name: {term: document_frequency_in_shard}}``.

    Returns:
        ``{shard_name: m_shard}``. Shards absent from ``shard_n`` get
        no entry. A shard whose every query term has df=0 (or whose
        terms have no global signal) gets ``m_shard = 1.0`` — falls
        back to identity transform.
    """
    if not query_terms or not shard_n:
        return {sn: 1.0 for sn in shard_n}

    # Aggregate global N and global df per term across all shards.
    total_n = sum(shard_n.values())
    global_df: Dict[str, int] = {t: 0 for t in query_terms}
    for shard_name, dfs in shard_dfs.items():
        for t, df in dfs.items():
            if t in global_df:
                global_df[t] += int(df)

    if total_n <= 0:
        return {sn: 1.0 for sn in shard_n}

    # Compute global IDF per term using BM25's standard "+0.5" smoothing.
    # A term with df=0 globally has no signal across the corpus — give
    # it the maximum smoothed IDF (treat it as a hapax) so it doesn't
    # crash the weighting; but in practice df=0 means no shard returned
    # candidates on it, so it never dominates the average.
    global_idf: Dict[str, float] = {}
    for t in query_terms:
        df_g = global_df[t]
        # Smoothed BM25 IDF: log((N - df + 0.5) / (df + 0.5) + 1)
        global_idf[t] = math.log((total_n - df_g + 0.5) / (df_g + 0.5) + 1.0)

    # Per-shard multiplier: weighted mean of global_idf / local_idf,
    # weighted by global_idf so the term with strongest cross-corpus
    # discrimination dominates. Clipped to a bounded range.
    multipliers: Dict[str, float] = {}
    for shard_name, n_shard in shard_n.items():
        dfs = shard_dfs.get(shard_name, {})
        # Only consider terms that actually fire in this shard.
        # A term with df=0 in this shard contributed nothing to BM25
        # scores from this shard, so it shouldn't drive the correction.
        weighted_sum = 0.0
        weight_total = 0.0
        for t in query_terms:
            df = int(dfs.get(t, 0))
            if df <= 0:
                continue
            # BM25-style smoothed local IDF
            local_idf = math.log(
                (n_shard - df + 0.5) / (df + 0.5) + 1.0
            )
            local_idf_safe = max(local_idf, IDF_EPS)
            g_idf = global_idf.get(t, 0.0)
            # Skip terms with no global discrimination signal.
            if g_idf <= 0.0:
                continue
            ratio = g_idf / local_idf_safe
            # Weight rare-global-term ratios more heavily — these
            # are the terms BM25 considers most discriminative.
            weighted_sum += g_idf * ratio
            weight_total += g_idf

        if weight_total <= 0.0:
            # No participating terms; identity transform.
            multipliers[shard_name] = 1.0
            continue

        m = weighted_sum / weight_total
        # Clip extreme values. Without clipping, a single very-common
        # local term (l_idf near zero) can produce m_shard >> 100×,
        # which would let the unrelated co-shard docs steamroll the
        # merge. The clip is a stability knob; tune in cymatix.toml if
        # later bench data wants different bounds.
        multipliers[shard_name] = max(IDF_CLIP_LO, min(IDF_CLIP_HI, m))

    return multipliers


def _global_idf_enabled() -> bool:
    """True iff CYMATIX_SHARD_GLOBAL_IDF is set to a truthy value.

    The per-doc global-IDF lexical splice (#182) this flag turned on was
    removed in #593 PR F: it only ran when the per-shard stores scored
    additively, and additive fusion is gone. The flag is now a no-op that
    warns once (:func:`_warn_global_idf_removed`).
    """
    v = os.environ.get("CYMATIX_SHARD_GLOBAL_IDF")
    if v is None:
        return False
    return v.strip().lower() in ("1", "true", "yes", "on")


_GLOBAL_IDF_WARNED = False


def _warn_global_idf_removed() -> None:
    """Log once that CYMATIX_SHARD_GLOBAL_IDF no longer does anything."""
    global _GLOBAL_IDF_WARNED
    if _GLOBAL_IDF_WARNED:
        return
    _GLOBAL_IDF_WARNED = True
    log.warning(
        "CYMATIX_SHARD_GLOBAL_IDF is set but the global-IDF lexical splice "
        "was removed in #593 (it needed additive per-shard scoring); the "
        "scalar m_shard IDF correction runs. The last tree with the splice "
        "is tag tombstone/encoders-v0.13.1."
    )


# ── Per-shard fetch-depth scaling (#222) ─────────────────────────────
#
# The router fetches ``max_genes * multiplier`` candidates from each shard
# BEFORE the cross-shard merge. The flat legacy ``2×`` is provably too
# shallow whenever post-fetch rescaling (``m_shard`` ∈ [0.5, 3.0], doc-type
# boost, global-IDF splice) can promote a doc past shallower entries from
# other shards: promotion happens AFTER the per-shard cut, so a mid-shard
# gold never reaches the merge. Two config knobs (config.retrieval, threaded
# through the router — see ShardRouter.__init__):
#
#   shard_fetch_multiplier        (float, default 2.0)  — flat oversample.
#   shard_fetch_scale_with_shards (bool,  default off)  — when on, amplify
#       the multiplier by sqrt(n_shards) so a many-shard corpus oversamples
#       each shard MORE deeply (a mid-shard gold in a populous shard must
#       clear a deeper per-shard cut to reach the merge), capped so the
#       per-shard query cost stays bounded on high-shard-count corpora.
#
# The scaled path is clamped to SHARD_FETCH_SCALE_CAP × max_genes. sqrt(n)
# growth is gentle, but a 100-shard corpus would still request
# 2·sqrt(100)=20× without a ceiling; 10× keeps per-shard query cost bounded
# while still giving deep-enough oversampling for the merge. The GLOBAL
# OUTPUT cut stays 2×max_genes regardless (query_genes ``limit``) — only the
# per-shard FETCH grows.
SHARD_FETCH_SCALE_CAP = 10   # × max_genes ceiling for the scaled fetch path

# Env overrides (dark-shipped in #235, still honored, env > toml > default):
#   CYMATIX_SHARD_FETCH_FACTOR   (int) overrides shard_fetch_multiplier.
#   CYMATIX_SHARD_COACT_RESERVE  (int) overrides coact_reserved_slots.


def _env_int(name: str) -> Optional[int]:
    """Parse an int env var. Returns None when unset/empty/unparseable.

    Shared by the legacy env-knob helpers and the router's env-over-config
    resolution so the ``CYMATIX_SHARD_*`` var names are parsed one way only.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _shard_fetch_factor() -> int:
    """Legacy per-shard fetch-depth factor (issue #222). Default 2 = legacy.

    Reads ``CYMATIX_SHARD_FETCH_FACTOR`` only; retained for the standalone
    dark-ship contract (env override, clamped to ≥1, unparseable keeps the
    legacy 2). The router now resolves the effective multiplier from
    config with this env as an override — see
    :meth:`ShardRouter._resolved_fetch_multiplier`.
    """
    v = _env_int("CYMATIX_SHARD_FETCH_FACTOR")
    return max(1, v) if v is not None else 2


def _coact_reserve_slots() -> int:
    """Legacy reserved-slot count for co-activation docs (issue #223).

    Reads ``CYMATIX_SHARD_COACT_RESERVE`` only. Default 0 = legacy (no
    reservation: linked docs enter the final sort at the link discount and
    are truncated like any other candidate — exactly how graph-surfaced
    golds get displaced). Retained for the standalone dark-ship contract;
    the router resolves the effective value from config with this env as an
    override — see :meth:`ShardRouter._resolved_coact_reserve`.
    """
    v = _env_int("CYMATIX_SHARD_COACT_RESERVE")
    return max(0, v) if v is not None else 0


def compute_per_shard_fetch(
    max_genes: int,
    multiplier: float,
    scale_with_shards: bool,
    n_shards: int,
    cap_mult: int = SHARD_FETCH_SCALE_CAP,
) -> int:
    """Per-shard fetch depth before the cross-shard merge (issue #222).

    Legacy defaults (``multiplier=2.0``, ``scale_with_shards=False``) return
    ``2 * max_genes`` — byte-identical to the pre-knob flat cut.

    When ``scale_with_shards`` is on and more than one shard is routed, the
    multiplier is amplified by ``sqrt(n_shards)`` and the result is clamped
    to ``cap_mult * max_genes`` (see SHARD_FETCH_SCALE_CAP). The floor keeps
    the fetch at ≥ ``max_genes`` even for sub-1.0 multipliers, so a shard is
    never asked for fewer candidates than the caller's own cut.

    Raises ``ValueError`` on a negative ``multiplier`` (nonsensical).
    """
    if multiplier < 0:
        raise ValueError(f"shard_fetch_multiplier must be >= 0, got {multiplier}")
    mg = max(1, int(max_genes))
    eff = float(multiplier)
    if scale_with_shards and int(n_shards) > 1:
        eff *= math.sqrt(float(n_shards))
        depth = int(round(mg * eff))
        # Ceiling only on the scaled path — an explicit flat multiplier is
        # the operator's own bounded choice and is honored as given.
        depth = min(depth, int(cap_mult) * mg)
    else:
        depth = int(round(mg * eff))
    return max(mg, depth)


def _validate_shard_knobs(
    multiplier: float,
    reserved_slots: int,
    link_boost: float,
) -> None:
    """Guard the #222/#223 router knobs at construction (negative = raise).

    A negative fetch multiplier, reserved-slot count, or link discount has
    no meaning; raise ``ValueError`` rather than silently clamp so a
    fat-fingered ``cymatix.toml`` fails loud when the router is built.
    """
    if multiplier < 0:
        raise ValueError(
            f"shard_fetch_multiplier must be >= 0, got {multiplier}"
        )
    if reserved_slots < 0:
        raise ValueError(
            f"coact_reserved_slots must be >= 0, got {reserved_slots}"
        )
    if link_boost < 0:
        raise ValueError(
            f"coact_link_boost must be >= 0, got {link_boost}"
        )


def _apply_coact_reserve(
    union_ids: List[str],
    promoted: set,
    corrected: Dict[str, float],
    rrf_all: Dict[str, float],
    limit: int,
    reserve: int,
) -> List[str]:
    """Reserve up to ``reserve`` of the top-``limit`` slots for promoted docs.

    Pure function (issue #223). Given the already-sorted ``union_ids``:
    if fewer than ``reserve`` promoted docs survive the ``[:limit]`` cut,
    the weakest NON-promoted entries in the cut are swapped for the best
    promoted docs below it, then the cut is re-sorted by the same
    (corrected desc, rrf desc, gid asc) key so ordering semantics are
    unchanged. ``reserve=0`` returns the plain truncation (legacy,
    byte-identical). Never grows the result past ``limit`` and never
    drops a promoted doc that already made the cut.
    """
    cut = list(union_ids[:limit])
    if reserve <= 0 or not promoted:
        return cut
    in_cut = sum(1 for g in cut if g in promoted)
    missing = reserve - in_cut
    if missing <= 0:
        return cut
    overflow = [g for g in union_ids[limit:] if g in promoted][:missing]
    if not overflow:
        return cut
    if _score_debug_enabled():
        # #223 receipt validity check: this is the ONLY place a reserved
        # slot actually changes the result (reserve > 0, a promoted doc
        # survived the cross-shard co-activation pull but was sitting
        # beyond the plain [:limit] cut, and got swapped in here). Gated
        # behind the existing CYMATIX_SHARD_SCORE_DEBUG introspection flag
        # (issue #181) rather than a new one.
        log.info(
            "coact_reserve FIRED: reserve=%d in_cut=%d/%d promoting %d doc(s) "
            "from beyond limit=%d: %s",
            reserve, in_cut, len(promoted), len(overflow), limit, overflow,
        )
    # Drop the weakest non-promoted tail entries to make room.
    drop_budget = len(overflow)
    keep: List[str] = []
    for g in reversed(cut):
        if drop_budget > 0 and g not in promoted:
            drop_budget -= 1
            continue
        keep.append(g)
    keep.reverse()
    out = keep + overflow
    out.sort(
        key=lambda gid: (
            -corrected.get(gid, 0.0),
            -rrf_all.get(gid, 0.0),
            gid,
        ),
    )
    return out


def _score_debug_enabled() -> bool:
    """True iff CYMATIX_SHARD_SCORE_DEBUG is set to a truthy value.

    Truthy (case-insensitive): '1', 'true', 'yes', 'on'. Anything else
    (including unset) is False. Gates the score-path instrumentation in
    :meth:`ShardRouter.query_genes` (#181) so the hot path is untouched
    when off.
    """
    v = os.environ.get("CYMATIX_SHARD_SCORE_DEBUG")
    if v is None:
        return False
    return v.strip().lower() in ("1", "true", "yes", "on")


class ShardRouter:
    """Routes queries across category shard .db files.

    Owns:
        - main.db connection (fingerprint_index + shards + identity)
        - lazy dict of KnowledgeStore instances keyed by shard_name

    Exposes a subset of KnowledgeStore's API (query_genes for now; ingest
    lands in Task 6).
    """

    last_query_scores = LastQueryValue()
    last_tier_contributions = LastQueryValue()

    def __init__(self, main_path: str, **genome_kwargs):
        """Open main.db. Shard KnowledgeStores open lazily on first access.

        genome_kwargs are forwarded to each KnowledgeStore on lazy-open — keep
        them identical to what CymatixContextManager passes when
        constructing a solo KnowledgeStore, so sharded + non-sharded return
        identical tiers.
        """
        self.main_path = main_path

        # Sharded fetch-depth (#222) + co-activation budget (#223) knobs.
        # Threaded from config.retrieval via the fanned genome_kwargs (mirrors
        # semantic_broaden_routing below, and fusion_mode's threading). These
        # are ROUTER-only — a solo Genome accepts them (so the fan-out doesn't
        # raise) but ignores them. Defaults reproduce the dark-shipped env-knob
        # behaviour byte-for-byte: 2.0× flat fetch, no shard-count scaling,
        # zero reserved co-activation slots, 0.5 link discount. The env vars
        # CYMATIX_SHARD_FETCH_FACTOR / CYMATIX_SHARD_COACT_RESERVE still override
        # these at query time (env > toml > default), resolved per-call.
        # Resolved + validated FIRST, before any resource (the main.db
        # connection) is acquired, so a fat-fingered cymatix.toml fails loud
        # without leaking an open SQLite handle.
        self._shard_fetch_multiplier: float = float(
            genome_kwargs.get("shard_fetch_multiplier", 2.0)
        )
        self._shard_fetch_scale_with_shards: bool = bool(
            genome_kwargs.get("shard_fetch_scale_with_shards", False)
        )
        self._coact_reserved_slots: int = int(
            genome_kwargs.get("coact_reserved_slots", 0)
        )
        self._coact_link_boost: float = float(
            genome_kwargs.get("coact_link_boost", COACT_LINK_BOOST)
        )
        _validate_shard_knobs(
            self._shard_fetch_multiplier,
            self._coact_reserved_slots,
            self._coact_link_boost,
        )

        # #264 doc-type boost mode (default-inert "additive"). Validated here
        # so a direct ShardRouter(..., doc_type_boost_mode=...) fails fast the
        # same way a typo in cymatix.toml does (RetrievalConfig.__post_init__).
        self._doc_type_boost_mode: str = str(
            genome_kwargs.get("doc_type_boost_mode", "additive")
        )
        if self._doc_type_boost_mode not in DOC_TYPE_BOOST_MODES:
            raise ValueError(
                "doc_type_boost_mode must be one of "
                f"{DOC_TYPE_BOOST_MODES}, got {self._doc_type_boost_mode!r}"
            )

        self.main_conn = open_main_db(main_path)
        self._genome_kwargs = genome_kwargs
        self._shards: Dict[str, Genome] = {}

        # RAM-aware SQLite budget (PRD 2026-05-30: dynamic-ram-scaling),
        # resolved ONCE from the registered shard count and threaded into each
        # lazily-opened shard. Snapshotting here (before shards open) keeps the
        # per-shard mmap/cache figure deterministic across the fan-out.
        try:
            _n = self.main_conn.execute(
                "SELECT COUNT(*) FROM shards WHERE health = 'ok'"
            ).fetchone()[0]
        except Exception:
            _n = 1
        self._mem_plan = sqlite_memory_budget(max(1, int(_n or 1)))
        ensure_for_shards(max(1, int(_n or 1)))

        # Retrieval introspection — mirrors KnowledgeStore's interface so
        # callers can use either interchangeably.
        self.last_query_scores: Dict[str, float] = {}
        self.last_tier_contributions: Dict[str, Dict[str, float]] = {}
        # Cross-shard score-path introspection (issue #181 -- gold score
        # depression). Populated ONLY when CYMATIX_SHARD_SCORE_DEBUG is
        # truthy; stays {} otherwise so the hot path has zero overhead
        # and behaviour is byte-identical. See query_genes.
        #   last_score_breakdown: gene_id -> {shard, raw, m_shard,
        #       doc_type_boost, corrected, rrf} for EVERY merged
        #       candidate (not just the returned top-`limit`).
        #   last_shard_multipliers: shard_name -> m_shard.
        self.last_score_breakdown: Dict[str, dict] = {}
        self.last_shard_multipliers: Dict[str, float] = {}
        # Guards last_query_scores / last_tier_contributions writes from
        # racing concurrent /context calls. KnowledgeStore has the same
        # lock on the same attributes (see knowledge_store.py:479) — the
        # router needs to match that contract so the adapter snapshot in
        # ShardedGenomeAdapter.query_docs sees a consistent pair.
        self._last_query_scores_lock = threading.Lock()
        # Guards the self._shards cache dict against a race when concurrent
        # fan-out workers first-open distinct shards simultaneously (each
        # mutates the dict). Held only around the cache check + Genome
        # construction, never around the heavy query_docs call.
        self._shards_lock = threading.Lock()
        # Long-lived fan-out threads (see _map_shards).
        self._lanes: List[ThreadPoolExecutor] = []
        self._lanes_lock = threading.Lock()
        self._shard_ordinal: Dict[str, int] = {}
        self._closed = False

    # ── Knob resolution (env > toml > default) ──────────────────────

    def _resolved_fetch_multiplier(self) -> float:
        """Effective per-shard fetch multiplier (issue #222).

        ``CYMATIX_SHARD_FETCH_FACTOR`` (int, dark-ship override) wins when set
        and parseable; otherwise the config-threaded
        ``shard_fetch_multiplier`` (default 2.0). Clamped to ≥1 on the env
        path to preserve the legacy env contract.
        """
        v = _env_int("CYMATIX_SHARD_FETCH_FACTOR")
        if v is not None:
            return float(max(1, v))
        return float(self._shard_fetch_multiplier)

    def _resolved_coact_reserve(self) -> int:
        """Effective reserved co-activation slot count (issue #223).

        ``CYMATIX_SHARD_COACT_RESERVE`` (int, dark-ship override) wins when set
        and parseable; otherwise the config-threaded ``coact_reserved_slots``
        (default 0). Clamped to ≥0.
        """
        v = _env_int("CYMATIX_SHARD_COACT_RESERVE")
        if v is not None:
            return max(0, v)
        return max(0, int(self._coact_reserved_slots))

    # ── Shard lifecycle ─────────────────────────────────────────────

    def _open_shard(self, shard_name: str) -> Genome:
        """Lazy-open a KnowledgeStore against the shard .db. Cached.

        Thread-safe: the cache check + insert is serialized so concurrent
        fan-out workers can't double-open or corrupt ``self._shards``. The
        lock does NOT cover query execution, so heavy per-shard work still
        runs fully concurrently across distinct shards.
        """
        with self._shards_lock:
            if shard_name not in self._shards:
                row = self.main_conn.execute(
                    "SELECT path FROM shards WHERE shard_name = ? AND health = 'ok'",
                    (shard_name,),
                ).fetchone()
                if row is None:
                    raise ValueError(f"shard not registered: {shard_name}")
                path = row["path"]
                log.info("opening shard %s at %s", shard_name, path)
                _kwargs = dict(self._genome_kwargs)
                _kwargs.setdefault("mem_plan", self._mem_plan)
                self._shards[shard_name] = Genome(path, **_kwargs)
            return self._shards[shard_name]

    def known_shards(self, category: Optional[str] = None) -> List[str]:
        """Shard names registered in main.db, optionally filtered."""
        return [r["shard_name"] for r in list_shards(self.main_conn, category)]

    # ── Routing ─────────────────────────────────────────────────────

    def route(
        self,
        domains: List[str],
        entities: List[str],
        query_type: Optional[str] = None,
    ) -> List[str]:
        """Shards that hold at least one query term, most matches first.

        Each shard is asked through its own indexes: document text (FTS5),
        then tags (exact or prefix) when no text matches. Terms go through the
        shard's synonym map first, as its own query does. Routing on the
        fingerprint tags in main.db missed every shard whose text, but not
        tags, held a term, and scanned that table on each query.

        Ties are in shard_name order. An empty query returns every healthy
        shard. ``query_type`` is accepted and ignored (#593).
        """
        return [name for name, _dfs in self._route_probe(domains, entities)]

    def _route_probe(
        self, domains: List[str], entities: List[str],
    ) -> List[Tuple[str, Dict[str, int]]]:
        """``route`` plus each shard's per-term document frequencies."""
        names = self.known_shards()
        terms = list(dict.fromkeys(t.lower() for t in (domains or []) + (entities or []) if t))
        if not terms:
            return [(name, {}) for name in names]

        def _probe(name: str) -> Optional[Tuple[int, Dict[str, int]]]:
            try:
                shard = self._open_shard(name)
            except Exception:
                log.warning("shard %s failed to open; skipping", name, exc_info=True)
                return None
            expanded = shard._expand_terms(terms)
            dfs = shard.term_doc_frequencies(sorted(set(terms) | set(expanded)))
            hits = sum(dfs.values())
            if not hits and _shard_has_tag(shard, expanded):
                hits = 1
            return hits, dfs

        probed = self._map_shards(_probe, names, shard_fanout_workers(len(names)))
        matched = [(name, p[0], p[1]) for name, p in zip(names, probed) if p and p[0]]
        matched.sort(key=lambda m: (-m[1], m[0]))
        return [(name, dfs) for name, _hits, dfs in matched]

    def _map_shards(self, fn, names: List[str], workers: int) -> List[Any]:
        """``[fn(name) for name in names]``, on up to ``workers`` threads.

        The threads live as long as the router and each shard always runs on
        the same one, so a shard needs one reader connection however many
        queries run. Results are in ``names`` order.
        """
        if workers <= 1 or len(names) <= 1:
            return [fn(name) for name in names]
        with self._lanes_lock:
            if self._closed:
                raise RuntimeError("shard router is closed")
            while len(self._lanes) < workers:
                self._lanes.append(ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix=f"cymatix-shard-{len(self._lanes)}"))
            for name in sorted(names):
                self._shard_ordinal.setdefault(name, len(self._shard_ordinal))
            groups: Dict[int, List[str]] = {}
            for name in names:
                groups.setdefault(self._shard_ordinal[name] % workers, []).append(name)
            lanes = {i: self._lanes[i] for i in groups}
        # Carry a per-request retrieval profile into the workers (identity
        # when none is active), in a fresh context as a new thread would have.
        bound = bind_active_profile(fn)

        def _run(group: List[str]) -> Dict[str, Any]:
            return {name: contextvars.Context().run(bound, name) for name in group}

        futures = [lanes[i].submit(_run, group) for i, group in groups.items()]
        out: Dict[str, Any] = {}
        for f in futures:
            out.update(f.result())
        return [out[name] for name in names]

    # ── Query fan-out ───────────────────────────────────────────────

    def query_genes(
        self,
        domains: List[str],
        entities: List[str],
        max_genes: int = 8,
        party_id: Optional[str] = None,
        read_only: bool = False,
        **kwargs,
    ) -> List[Gene]:
        """Fan query across routed shards and merge with cross-shard IDF correction.

        Mirrors Genome.query_genes signature so callers can swap
        without branching. Extra kwargs (``use_harmonic``, ``cwola_weight``,
        etc.) forward verbatim to each shard's ``Genome.query_genes``; any
        kwarg a given shard rejects is silently dropped for that shard.

        Merge strategy (#118 fix):
            1. Fan candidates out via each shard's ``query_docs``.
            2. Probe each shard's FTS5 index for ``N_shard`` and per-term
               ``df_shard(t)`` over the query terms.
            3. Compute a per-shard correction multiplier
               (see :func:`_compute_shard_idf_correction`) that rescales
               each shard's scores by the global-vs-local IDF mismatch.
            4. Sort candidates by IDF-corrected score, breaking ties
               with RRF (rank-fused) so single-shard rank-1 tie chains
               still get a deterministic ordering.

        For a single-shard query (the only-shard fallback path), the
        correction multiplier collapses to identity and the routing
        behaves as if scores came directly from that shard.
        """
        # First, so a query that leaves early never reports the previous
        # query's values.
        with self._last_query_scores_lock:
            self.last_query_scores = {}
            self.last_tier_contributions = {}
            self.last_score_breakdown = {}
            self.last_shard_multipliers = {}

        from .retrieval.measurement import current_capture
        _measurement = current_capture()
        if _measurement is not None:
            _measurement.unsupported.append("shard_router: fanout and merge are not captured")

        # Pop query_type OUT of the generic kwargs BEFORE fan-out and pass it
        # explicitly (it is inert since #593; kept so the call shape is
        # unchanged). Riding in **kwargs would risk the except-fallback below
        # dropping ALL kwargs (use_harmonic, etc.).
        query_type = kwargs.pop("query_type", None)
        query_scope = kwargs.pop("query_scope", None)
        if query_scope is not None and getattr(query_scope, "deny_all", False):
            return []
        routed = self._route_probe(domains, entities)
        shard_names = [name for name, _dfs in routed]
        routed_dfs = dict(routed)
        # #209 phase 1: shard-router fan-out + discrimination telemetry.
        # fanout = shards consulted for this query; discrimination =
        # routed / known healthy shards in [0, 1] (1.0 = router consulted
        # every shard — the #165 degeneracy case, zero discrimination).
        # Soft-fails; instruments are no-ops when OTel is off.
        try:
            from .telemetry import (
                shard_discrimination_histogram,
                shard_fanout_histogram,
            )
            shard_fanout_histogram().record(len(shard_names))
            _known = len(self.known_shards())
            if _known > 0:
                shard_discrimination_histogram().record(
                    len(shard_names) / _known
                )
        except Exception:
            pass
        if not shard_names:
            return []

        from .retrieval.fusion import Fuser, DEFAULT_RRF_K

        # Materialised candidates by gene_id (last writer wins on
        # content-hash collisions across shards — same content, same id).
        merged: Dict[str, Gene] = {}
        # Carry per-tier contributions through the merge so downstream
        # introspection (cwola log, activation profile in /context) still
        # sees them. Keep the contributions from whichever shard ranked
        # the doc best.
        merged_tier: Dict[str, Dict[str, float]] = {}
        merged_tier_source: Dict[str, int] = {}

        # Per-shard data we need for IDF normalization:
        #   - which gene_ids came from each shard, with raw scores
        #   - each shard's N (FTS doc count)
        #   - each shard's per-term df over the query terms
        # Collect these as we fan out, then compute the multiplier after.
        shard_ranked: Dict[str, List[Tuple[str, float]]] = {}
        shard_n: Dict[str, int] = {}
        shard_dfs: Dict[str, Dict[str, int]] = {}

        # Build the set of query terms used for IDF probing. Deduplicate
        # case-insensitively and drop very short terms (mirrors the
        # ``len(t) > 2`` filter used elsewhere for FTS5 queries).
        idf_terms: List[str] = []
        _idf_seen: set[str] = set()
        for t in (domains or []) + (entities or []):
            if not t:
                continue
            k = t.lower()
            if k in _idf_seen or len(k) <= 2:
                continue
            _idf_seen.add(k)
            idf_terms.append(k)

        fuser = Fuser(k=DEFAULT_RRF_K)

        # Per-shard fetch depth: request 2x more from each shard than the
        # caller's ``max_genes``. Genome.query_docs already returns
        # ``max_genes * 2`` candidates internally; doubling the routed
        # value here gives each shard 4x candidate depth (=4× max_genes
        # candidates), so a doc at intra-shard rank ~30 reaches the
        # cross-shard merge after IDF correction. Without this lift,
        # cross-shard re-ranking sees only each shard's top ~24 — and a
        # gold doc that's intra-shard rank 25+ never enters the merge.
        # The price is per-shard query cost; in benchmarks the medium
        # fixture's 6 shards stay well under 1s with this fan-out.
        #
        # Issue #222: the depth is config-tunable (shard_fetch_multiplier /
        # shard_fetch_scale_with_shards, threaded through the router;
        # CYMATIX_SHARD_FETCH_FACTOR still overrides). Defaults (2.0×, scale
        # off) are byte-identical to the legacy flat 2×max_genes cut. The
        # flat 2× is too shallow whenever post-fetch rescaling (m_shard,
        # doc-type boost, global-IDF splice) would promote a mid-shard doc
        # past other shards' entries — the promotion happens AFTER this cut,
        # so the doc never reaches the merge. Scaling by sqrt(n_shards)
        # oversamples populous many-shard corpora more deeply; the global
        # OUTPUT cut below stays 2×max_genes regardless.
        per_shard_fetch = compute_per_shard_fetch(
            max_genes=int(max_genes),
            multiplier=self._resolved_fetch_multiplier(),
            scale_with_shards=self._shard_fetch_scale_with_shards,
            n_shards=len(shard_names),
        )

        def _fetch(shard_name: str):
            """Open + query one shard + probe IDF, snapshotting its per-query
            introspection. Returns a payload dict, or ``None`` to skip (open
            or query failure — same soft-fail contract as the serial loop).

            Safe to run concurrently across distinct shards: each shard is a
            separate ``Genome``/``KnowledgeStore`` with its own SQLite
            connection and per-instance dense-matrix cache. The only shared
            mutation — the ``self._shards`` cache — is lock-guarded inside
            ``_open_shard``. ``last_query_scores`` / ``last_tier_contributions``
            are instance state, so we snapshot them here before returning.
            """
            try:
                shard = self._open_shard(shard_name)
            except Exception:
                log.warning("shard %s failed to open; skipping", shard_name, exc_info=True)
                return None

            try:
                genes = shard.query_docs(
                    domains=domains,
                    entities=entities,
                    max_genes=per_shard_fetch,
                    party_id=party_id,
                    read_only=read_only,
                    query_type=query_type,
                    query_scope=query_scope,
                    **kwargs,
                )
            except TypeError:
                if query_scope is not None and not getattr(query_scope, "is_unrestricted", True):
                    raise
                # Kwarg mismatch with an older KnowledgeStore schema — fall back to
                # the minimal signature so a stale shard still contributes.
                log.warning(
                    "shard %s rejected kwargs %s; falling back to base signature",
                    shard_name, list(kwargs.keys()),
                )
                try:
                    genes = shard.query_docs(
                        domains=domains,
                        entities=entities,
                        max_genes=per_shard_fetch,
                        party_id=party_id,
                        read_only=read_only,
                    )
                except Exception:
                    log.warning("shard %s query failed; skipping", shard_name, exc_info=True)
                    return None
            except Exception:
                log.warning("shard %s query failed; skipping", shard_name, exc_info=True)
                return None

            # Soft-fails to empty dict — that shard then gets m_shard = 1.0 (identity) so its scores pass through
            # uncorrected.
            try:
                s_n = int(shard.fts_doc_count())
                # Counted while routing.
                s_dfs = {t: routed_dfs[shard_name].get(t, 0) for t in idf_terms}
            except Exception:
                log.warning(
                    "shard %s IDF probe failed; falling back to identity correction",
                    shard_name, exc_info=True,
                )
                s_n = 0
                s_dfs = {}

            # Snapshot per-query introspection NOW — it is instance state that
            # a later query on the same shard would overwrite.
            scores_snapshot = dict(own_last(shard, "last_query_scores") or {})
            tiers_src = own_last(shard, "last_tier_contributions") or {}
            tiers_snapshot = {
                doc.gene_id: dict(tiers_src.get(doc.gene_id, {})) for doc in genes
            }
            return {
                "shard_name": shard_name,
                "genes": genes,
                "scores": scores_snapshot,
                "tiers": tiers_snapshot,
                "shard_n": s_n,
                "shard_dfs": s_dfs,
            }

        # The serial path (workers <= 1) is the reference oracle; the parallel
        # path returns payloads in the same shard_names order, so only *when*
        # each fetch runs changes, not the merge.
        fetched = self._map_shards(
            _fetch, shard_names, shard_fanout_workers(len(shard_names)))

        # Accumulate in deterministic shard_names order (identical semantics
        # to the original serial loop body).
        for payload in fetched:
            if payload is None:
                continue
            shard_name = payload["shard_name"]
            shard_n[shard_name] = payload["shard_n"]
            shard_dfs[shard_name] = payload["shard_dfs"]
            shard_scores = payload["scores"]
            payload_tiers = payload["tiers"]
            ranked_for_shard: List[Tuple[str, float]] = []
            for doc in payload["genes"]:
                raw_score = float(shard_scores.get(doc.gene_id, 0.0))
                ranked_for_shard.append((doc.gene_id, raw_score))
                if doc.gene_id not in merged:
                    merged[doc.gene_id] = doc
                if (
                    doc.gene_id not in merged_tier_source
                    or raw_score > merged_tier_source[doc.gene_id]
                ):
                    merged_tier[doc.gene_id] = dict(payload_tiers.get(doc.gene_id, {}))
                    merged_tier_source[doc.gene_id] = raw_score

            shard_ranked[shard_name] = ranked_for_shard
            # Still feed the Fuser — RRF acts as the tiebreaker on the
            # corrected-score sort.
            fuser.add_tier(shard_name, ranked_for_shard, weight=1.0)

        # ── Cross-shard IDF correction ──────────────────────────────
        # Skip when only one shard participated — the corpus IS the
        # shard, so its local IDF is already global. This also keeps
        # the single-shard fallback path byte-identical to a bare
        # ``Genome.query_docs`` call composed under a router.
        if len(shard_ranked) <= 1 or not idf_terms:
            multipliers = {sn: 1.0 for sn in shard_ranked}
        else:
            multipliers = _compute_shard_idf_correction(
                idf_terms, shard_n, shard_dfs,
            )

        # The per-doc global-IDF lexical splice (#182) was removed in #593
        # PR F: it was only defined on additive per-shard scores. The flag
        # now only warns once.
        if _global_idf_enabled() and len(shard_ranked) > 1:
            _warn_global_idf_removed()

        # Apply correction. A doc that appears in multiple shards (rare —
        # would require content-hash collision across shards) keeps its
        # highest corrected score so cross-shard duplication can't penalize.
        corrected: Dict[str, float] = {}
        for shard_name, pairs in shard_ranked.items():
            m = float(multipliers.get(shard_name, 1.0))
            for gid, raw in pairs:
                adj = raw * m
                if gid not in corrected or adj > corrected[gid]:
                    corrected[gid] = adj

        # ── Intra-shard doc-type boost (#121, mode-gated #264) ──────
        # Lift README/CLAUDE/INDEX summary docs so a high-level doc that
        # holds the answer but lost the intra-shard keyword-density race
        # can still clear the merge truncation. Gated to the genuine
        # cross-shard merge (≥2 shards) so the single-shard fast path
        # stays byte-identical; see DOC_TYPE_BOOST commentary above.
        #
        # #264: HOW the lift is applied is now selectable via
        # ``doc_type_boost_mode`` (default-inert "additive"):
        #   "additive" — the shipped fixed ×DOC_TYPE_BOOST magnitude
        #       multiply on the IDF-corrected score. Calibrated on
        #       additive/BM25-scale margins where it only re-orders
        #       near-ties. Under per-shard RRF the margins compress to
        #       ~1.6% so the multiply becomes decisive on nearly every
        #       pair (the #264 defect) — but this is the byte-identical
        #       default, so nothing changes until an operator flips.
        #   "off" — no lift (the RRF-honest escape; the flip case
        #       resolves because the unboosted impl file already leads).
        #   "rank" — feed the eligible docs into the cross-shard Fuser
        #       as an extra rank-domain tier (below, before all_scores)
        #       instead of multiplying ``corrected``; the final sort then
        #       keys primarily on the rank-fused score. Scale-free: a
        #       summary doc can only reorder genuine RANK near-ties, never
        #       leapfrog a doc that dominates the per-shard ranks.
        rank_mode_active = (
            self._doc_type_boost_mode == "rank" and len(shard_ranked) > 1
        )
        if self._doc_type_boost_mode == "additive" and len(shard_ranked) > 1:
            for gid in corrected:
                doc = merged.get(gid)
                if doc is None:
                    continue
                boost = _doc_type_boost_for(getattr(doc, "source_id", None))
                if boost != 1.0:
                    corrected[gid] *= boost
        elif rank_mode_active:
            # Rank-domain lift: register a synthetic "doc_type" tier of the
            # boost-eligible candidates, ranked by their (unboosted) corrected
            # score, into the SAME Fuser that already carries every per-shard
            # tier. Its RRF mass (1/(k+rank)) is bounded by construction, so it
            # can promote a near-rank-tied summary doc but not overturn a
            # decisive per-shard-rank lead. ``corrected`` is left UNtouched so
            # the published additive-scale scores stay honest.
            eligible = [
                (gid, corrected[gid])
                for gid in corrected
                if _doc_type_boost_for(
                    getattr(merged.get(gid), "source_id", None)
                ) != 1.0
            ]
            if eligible:
                fuser.add_tier(
                    "doc_type", eligible, weight=DOC_TYPE_RANK_TIER_WEIGHT,
                )
        # "off" — no lift applied.

        rrf_all = fuser.all_scores()

        # -- Score-path introspection (issue #181) ------------------
        # Behaviour-preserving: ONLY runs when CYMATIX_SHARD_SCORE_DEBUG is
        # truthy. Populates last_score_breakdown for EVERY merged
        # candidate (including golds that fall below the `limit` cut, so
        # the diag harness can see the depression) plus
        # last_shard_multipliers. Reads only -- never touches `corrected`,
        # `ranked_ids`, or the return value.
        if _score_debug_enabled():
            # Re-derive the shard/raw/m that produced each gid's WINNING
            # adjusted (pre-boost) score -- mirrors the max-over-shards
            # rule in the corrected-building loop above so the attributed
            # (shard, raw, m_shard) matches the value that drove the sort.
            best_pre_boost: Dict[str, Tuple[str, float, float]] = {}
            for shard_name, pairs in shard_ranked.items():
                m = float(multipliers.get(shard_name, 1.0))
                for gid, raw in pairs:
                    adj = raw * m
                    prev = best_pre_boost.get(gid)
                    prev_adj = (prev[1] * prev[2]) if prev is not None else None
                    if prev_adj is None or adj > prev_adj:
                        best_pre_boost[gid] = (shard_name, float(raw), m)
            breakdown: Dict[str, dict] = {}
            for gid in corrected:
                shard_name, raw, m = best_pre_boost.get(gid, ("", 0.0, 1.0))
                doc = merged.get(gid)
                # #264: the reported multiplier is only folded into ``corrected``
                # under the default "additive" mode. In "rank" mode the lift is a
                # Fuser tier (reflected in ``rrf`` below, not ``corrected``); in
                # "off" mode there is no lift. Report 1.0 in those modes so the
                # ``corrected == raw * m_shard * doc_type_boost`` identity the
                # #181 diag harness asserts stays exact and honest.
                boost = (
                    _doc_type_boost_for(getattr(doc, "source_id", None))
                    if (
                        doc is not None
                        and len(shard_ranked) > 1
                        and self._doc_type_boost_mode == "additive"
                    )
                    else 1.0
                )
                row = {
                    "shard": shard_name,
                    "raw": raw,
                    "m_shard": m,
                    "doc_type_boost": boost,
                    "corrected": float(corrected.get(gid, 0.0)),
                    "rrf": rrf_all.get(gid),
                }
                breakdown[gid] = row
            self.last_score_breakdown = breakdown
            self.last_shard_multipliers = {
                sn: float(multipliers.get(sn, 1.0)) for sn in shard_ranked
            }

        # Primary sort key: corrected score desc.
        # Secondary tiebreaker: RRF score desc (stable for ties in
        # the corrected score, e.g., 6 shards' rank-1 hitting the cap).
        # Tertiary: gene_id asc (deterministic).
        #
        # #264 "rank" mode inverts the primary/secondary keys: the rank-fused
        # score (now carrying the doc_type tier mass) leads, with the
        # additive-scale ``corrected`` as the tiebreaker. This is the whole
        # point of rank mode — deciding the merge in rank space so the
        # doc-type lift acts on ranks, not compressed RRF magnitudes. The
        # default ("additive") and "off" modes keep the shipped corrected-led
        # ordering byte-for-byte.
        if rank_mode_active:
            ranked_ids_full = sorted(
                corrected,
                key=lambda gid: (
                    -rrf_all.get(gid, 0.0),
                    -corrected.get(gid, 0.0),
                    gid,
                ),
            )
        else:
            ranked_ids_full = sorted(
                corrected,
                key=lambda gid: (
                    -corrected.get(gid, 0.0),
                    -rrf_all.get(gid, 0.0),
                    gid,
                ),
            )
        # Match Genome.query_docs contract: return up to ``max_genes * 2``
        # candidates so the downstream assembler (splice + co-activation +
        # freshness gate) has the same depth to work with as a blob-mode
        # genome would. Without this, the router's max_genes cap deletes
        # the deeper candidates the assembler relies on for co-activated
        # pull-forward. Mirrors ``Genome.query_docs`` line ~2288 which
        # truncates to ``limit = max_genes * 2``.
        limit = max(1, int(max_genes) * 2)
        ranked_ids = ranked_ids_full[:limit]

        # Prefer one ranking over all candidates to the per-shard scores and
        # multipliers above, which only approximate it. Needs every healthy
        # shard's text index to be current.
        if len(shard_ranked) > 1 and self._doc_type_boost_mode != "rank":
            try:
                ranked = self._rank_as_one_store(
                    domains, entities, merged, merged_tier, limit, kwargs)
            except Exception:
                log.warning("store-wide ranking failed; using the per-shard merge", exc_info=True)
                ranked = None
            if ranked is not None:
                corrected, ranked_ids = ranked

        # ── Cross-shard co-activation expansion (#120) ──────────────
        # Pull docs reachable via 1-hop harmonic links from the top-K
        # candidates but living in a DIFFERENT shard. Mutates ``merged``
        # / ``merged_tier`` / ``corrected`` in place and returns a
        # re-sorted, re-truncated id list. Soft-fails to ``ranked_ids``
        # unchanged so a graph hiccup never perturbs the merge result.
        try:
            ranked_ids = self._expand_cross_shard_coactivation(
                ranked_ids=ranked_ids,
                shard_ranked=shard_ranked,
                corrected=corrected,
                rrf_all=rrf_all,
                merged=merged,
                merged_tier=merged_tier,
                limit=limit,
                query_scope=query_scope,
                party_id=party_id,
            )
        except Exception:
            log.warning(
                "cross-shard co-activation expansion failed; "
                "falling back to un-expanded merge",
                exc_info=True,
            )

        # Surface BOTH score families. last_query_scores becomes the
        # IDF-corrected score (which is what downstream tier_logic /
        # bench harness watch). last_tier_contributions is unchanged
        # from the source shard's per-tier breakdown.
        with self._last_query_scores_lock:
            self.last_query_scores = {gid: corrected[gid] for gid in ranked_ids}
            self.last_tier_contributions = {
                gid: merged_tier.get(gid, {}) for gid in ranked_ids
            }
        return [merged[gid] for gid in ranked_ids if gid in merged]

    def _rank_as_one_store(
        self,
        domains: List[str],
        entities: List[str],
        docs: Dict[str, Gene],
        tiers: Dict[str, Dict[str, float]],
        limit: int,
        query_kwargs: Dict[str, Any],
    ) -> Optional[Tuple[Dict[str, float], List[str]]]:
        """``(scores, ranked_ids)`` over all shards' candidates, or ``None``
        when a shard has no current text index (see ``retrieval/cross_shard.py``).

        Every healthy shard counts towards the word statistics, searched or not.
        """
        from .retrieval.cross_shard import rank_candidates, text_scores

        stores = [self._open_shard(name) for name in self.known_shards()]
        terms = stores[0]._expand_terms([t for t in (domains or []) + (entities or []) if t])
        text = text_scores(stores, terms, query_kwargs.get("query_text"))
        if text is None:
            return None
        return rank_candidates(
            stores[0], docs, tiers, text, limit,
            query_text=query_kwargs.get("query_text"),
            rerank_combinator=query_kwargs.get("rerank_combinator"),
            rerank_override=query_kwargs.get("rerank_override"),
        )

    # ── Cross-shard co-activation expansion (#120) ──────────────────

    def _expand_cross_shard_coactivation(
        self,
        *,
        ranked_ids: List[str],
        shard_ranked: Dict[str, List[Tuple[str, float]]],
        corrected: Dict[str, float],
        rrf_all: Dict[str, float],
        merged: Dict[str, Gene],
        merged_tier: Dict[str, Dict[str, float]],
        limit: int,
        query_scope: Any = None,
        party_id: Optional[str] = None,
    ) -> List[str]:
        """Pull 1-hop harmonic-link neighbours from across shards.

        Sharded equivalent of blob's ``_expand_coactivated``: a gold doc
        whose only path into the result is a harmonic link from a doc in
        a *different* shard never surfaces, because each shard's
        ``harmonic_links`` table is intra-shard only and the merge has no
        graph pass. This method closes that gap.

        For each candidate in ``ranked_ids`` (the post-merge top-K):

        1. Read its 1-hop ``harmonic_links`` neighbours from the DB of
           the shard that ranked it best (``fetch_forward_neighbors`` —
           ``gene_id_a = candidate``, mirroring blob's edge direction).
        2. Resolve each linked gene_id to its owning shard via
           ``fingerprint_index`` (lexicographically-min ``shard_name``
           wins on cross-shard content-hash duplicates — same tie-break
           contract as ``get_citation_rows``).
        3. Score the linked doc at ``COACT_LINK_BOOST × source-doc
           corrected score`` and merge it into ``corrected`` (highest
           score wins — a linked doc already in the candidate set is
           never re-scored *down*).
        4. Materialise newly-introduced docs into ``merged`` from their
           owning shard, re-sort the union by the same key
           ``query_genes`` uses, and truncate to ``limit``.

        ``merged`` / ``merged_tier`` / ``corrected`` are mutated in
        place. Returns the re-sorted, re-truncated id list. On any error
        the caller falls back to the un-expanded ``ranked_ids``.

        Blob-mode parity: this method is reached only from the sharded
        ``ShardRouter.query_genes`` path — blob's ``KnowledgeStore``
        retrieval never calls it, so blob behaviour is unchanged.
        """
        if not ranked_ids or not shard_ranked:
            return ranked_ids

        from .retrieval.expand import fetch_forward_neighbors

        # gene_id → owning shard. A doc can appear in several shards on a
        # content-hash collision; pick the lexicographically-min shard so
        # the resolution is deterministic (matches get_citation_rows).
        gid_to_shard: Dict[str, str] = {}
        for shard_name, pairs in shard_ranked.items():
            for gid, _score in pairs:
                cur = gid_to_shard.get(gid)
                if cur is None or shard_name < cur:
                    gid_to_shard[gid] = shard_name

        # Candidate set we expand from — the post-merge top-K only, so
        # the fan-out cost is bounded by ``limit`` 1-hop reads.
        existing: set[str] = set(ranked_ids)

        # linked gene_id → best discounted score proposed for it.
        linked_scores: Dict[str, float] = {}
        for src_gid in ranked_ids:
            src_shard = gid_to_shard.get(src_gid)
            if src_shard is None:
                continue
            try:
                shard = self._open_shard(src_shard)
            except Exception:
                log.debug(
                    "co-activation: shard %s failed to open for %s",
                    src_shard, src_gid, exc_info=True,
                )
                continue
            try:
                neighbors = fetch_forward_neighbors(
                    shard.conn, src_gid, k=COACT_MAX_LINKS_PER_DOC,
                )
            except Exception:
                log.debug(
                    "co-activation: harmonic_links read failed for %s",
                    src_gid, exc_info=True,
                )
                continue
            src_score = float(corrected.get(src_gid, 0.0))
            if src_score <= 0.0:
                continue
            boosted = src_score * self._coact_link_boost
            for linked_gid, _weight in neighbors:
                # Already a candidate — never re-score it down; the
                # existing (higher) merge score stands.
                if linked_gid in existing:
                    continue
                prev = linked_scores.get(linked_gid)
                if prev is None or boosted > prev:
                    linked_scores[linked_gid] = boosted

        if not linked_scores:
            return ranked_ids

        # Resolve linked gene_ids to their owning shards via main.db's
        # fingerprint_index. A linked doc with no fingerprint row (e.g.
        # an unsharded / dangling reference) is skipped.
        linked_ids = list(linked_scores.keys())
        id_ph = ",".join("?" * len(linked_ids))
        try:
            fp_rows = self.main_conn.execute(
                f"SELECT gene_id, shard_name FROM fingerprint_index "
                f"WHERE gene_id IN ({id_ph})",
                linked_ids,
            ).fetchall()
        except Exception:
            log.debug(
                "co-activation: fingerprint_index resolve failed",
                exc_info=True,
            )
            return ranked_ids

        linked_gid_to_shard: Dict[str, str] = {}
        for r in fp_rows:
            gid = r["gene_id"]
            sn = r["shard_name"]
            cur = linked_gid_to_shard.get(gid)
            if cur is None or sn < cur:
                linked_gid_to_shard[gid] = sn

        # Materialise the linked docs from their owning shards. Group by
        # shard so each shard DB is queried once.
        by_shard: Dict[str, List[str]] = {}
        for gid, sn in linked_gid_to_shard.items():
            by_shard.setdefault(sn, []).append(gid)

        promoted: set[str] = set()
        for shard_name, gids in by_shard.items():
            try:
                shard = self._open_shard(shard_name)
            except Exception:
                log.debug(
                    "co-activation: shard %s failed to open for fetch",
                    shard_name, exc_info=True,
                )
                continue
            # Docs in ``merged`` passed their shard's party filter; the rest
            # are read by id, so apply the same rule here. An error reaches
            # the caller, which keeps the un-expanded result.
            visible = (
                None if party_id is None
                else shard._party_visible_ids(shard.read_conn.cursor(), gids, party_id)
            )
            for gid in gids:
                if visible is not None and gid not in visible and gid not in merged:
                    continue
                if gid in merged:
                    # Already materialised by the main fan-out — still
                    # eligible to be re-ranked in via its linked score.
                    promoted.add(gid)
                    continue
                try:
                    doc = (
                        shard.get_doc(gid)
                        if query_scope is None
                        else shard.get_doc(gid, query_scope=query_scope)
                    )
                except Exception:
                    log.debug(
                        "co-activation: get_doc(%s) failed", gid,
                        exc_info=True,
                    )
                    doc = None
                if doc is None:
                    continue
                merged[gid] = doc
                merged_tier.setdefault(gid, {})["co_activation"] = (
                    linked_scores[gid]
                )
                promoted.add(gid)

        if not promoted:
            return ranked_ids

        # Fold the discounted scores into ``corrected`` (highest wins),
        # then re-sort the union with the SAME key query_genes uses and
        # re-truncate to ``limit``.
        for gid in promoted:
            adj = linked_scores.get(gid, 0.0)
            if gid not in corrected or adj > corrected[gid]:
                corrected[gid] = adj

        union_ids = list(dict.fromkeys(list(ranked_ids) + sorted(promoted)))
        union_ids.sort(
            key=lambda gid: (
                -corrected.get(gid, 0.0),
                -rrf_all.get(gid, 0.0),
                gid,
            ),
        )
        # Issue #223: optionally reserve slots for promoted linked docs so
        # the link-discounted graph-surfaced candidates aren't displaced by
        # the flat truncation. The reserve count is config-threaded
        # (coact_reserved_slots; CYMATIX_SHARD_COACT_RESERVE overrides).
        # Reserve=0 (default) is byte-identical to the legacy plain [:limit]
        # cut.
        return _apply_coact_reserve(
            union_ids, promoted, corrected, rrf_all,
            limit, self._resolved_coact_reserve(),
        )

    # ── Lifecycle ───────────────────────────────────────────────────

    def close(self) -> None:
        """Close all lazy-opened shard knowledge stores + main.db."""
        with self._lanes_lock:
            self._closed = True
            lanes, self._lanes = self._lanes, []
        for lane in lanes:
            lane.shutdown(wait=True, cancel_futures=True)
        for shard_name, genome in self._shards.items():
            # A5 (RAM): call genome.close() — it runs checkpoint(TRUNCATE) to
            # flush + truncate the WAL before closing both connections. The
            # old path closed conn/_reader directly, skipping the checkpoint,
            # leaving up to 64 MB of un-truncated WAL per shard on disk.
            try:
                genome.close()
            except Exception:
                log.warning("failed to close shard %s", shard_name, exc_info=True)
        self._shards.clear()
        try:
            self.main_conn.close()
        except Exception:
            pass


# ── Feature-flag helper ──────────────────────────────────────────────


def use_shards_enabled() -> bool:
    """Read CYMATIX_USE_SHARDS env flag. Default OFF until Task 8 cutover."""
    return os.environ.get("CYMATIX_USE_SHARDS", "").strip() in ("1", "true", "yes", "on")
