"""Optional Rust kernels (``cymatix_native``), with a pure-Python reference.

EXPERIMENTAL, issue #552. The extension lives in ``native/`` and is built
with maturin; ``pip install cymatix-context`` never pulls it in, and without
it every caller takes the Python path unchanged.

Contract for every kernel exposed here:

* It returns ``None`` when native is unavailable, and the caller runs the
  Python reference.
* Per item, a kernel answers only where it reproduces the Python reference
  exactly and yields ``None`` for that item otherwise (non-ASCII text,
  unusual JSON shapes). The caller runs the reference for those items, so
  results are identical with or without the extension.

Native is used when importable. ``CYMATIX_NATIVE=0`` disables it. A wheel
built for a different ``ABI_VERSION`` than this shim expects is ignored with
a warning, never half-used. ``status()`` reports what was loaded and why.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Sequence

log = logging.getLogger(__name__)

# Bump together with ABI_VERSION in native/src/lib.rs whenever a kernel's
# signature or semantics change.
ABI_VERSION = 1

_OFF_VALUES = frozenset({"0", "false", "off", "no"})

_mod: Any = None
AVAILABLE = False
_reason = "not loaded"


def reload() -> None:
    """(Re)resolve the extension; reads ``CYMATIX_NATIVE`` now."""
    global _mod, AVAILABLE, _reason
    _mod, AVAILABLE = None, False
    if os.environ.get("CYMATIX_NATIVE", "").strip().lower() in _OFF_VALUES:
        _reason = "disabled by CYMATIX_NATIVE=0"
        return
    try:
        import cymatix_native as mod  # type: ignore[import-not-found]
    except ImportError:
        _reason = "cymatix_native not installed"
        return
    got = getattr(mod, "ABI_VERSION", None)
    if got != ABI_VERSION:
        _reason = f"ABI mismatch: extension {got}, shim expects {ABI_VERSION}"
        log.warning("cymatix_native ignored: %s", _reason)
        return
    _mod, AVAILABLE, _reason = mod, True, "loaded"


def status() -> Dict[str, Any]:
    """Loaded state for diagnostics and receipts."""
    return {
        "available": AVAILABLE,
        "reason": _reason,
        "abi_version": ABI_VERSION,
        "extension_version": getattr(_mod, "__version__", None) if _mod else None,
    }


def authority_boosts(
    rows: Sequence[Any],
    lower_terms: List[str],
    now: float,
    window: float,
) -> Optional[List[Optional[float]]]:
    """Per-row authority boost (source + domain primacy + recency).

    ``rows`` are indexable as ``(gene_id, source_id, promoter, epigenetics)``
    (``sqlite3.Row`` or tuples). Returns ``None`` when native is unavailable;
    otherwise one entry per row, ``None`` where the Python reference must
    decide. Selectivity-weighted source authority is not covered: callers
    must not use this when ``authority_path_selectivity`` is on.
    """
    if _mod is None:
        return None
    return _mod.authority_boosts(rows, lower_terms, now, window)


reload()
