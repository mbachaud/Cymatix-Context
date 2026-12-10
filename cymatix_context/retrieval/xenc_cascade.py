"""Cross-encoder depth cascade for the ``query_docs`` rerank seam (opt-in).

``[retrieval] rerank_cascade_depths`` (e.g. ``[24, 50, 200]``) turns the
single-shot pre-cap rerank into slices: score fused ranks 1-24; if the best
score is below ``rerank_cascade_tau``, also score 25-50; if still below, score
51-200. Each candidate is scored at most once. Only the scored prefix is
reordered by the cross-encoder; ranks below it keep the fused order.

``tau`` is in the scorer's own units. The Rust ``cymatix-rerank-daemon`` returns
raw logits (3.6 is the value the #607 harness used for bge-reranker-v2-m3);
the in-process ``rerank_backend.score_pairs`` returns sigmoid probabilities, so
a logit tau above 1.0 there means "always widen to the last depth".

``rerank_pair_text = "query_window"`` scores ``[source_id] <snippet>`` where the
snippet is the query-term-densest window of the body (1600 chars on the first
two passes, 1000 on the rest) instead of ``summary [domains]``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence

_TERM_RE = re.compile(r"[A-Za-z0-9_]{3,}")
_STOP = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was",
    "were", "not", "but", "can", "all", "one", "has", "had", "you", "your",
    "they", "their", "will", "would", "could", "should", "about", "into",
    "than", "then", "them", "these", "those", "which", "when", "where", "what",
    "who", "how", "why", "also", "been", "being", "some", "such", "only", "more",
    "does", "did", "any", "its", "out", "our", "his", "her", "she", "him",
})

PAIR_TEXT_MODES = ("summary", "query_window")
WINDOW_CHARS = (1600, 1600, 1000)  # per pass index; later passes reuse the last


def window_chars_for_pass(pass_idx: int) -> int:
    return WINDOW_CHARS[min(pass_idx, len(WINDOW_CHARS) - 1)]


def query_terms(query: str) -> List[str]:
    """Lower-cased, de-duplicated query tokens of 3+ chars, minus stopwords."""
    out: List[str] = []
    seen = set()
    for tok in _TERM_RE.findall(query or ""):
        t = tok.lower()
        if t not in _STOP and t not in seen:
            out.append(t)
            seen.add(t)
    return out


def query_window(text: str, terms: Sequence[str], win_chars: int) -> str:
    """The ``win_chars`` window of whitespace-normalised ``text`` that covers the
    most distinct query terms (then the most hits); the head if no term occurs."""
    clean = " ".join((text or "").split())
    if len(clean) <= win_chars:
        return clean
    low = clean.lower()
    hits = []
    for t in terms:
        start = 0
        while len(hits) <= 150:
            pos = low.find(t, start)
            if pos == -1:
                break
            hits.append((pos, t))
            start = pos + len(t)
    if not hits:
        return clean[:win_chars]
    hits.sort()
    best_score, best_start, j = -1, 0, 0
    counts: dict = {}
    for i, (pos_i, ti) in enumerate(hits):
        counts[ti] = counts.get(ti, 0) + 1
        while hits[j][0] < pos_i - win_chars:
            tj = hits[j][1]
            counts[tj] -= 1
            if counts[tj] == 0:
                del counts[tj]
            j += 1
        score = len(counts) * 10 + (i - j + 1)
        if score > best_score:
            best_score = score
            center = (hits[j][0] + pos_i) // 2
            best_start = max(0, min(len(clean) - win_chars, center - win_chars // 2))
    return clean[best_start: best_start + win_chars]


def cascade_pair_text(doc, terms: Sequence[str], win_chars: int) -> str:
    """``[source_id] <query window>`` for ``doc`` (no prefix without a source)."""
    w = query_window(getattr(doc, "content", "") or "", terms, win_chars)
    src = getattr(doc, "source_id", None) or ""
    return f"[{src}] {w}" if src else w


@dataclass
class CascadeResult:
    scored: int                     # length of the scored prefix of the candidate list
    passes: int                     # slices actually scored
    scores: List[float] = field(default_factory=list)  # one per scored candidate


def run_cascade(
    n_candidates: int,
    depths: Sequence[int],
    tau: float,
    score_slice: Callable[[int, int, int], Optional[List[float]]],
) -> CascadeResult:
    """Score ``[0:depths[0])``, then widen slice by slice while the best score
    so far is below ``tau``. ``score_slice(start, end, pass_idx)`` returns one
    score per candidate in the slice, or ``None`` on failure — a failure stops
    the cascade and keeps whatever prefix was already scored."""
    scores: List[float] = []
    prev = 0
    passes = 0
    best = float("-inf")
    for pass_idx, depth in enumerate(depths):
        end = min(int(depth), n_candidates)
        if end <= prev:
            break
        if pass_idx > 0 and best >= tau:
            break
        got = score_slice(prev, end, pass_idx)
        if got is None or len(got) != end - prev:
            break
        scores.extend(float(s) for s in got)
        best = max(best, max(scores))
        passes += 1
        prev = end
    return CascadeResult(scored=prev, passes=passes, scores=scores)
