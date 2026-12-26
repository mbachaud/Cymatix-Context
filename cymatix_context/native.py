"""Optional Rust kernels (``cymatix_native``), with a pure-Python reference.

EXPERIMENTAL, issue #552. The extension was built from ``native/`` with
maturin until v0.15.0, and is now a part of the Rust program (``rust/cymatix-core/src/kernels``); ``pip install cymatix-context`` never pulls it in, and without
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

# Bump together with ABI_VERSION in native/src/lib.rs of v0.15.0 whenever a kernel's
# signature or semantics change. 2: authority_scan.
# 3: authority_scan returns (hits, access_maybe) + parallel workers.
# 4: adds tag_postings_scan and tag_prefix_scan.
# 5: adds tag_exact_and_lex_scan and NativeRrfFuser.
# 6: inverted parallel valid + integer-interned tag_exact_and_lex_scan.
# 7: tag_exact_and_lex_scan supports tag_idf_enabled and tag_df_cap.
# 8: adds Tantivy Block-Max WAND BM25 sidecar (bm25_build_from_sqlite, bm25_search, clear_bm25_pool).
# 9: adds Rust-held tier handles (NativeTier, *_scan_h, tier_union_len) and NativeLazyRrf.
# 10: opt-in v2 multi-field Tantivy schema (bm25_build_from_sqlite(schema=)) and
#     per-field boosts on bm25_search(exact_boost=, stem_boost=, meta_boost=).
ABI_VERSION = 10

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

    Defaults to ``0`` (``"auto"``), letting Rust pick up to 4 workers for pools
    >= 4,000 candidates. Set ``1`` for serial; positive integers are clamped to
    ``1.._MAX_SCAN_WORKERS``.
    """
    raw = os.environ.get("CYMATIX_NATIVE_SCAN_WORKERS", "").strip().lower()
    if not raw or raw == "auto":
        return 0
    try:
        val = int(raw)
    except ValueError:
        return 0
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
    *,
    handle: bool = False,
) -> Optional[Any]:
    """Tier-2 prefix-tag SQL + scoring read in Rust with the GIL released.

    Returns ``None`` when native is unavailable or the scan fails, and the
    caller takes the Python path. ``handle=True`` returns a ``NativeTier``
    (pairs kept in Rust) instead of a list.
    """
    global _tag_prefix_warned
    if _mod is None:
        return None
    try:
        fn = _mod.tag_prefix_scan_h if handle else _mod.tag_prefix_scan
        return fn(db_path, sql, params, float(weight), int(cache_size))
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
    tag_idf_enabled: bool = False,
    tag_df_cap: float = 0.0,
    handles: bool = False,
    skip_validation: bool = False,
    exclude: Sequence[str] = (),
) -> Optional[Tuple[Any, Any]]:
    """Fused Tier-1 exact-tag (including optional IDF/df_cap) + lex_anchor scan in Rust.

    Returns ``(tag_exact_ranked, lex_anchor_ranked)`` or ``None`` on fallback;
    with ``handles=True`` both are ``NativeTier`` handles instead of lists.
    ``skip_validation=True`` treats every posting's gene as valid except the
    ``exclude`` ids (the snapshot's cold documents); the caller must have
    established that (``KnowledgeStore._tag_clean_snapshot``). An older build
    without it, or without ``exclude`` when some are given, simply validates.
    """
    global _tag_exact_lex_warned
    if _mod is None:
        return None
    w = _scan_workers_from_env() if workers is None else max(0, int(workers))
    extra: Dict[str, Any] = {}
    if skip_validation and has("tag_scan_skip_validation"):
        if not exclude:
            extra = {"skip_validation": True}
        elif has("tag_clean_exclude"):
            extra = {"skip_validation": True, "exclude": [str(g) for g in exclude]}
    try:
        fn = _mod.tag_exact_and_lex_scan_h if handles else _mod.tag_exact_and_lex_scan
        return fn(
            db_path, rows_sql, rows_params, valid_prefix_sql, valid_prefix_params,
            list(query_terms), float(tag_exact_weight), float(lex_anchor_weight),
            int(total_genes_est), int(cache_size), int(batch), w,
            bool(tag_idf_enabled), float(tag_df_cap), **extra,
        )
    except Exception as exc:  # noqa: BLE001 - any failure means "use Python"
        if not _tag_exact_lex_warned:
            log.warning("native tag_exact_and_lex_scan failed, using Python: %s", exc)
            _tag_exact_lex_warned = True
        return None


_tagidx_warned = False


def _tagidx_failed(what: str, exc: Exception) -> None:
    global _tagidx_warned
    if not _tagidx_warned:
        log.warning("tag index sidecar %s failed, using SQL: %s", what, exc)
        _tagidx_warned = True


def tagidx_build(db_path: str, out_path: str, gen: int) -> Tuple[int, int, int, int, int]:
    """Build the tag index sidecar (EXPERIMENTAL; guard with ``has``). Raises on failure.

    Returns ``(n_docs, n_tags, n_postings, n_skipped, bytes)``. Use
    ``storage.tagidx.build_tag_index``, which stamps ``gen`` first.
    """
    return tuple(_mod.tagidx_build(str(db_path), str(out_path), int(gen)))


def tagidx_exact_and_lex(
    idx_path: str,
    gen: int,
    query_terms: Sequence[str],
    tag_exact_weight: float,
    lex_anchor_weight: float,
    total_genes_est: int,
    *,
    tag_idf_enabled: bool = False,
    tag_df_cap: float = 0.0,
    handles: bool = False,
    exclude: Sequence[str] = (),
) -> Optional[Tuple[Any, Any]]:
    """Tier 1 + lex_anchor from the sidecar; same output as ``tag_exact_and_lex_scan``
    with ``skip_validation`` (and ``exclude``, the snapshot's cold documents).
    ``None`` when unavailable, the wrong generation, or broken.
    """
    if not has("tagidx_exact_and_lex") or (exclude and not has("tag_clean_exclude")):
        return None
    extra = {"exclude": [str(g) for g in exclude]} if exclude else {}
    try:
        return _mod.tagidx_exact_and_lex(
            str(idx_path), int(gen), list(query_terms), float(tag_exact_weight),
            float(lex_anchor_weight), int(total_genes_est), bool(tag_idf_enabled),
            float(tag_df_cap), bool(handles), **extra,
        )
    except Exception as exc:  # noqa: BLE001 - any failure means "use SQL"
        _tagidx_failed("exact_and_lex", exc)
        return None


def tagidx_prefix(
    idx_path: str,
    gen: int,
    bounds: Sequence[Tuple[str, str]],
    weight: float,
    *,
    handle: bool = False,
    exclude: Sequence[str] = (),
) -> Optional[Any]:
    """Tier 2 from the sidecar; same rows as the validating prefix SQL over ``bounds``
    (its ``[lo, hi)`` pairs), without the ``exclude`` ids (the snapshot's cold
    documents). ``None`` when unavailable, the wrong generation, or broken.
    """
    if not has("tagidx_prefix") or (exclude and not has("tag_clean_exclude")):
        return None
    extra = {"exclude": [str(g) for g in exclude]} if exclude else {}
    try:
        return _mod.tagidx_prefix(
            str(idx_path), int(gen), [(str(a), str(b)) for a, b in bounds],
            float(weight), bool(handle), **extra,
        )
    except Exception as exc:  # noqa: BLE001 - any failure means "use SQL"
        _tagidx_failed("prefix", exc)
        return None


def tagidx_release(path: Optional[str] = None) -> None:
    """Drop the cached sidecar map for ``path`` (all with None) so it can be replaced."""
    if has("tagidx_release"):
        _mod.tagidx_release(path)


def new_lazy_rrf(k: int, gate_top_m: int = 0, gate_min_score: float = 0.0) -> Any:
    """Create a ``NativeLazyRrf`` (keeps tiers, scores only requested ids), else ``None``."""
    if _mod is None:
        return None
    try:
        return _mod.NativeLazyRrf(int(k), int(gate_top_m), float(gate_min_score))
    except Exception:  # noqa: BLE001
        return None


def tier_union_len(tiers: Sequence[Any]) -> int:
    """Distinct gene_ids across ``NativeTier`` handles (requires native)."""
    return int(_mod.tier_union_len(list(tiers)))


def has(name: str) -> bool:
    """True when the loaded extension exports ``name``.

    For additive EXPERIMENTAL kernels that every caller guards with a Python
    fallback, so an older ABI-compatible build simply lacks them.
    """
    return _mod is not None and hasattr(_mod, name)


def coverage_features(query: str, docs: List[str]) -> List[Tuple[float, float]]:
    """``(cov, prox)`` per document (EXPERIMENTAL; guard with ``has``)."""
    return [(float(c), float(p)) for c, p in _mod.coverage_features(query, docs)]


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


_bm25_search_warned = False


def bm25_build_from_sqlite(
    db_path: str,
    index_dir: str,
    *,
    num_threads: int = 4,
    heap_mb: int = 512,
    schema: str = "v1",
) -> Optional[Tuple[int, float]]:
    """Build a Tantivy Block-Max WAND BM25 sidecar index from SQLite ``genes``.

    ``schema="v2"`` (EXPERIMENTAL) builds the multi-field index
    (body_exact + body_stem + meta); ``"v1"`` is the single-field default.
    """
    if _mod is None:
        return None
    return _mod.bm25_build_from_sqlite(
        str(db_path), str(index_dir), int(num_threads), int(heap_mb), schema=str(schema),
    )


def bm25_search(
    index_dir: str,
    terms: Sequence[str],
    limit: int,
    *,
    exact_boost: float = 1.0,
    stem_boost: float = 1.0,
    meta_boost: float = 1.0,
) -> Optional[List[Tuple[str, float]]]:
    """Search a Tantivy Block-Max WAND BM25 sidecar index.

    The boosts weight the fields of a v2 index (0 drops a field); v1 indexes
    ignore them. Returns ``[(gene_id, -bm25_score), ...]`` or ``None`` on fallback.
    """
    global _bm25_search_warned
    if _mod is None:
        return None
    try:
        return _mod.bm25_search(
            str(index_dir), list(terms), int(limit),
            exact_boost=float(exact_boost), stem_boost=float(stem_boost),
            meta_boost=float(meta_boost),
        )
    except Exception as exc:  # noqa: BLE001 - any failure falls back to SQLite FTS5
        if not _bm25_search_warned:
            log.warning("native bm25_search failed, falling back to SQLite FTS5: %s", exc)
            _bm25_search_warned = True
        return None


def bm25_search_shards(
    index_dirs: Sequence[str],
    terms: Sequence[str],
    limit: int,
    *,
    exact_boost: float = 1.0,
    stem_boost: float = 1.0,
    meta_boost: float = 1.0,
) -> Optional[List[List[Tuple[str, float]]]]:
    """``bm25_search`` on each index, scored with the statistics of all of them.

    Returns one ``[(gene_id, -bm25_score), ...]`` per index, in input order, or
    ``None`` when the kernel is missing or any index cannot be searched.
    """
    if not has("bm25_search_shards"):
        return None
    try:
        return _mod.bm25_search_shards(
            [str(d) for d in index_dirs], list(terms), int(limit),
            exact_boost=float(exact_boost), stem_boost=float(stem_boost),
            meta_boost=float(meta_boost),
        )
    except Exception:  # noqa: BLE001 - the caller falls back to the per-shard merge
        log.warning("native bm25_search_shards failed", exc_info=True)
        return None


def new_bm25_overlay(index_dir: str) -> Any:
    """``Bm25Overlay`` for the sidecar at ``index_dir`` (guard with ``has``)."""
    return _mod.Bm25Overlay(str(index_dir))


def bm25_swap_dir(tmp_dir: str, index_dir: str, old_dir: str) -> None:
    """Install a finished BM25 index directory, waiting out this process's
    running searches (guard with ``has``). Raises ``OSError`` on failure."""
    _mod.bm25_swap_dir(str(tmp_dir), str(index_dir), str(old_dir))


def clear_bm25_pool(index_dir: Optional[str] = None) -> None:
    """Release cached Tantivy readers for ``index_dir`` (all with None)."""
    if _mod is not None:
        _mod.clear_bm25_pool(index_dir)


reload()
