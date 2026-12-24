"""Keep a long query's title line from being drowned out by its body (#620).

A bug report names the problem in its first line and then spends hundreds of
words on logs, versions and code. BM25 over the deduplicated terms weighs both
the same, so documents that match the body win. For a query with a title line
and a long body, the Tier-3 fetch adds the title's own BM25 score, times
``[retrieval] query_title_weight``, to the full query's score.

Model-free. One-line and short queries never pass the gate, nor does a first
line that is no title: an opening paragraph, or a sentence spoken to the
reader, as prompts open with ("I will use the programming language pony.").
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

# Both searches read this deep before their scores are added, so a document
# found by only one of them is not cut before it can be ranked.
TITLE_FETCH_DEPTH = 3000
MIN_TITLE_TERMS = 3
MAX_TITLE_TERMS = 16
MAX_TITLE_WORDS = 20
_SPEAKING = frozenset({"i", "we", "you", "please", "hi", "hello"})

Hits = List[Tuple[str, float]]

_STOP = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was",
    "were", "not", "but", "can", "all", "one", "has", "had", "you", "your",
    "they", "their", "will", "would", "could", "should", "about", "into",
    "than", "then", "them", "these", "those", "which", "when", "where", "what",
    "who", "how", "why", "also", "been", "being", "some", "such", "only", "more",
    "does", "did", "any", "its", "out", "our", "his", "her", "she", "him",
})


def search_terms(query_text: Optional[str]) -> List[str]:
    """The distinct lower-case text-search terms of a raw query, in order."""
    words = (w.lower() for w in re.findall(r"[A-Za-z0-9_]{3,}", query_text or ""))
    return list(dict.fromkeys(w for w in words if w not in _STOP))


def _reads_like_a_title(line: str) -> bool:
    """False for a paragraph and for a sentence spoken to the reader.

    A spoken line must also end in a full stop: "I keep getting TypeError" is
    an issue title.
    """
    words = line.split()
    opener = words[0].lower().strip(",!").replace("\u2019", "'").split("'")[0]
    return len(words) <= MAX_TITLE_WORDS and not (opener in _SPEAKING and words[-1].endswith("."))


def query_title_terms(query_text: str, terms: Sequence[str], min_terms: int) -> List[str]:
    """The search terms in the query's title line, or ``[]`` if it has none.

    ``terms`` are the deduplicated lower-case terms the search will use; title
    terms are drawn only from them. A title counts when the query has a second
    non-empty line, the first one reads like a title and holds at least three
    terms, and the query holds at least ``min_terms`` terms and twice as many
    as the title.
    """
    lines = [ln for ln in (query_text or "").splitlines() if ln.strip()]
    if len(lines) < 2 or len(terms) < min_terms or not _reads_like_a_title(lines[0]):
        return []
    allowed = set(terms)
    title = [
        t for t in dict.fromkeys(w.lower() for w in re.findall(r"[A-Za-z0-9_]{3,}", lines[0]))
        if t in allowed
    ][:MAX_TITLE_TERMS]
    if len(title) < MIN_TITLE_TERMS or len(terms) < 2 * len(title):
        return []
    return title


def fuse_title_hits(hits: Hits, title_hits: Hits, weight: float, limit: int) -> Hits:
    """``hits`` plus ``weight`` x ``title_hits``, best first.

    Scores are negative BM25 (lower is better), as both search backends return
    them. Ties break on document id, so the order is deterministic.
    """
    total: Dict[str, float] = dict(hits)
    for gid, score in title_hits:
        total[gid] = total.get(gid, 0.0) + weight * score
    return sorted(total.items(), key=lambda kv: (kv[1], kv[0]))[:limit]
