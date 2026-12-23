"""Rank candidates from several shards as one store ranks its own.

Each shard fuses *ranks*, so every shard has a rank-1 text match, even one
holding nothing relevant, and shard scores do not compare. The text tier
carries most of the fused weight (``fts5_weight``), so it is scored again here
with word statistics summed over the shards (``native.bm25_search_shards``);
tag tiers already score on one scale. The store's own fusion, combinator and
rerank then run once over all candidates.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import native
from ..schemas import Gene
from .fusion import Fuser
from .query_title import TITLE_FETCH_DEPTH, query_title_terms, search_terms
from .rerank_combinators import combine_rerank

log = logging.getLogger(__name__)

# Contributions a store adds after fusion rather than as a fused tier.
_RERANK_CLASSES = ("authority", "party_attr", "access_rate")

# Text hits read per shard. A shard returns candidates from the top
# ``bm25_shortlist_size`` (50) of the same index, in the same order up to the
# change of statistics.
_TEXT_DEPTH = 200


def text_scores(
    stores: Sequence[Any], terms: Sequence[str], query_text: Optional[str] = None,
) -> Optional[Dict[str, float]]:
    """``{gene_id: bm25}`` over ``stores`` as if they were one index.

    A long ``query_text`` with a title line is scored as one store scores it
    (``query_title.py``): all its terms, plus the title's own weighted score.
    ``None`` when the kernel or a current index is missing for any store.
    """
    if not native.has("bm25_search_shards"):
        return None
    dirs = [store._tantivy_dir_if_fresh(store.path) for store in stores]
    if not dirs or not all(dirs):
        return None
    weight = stores[0]._query_title_weight
    raw = search_terms(query_text) if weight > 0 else []
    title = query_title_terms(query_text or "", raw, stores[0]._query_title_min_terms)
    searches = [(raw, 1.0), (title, weight)] if title else [([t for t in terms if len(t) > 2], 1.0)]
    total: Dict[str, float] = {}
    for words, factor in searches:
        per_store = native.bm25_search_shards(
            dirs, words, TITLE_FETCH_DEPTH if title else _TEXT_DEPTH, **stores[0]._tantivy_boost_kwargs())
        if per_store is None:
            return None
        # A document held by two shards scores the same in both.
        for gid, score in {g: -s for hits in per_store for g, s in hits}.items():
            total[gid] = total.get(gid, 0.0) + factor * score
    return total


def rank_candidates(
    store: Any,
    docs: Mapping[str, Gene],
    tiers: Mapping[str, Mapping[str, float]],
    text: Mapping[str, float],
    limit: int,
    *,
    query_text: Optional[str] = None,
    rerank_combinator: Optional[str] = None,
    rerank_override: Optional[bool] = None,
) -> Tuple[Dict[str, float], List[str]]:
    """``(scores, ranked_ids)``, mirroring the final stage of ``query_docs``.

    ``store`` supplies the ranking settings; every shard has the same ones.
    """
    weights = {
        "tag_exact": store._tag_exact_weight,
        "tag_prefix": store._tag_prefix_weight,
        "lex_anchor": store._lex_anchor_weight,
        "filename_anchor": getattr(store, "_filename_anchor_weight", 4.0),
        "harmonic": store._harmonic_weight,
        "sr": store._sr_weight,
        "entity_graph": store._entity_graph_weight,
    }
    fuser = Fuser(k=store._rrf_k)
    fuser.add_tier("fts5", [(g, s) for g, s in text.items() if g in docs], weight=store._fts5_weight)
    for name, weight in weights.items():
        hits = [(g, c[name]) for g, c in tiers.items() if name in c]
        if hits:
            fuser.add_tier(name, hits, weight=weight)
    fused = fuser.scores_for_ids(set(docs))
    by_class = {
        cls: {g: c[cls] for g, c in tiers.items() if cls in c} for cls in _RERANK_CLASSES}
    additive = {g: sum(tiers.get(g, {}).get(cls, 0.0) for cls in _RERANK_CLASSES) for g in docs}

    # A cascade reranks a varying prefix inside each shard; it is not repeated.
    rerank = (query_text is not None and store._rerank_effective(rerank_override)
              and not store._cascade_active())
    depth = store._rerank_pool_depth() if rerank else 0
    scores, ranked = combine_rerank(
        rerank_combinator or store._rerank_combinator, fused, additive, by_class,
        store._rrf_k, store._rerank_tier_weight, store._rerank_band_delta, max(limit, depth))
    if rerank:
        head = ranked[:depth]
        new = store._score_rerank(query_text, [docs[g] for g in head])
        if new is not None:
            order = [g for _s, g in sorted(zip((-x for x in new), head))]
            # As in query_docs: permute the head's own values onto the new
            # order, so later stages that sort by score keep it.
            scores.update(zip(order, sorted((scores[g] for g in head), reverse=True)))
            ranked = order + ranked[depth:]
    return scores, ranked[:limit]
