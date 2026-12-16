"""
Deprecated import path for the splice trim.

The Headroom bridge sent over-budget documents to Headroom's Kompress model
and its log, diff and code compressors whenever ``headroom-ai`` was
importable. Those compressors were removed; the splice stage now always runs
the model-free query-aware trim in ``encoding/splice_trim.py``, which is the
path every published retrieval board measured.

This module re-exports the trim so existing imports keep working. Import
from ``cymatix_context.encoding.splice_trim`` in new code.
``CYMATIX_DISABLE_HEADROOM`` is no longer read; setting it changes nothing.
"""

from __future__ import annotations

from .splice_trim import (  # noqa: F401
    _TRIM_SEPARATOR,
    _TRIM_TAIL_FRACTION,
    _query_aware_trim,
    compress_text,
)


def is_headroom_available() -> bool:
    """Always False: the splice stage no longer uses Headroom."""
    return False
