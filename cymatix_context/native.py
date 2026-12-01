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
from typing import Any, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

# Bump together with ABI_VERSION in native/src/lib.rs whenever a kernel's
# signature or semantics change. 2: authority_scan.
# 3: authority_scan returns (hits, access_maybe) + parallel workers.
# 4: adds tag_postings_scan and tag_prefix_scan.
# 5: adds tag_exact_and_lex_scan and NativeRrfFuser.
# 6: inverted parallel valid + integer-interned tag_exact_and_lex_scan.
ABI_VERSION = 6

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


_scan_warned = False


_MAX_SCAN_WORKERS = 8


def _scan_workers_from_env() -> int:
    """Resolve worker count for ``authority_scan`` from ``CYMATIX_NATIVE_SCAN_WORKERS``.

    Defaults to ``1`` (serial) so parallel workers remain opt-in until
    measured with equal-RAM and concurrent-load receipts. ``"auto"`` or ``"0"``
    lets Rust pick up to 4 workers for pools >= 4,000 candidates; positive
    integers are clamped to ``1.._MAX_SCAN_WORKERS``.
    """
    raw = os.environ.get("CYMATIX_NATIVE_SCAN_WORKERS", "").strip().lower()
    if not raw:
        return 1
    if raw == "auto":
        return 0
    try:
        val = int(raw)
    except ValueError:
        return 1
    if val <= 0:
        return 0
    return min(val, _MAX_SCAN_WORKERS)


def authority_scan(
    db_path: str,
    sql_prefix: str,
    gene_ids: List[str],
    lower_terms: List[str],
    now: float,
    window: float,
    cache_size: int,
    batch: int,
    *,
    include_access_rate: bool = False,
    workers: Optional[int] = None,
) -> Optional[Tuple[List[Tuple[int, str, Optional[float]]], List[str]]]:
    """Authority heads read and scored in Rust, from the store file itself.

    Returns ``None`` when native is unavailable or the scan fails (logged
    once at warning), and the caller takes the Python path. Otherwise returns
    ``(hits, access_maybe)`` where ``hits`` contains only the rows that matter,
    in row order: ``(pos, gene_id, boost > 0)`` or ``(pos, gene_id, None)``
    where the Python reference must decide, and ``access_maybe`` lists
    ``gene_id``s that may have recent accesses when ``include_access_rate`` is
    True. Selectivity weighting is not covered.
    """
    global _scan_warned
    if _mod is None:
        return None
    w = _scan_workers_from_env() if workers is None else max(0, int(workers))
    try:
        return _mod.authority_scan(
            db_path, sql_prefix, gene_ids, lower_terms,
            now, window, int(cache_size), int(batch),
            bool(include_access_rate), w,
        )
    except Exception as exc:  # noqa: BLE001 - any failure means "use Python"
        if not _scan_warned:
            log.warning("native authority_scan failed, using Python: %s", exc)
            _scan_warned = True
        return None


_tag_postings_warned = False
_tag_prefix_warned = False


def tag_postings_scan(
    db_path: str,
    rows_sql: str,
    rows_params: Sequence[Any],
    valid_sql: str,
    valid_params: Sequence[Any],
    cache_size: int,
) -> Optional[Tuple[Dict[str, List[str]], Optional[Dict[str, int]]]]:
    """Exact-tag postings + optional per-term distinct-gene DF read in Rust.

    Returns ``None`` when native is unavailable or the scan fails, and the
    caller takes the Python path. ``term_df`` is ``None`` when no live rows
    matched ``valid_sql`` and ``rows_sql`` was skipped.
    """
    global _tag_postings_warned
    if _mod is None:
        return None
    try:
        return _mod.tag_postings_scan(
            db_path, rows_sql, rows_params, valid_sql, valid_params, int(cache_size),
        )
    except Exception as exc:  # noqa: BLE001 - any failure means "use Python"
        if not _tag_postings_warned:
            log.warning("native tag_postings_scan failed, using Python: %s", exc)
            _tag_postings_warned = True
        return None


def tag_prefix_scan(
    db_path: str,
    sql: str,
    params: Sequence[Any],
    weight: float,
    cache_size: int,
) -> Optional[List[Tuple[str, float]]]:
    """Tier-2 prefix-tag SQL + scoring read in Rust with the GIL released.

    Returns ``None`` when native is unavailable or the scan fails, and the
    caller takes the Python path.
    """
    global _tag_prefix_warned
    if _mod is None:
        return None
    try:
        return _mod.tag_prefix_scan(db_path, sql, params, float(weight), int(cache_size))
    except Exception as exc:  # noqa: BLE001 - any failure means "use Python"
        if not _tag_prefix_warned:
            log.warning("native tag_prefix_scan failed, using Python: %s", exc)
            _tag_prefix_warned = True
        return None


_tag_exact_lex_warned = False


def tag_exact_and_lex_scan(
    db_path: str,
    rows_sql: str,
    rows_params: Sequence[Any],
    valid_prefix_sql: str,
    valid_prefix_params: Sequence[Any],
    query_terms: Sequence[str],
    tag_exact_weight: float,
    lex_anchor_weight: float,
    total_genes_est: int,
    cache_size: int,
    *,
    batch: int = 500,
    workers: Optional[int] = None,
) -> Optional[Tuple[List[Tuple[str, float]], List[Tuple[str, float]]]]:
    """Fused Tier-1 exact-tag + lex_anchor scan in Rust (inverted parallel valid).

    Returns ``(tag_exact_ranked, lex_anchor_ranked)`` or ``None`` on fallback.
    """
    global _tag_exact_lex_warned
    if _mod is None:
        return None
    w = _scan_workers_from_env() if workers is None else max(0, int(workers))
    try:
        return _mod.tag_exact_and_lex_scan(
            db_path, rows_sql, rows_params, valid_prefix_sql, valid_prefix_params,
            list(query_terms), float(tag_exact_weight), float(lex_anchor_weight),
            int(total_genes_est), int(cache_size), int(batch), w,
        )
    except Exception as exc:  # noqa: BLE001 - any failure means "use Python"
        if not _tag_exact_lex_warned:
            log.warning("native tag_exact_and_lex_scan failed, using Python: %s", exc)
            _tag_exact_lex_warned = True
        return None


def new_rrf_fuser(k: int, gate_top_m: int = 0, gate_min_score: float = 0.0) -> Any:
    """Create a ``NativeRrfFuser`` instance when native is available, else ``None``."""
    if _mod is None:
        return None
    try:
        return _mod.NativeRrfFuser(int(k), int(gate_top_m), float(gate_min_score))
    except Exception:  # noqa: BLE001
        return None


def clear_scan_pool(path: Optional[str] = None) -> None:
    """Close pooled native scan connections for ``path`` (all with None).

    No-op without native. ``KnowledgeStore.close()`` calls it for its own
    path so the store file can be deleted or replaced afterwards.
    """
    if _mod is not None:
        _mod.clear_scan_pool(path)


reload()
