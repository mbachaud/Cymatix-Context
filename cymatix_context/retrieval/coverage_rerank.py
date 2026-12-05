"""Model-free coverage rerank (EXPERIMENTAL, opt-in).

Selected with ``[retrieval] rerank_enabled = true`` + ``rerank_model =
"coverage"``: the #341 pre-cap rerank seam then scores its head with this
module instead of a cross-encoder. No model, no torch import.

Per candidate, over its FULL content (not the cross-encoder's capped pair text):

* tokens: lowercase, maximal ASCII ``[a-z0-9]+`` runs, length > 2, minus a fixed
  English stopword list;
* ``cov``: IDF-weighted fraction of the distinct query terms present, with
  ``idf(t) = ln(1 + P / max(df_pool(t), 1))`` over the P candidates;
* score = ``cov + K / (K + pos + 1)``, ``pos`` = the candidate's fused position,
  ``K = 20``, so the fused order survives wherever coverage ties.

``prox`` (shortest window covering every present term) is computed for
diagnostics and kept bit-identical with the Rust kernel, but the shipped score
does not use it: the probe that chose ``cov + 1*rrf`` on the ERB tune quarter
found proximity added nothing.

The Rust kernel (``cymatix_native.coverage_features``) is used when the loaded
extension has it; this module's Python reference is the parity oracle.
"""
from __future__ import annotations

import math
import re
from typing import List, Sequence, Tuple

from .. import native

RANK_PRIOR_K = 20

_STOP = frozenset("""a an and are as at be but by can do does for from has have how i if in into is it its
of on or that the their them then there these they this to was we were what when where which who
why will with you your about after all also any been before both did each had he her his more most
no not only other our out over so some such than too very would should could may might must shall
""".split())
_TOK = re.compile(r"[a-z0-9]+")


def terms(text: str) -> List[str]:
    return [t for t in _TOK.findall(text.lower()) if len(t) > 2 and t not in _STOP]


def _min_window(positions_by_term) -> int:
    """Shortest token window containing one position of every term (sweep)."""
    need = len(positions_by_term)
    if need <= 1:
        return 0
    events = sorted((p, t) for t, ps in positions_by_term.items() for p in ps)
    cnt: dict = {}
    have, best, lo = 0, math.inf, 0
    for hi in range(len(events)):
        t = events[hi][1]
        cnt[t] = cnt.get(t, 0) + 1
        if cnt[t] == 1:
            have += 1
        while have == need:
            best = min(best, events[hi][0] - events[lo][0])
            tl = events[lo][1]
            cnt[tl] -= 1
            if cnt[tl] == 0:
                have -= 1
            lo += 1
    return best


def coverage_features_py(query: str, docs: Sequence[str]) -> List[Tuple[float, float]]:
    """``(cov, prox)`` per document, in input order (Python reference)."""
    qt = list(dict.fromkeys(terms(query)))
    toks = [terms(d) for d in docs]
    sets = [set(t) for t in toks]
    p = len(docs)
    df = {t: sum(1 for s in sets if t in s) for t in qt}
    idf = {t: math.log(1 + p / (df[t] or 1)) for t in qt}
    tot = sum(idf.values()) or 1.0
    out: List[Tuple[float, float]] = []
    for tk, st in zip(toks, sets):
        present = [t for t in qt if t in st]
        cov = sum(idf[t] for t in present) / tot
        if present:
            pbt = {t: [j for j, x in enumerate(tk) if x == t] for t in present}
            prox = 1.0 / (1.0 + _min_window(pbt))
        else:
            prox = 0.0
        out.append((cov, prox))
    return out


def coverage_features(query: str, docs: Sequence[str]) -> List[Tuple[float, float]]:
    """Rust kernel when loaded, else the Python reference (same bits)."""
    if native.has("coverage_features"):
        return native.coverage_features(query, list(docs))
    return coverage_features_py(query, docs)


def coverage_scores(query: str, docs: Sequence[str], k: int = RANK_PRIOR_K) -> List[float]:
    """Rerank score per document; ``docs`` must be in fused order."""
    return [cov + k / (k + pos + 1)
            for pos, (cov, _prox) in enumerate(coverage_features(query, docs))]
