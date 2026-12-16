"""
Splice trim — the model-free per-document cut used by the splice stage.

Each candidate document is cut to the splice target before assembly. The cut
is a prefix that refuses to silently lose query-term lines: when a query term
is missing from the kept prefix but appears on a line past the cut, that line
is rescued into a short tail block (see ``_query_aware_trim``).

Until this module replaced ``encoding/headroom_bridge.py``, an over-budget
document went to Headroom's Kompress model (or its log/diff compressors)
whenever ``headroom-ai`` was importable. Every published retrieval board ran
with that path off (``CYMATIX_DISABLE_HEADROOM=1``), so the trim below is the
path the receipts measured, and it is now the only one.
"""

from __future__ import annotations

from typing import Iterable, Optional

# Share of the target the rescued query-term tail may use.
_TRIM_TAIL_FRACTION = 0.4
_TRIM_SEPARATOR = "\n[...]\n"


def _query_aware_trim(
    content: str,
    target_chars: int,
    query_terms: Iterable[str],
) -> str:
    """Prefix cut that refuses to silently lose query-term lines.

    The legacy fallback ``content[:target_chars].strip()`` was
    query-agnostic: any answer past the cut was dropped — 6/50 SIKE xl
    needles had gold delivered with the answer truncated away. When
    ``query_terms`` are supplied and at least one is absent from the
    kept prefix but present on a line past the cut, that line is
    rescued into a tail block (document order, up to
    ``_TRIM_TAIL_FRACTION`` of the budget) and the head shrinks to keep
    the total within ``target_chars``. With no terms, or all terms
    already in the prefix, the output is byte-identical to the legacy
    cut.
    """
    prefix = content[:target_chars]
    terms = [t.lower() for t in (query_terms or []) if t and len(t) >= 3]
    if not terms:
        return prefix.strip()
    prefix_lower = prefix.lower()
    missing = [t for t in terms if t not in prefix_lower]
    if not missing:
        return prefix.strip()

    tail_budget = max(0, int(target_chars * _TRIM_TAIL_FRACTION) - len(_TRIM_SEPARATOR))
    kept: list = []
    used = 0
    pos = 0
    for line in content.splitlines(keepends=True):
        end = pos + len(line)
        # Only lines that would be clipped or lost by the prefix cut.
        if end > target_chars:
            line_lower = line.lower()
            if any(t in line_lower for t in missing):
                stripped = line.strip()
                if stripped:
                    cost = len(stripped) + 1  # newline joiner
                    if used + cost <= tail_budget:
                        kept.append(stripped)
                        used += cost
        pos = end
    if not kept:
        return prefix.strip()
    tail_block = "\n".join(kept)
    head_budget = target_chars - len(_TRIM_SEPARATOR) - len(tail_block)
    head = content[: max(0, head_budget)]
    return (head.rstrip() + _TRIM_SEPARATOR + tail_block).strip()


def compress_text(
    content: str,
    target_chars: int = 1000,
    content_type: Optional[Iterable[str]] = None,
    query_terms: Optional[Iterable[str]] = None,
) -> str:
    """Cut ``content`` to at most about ``target_chars`` characters.

    Parameters
    ----------
    content : str
        Raw document text.
    target_chars : int
        Cap on output length.
    content_type : iterable of str, optional
        Accepted for compatibility with the old Headroom dispatch, which
        picked a compressor by domain tag. Ignored.
    query_terms : iterable of str, optional
        Lowercase query keywords. Lines containing them are rescued past the
        cut (see ``_query_aware_trim``). ``None`` gives the plain prefix cut.

    Returns
    -------
    str
        ``content`` unchanged when it fits, otherwise the query-aware trim.
    """
    del content_type  # kept in the signature for existing callers
    if not content:
        return ""
    if len(content) <= target_chars:
        return content
    return _query_aware_trim(content, target_chars, query_terms or [])
