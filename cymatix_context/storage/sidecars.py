"""Native sidecar builders (``<db>.tagidx`` and ``<db>.tantivy``).

Builds or refreshes the Rust acceleration sidecars alongside a SQLite store:

* ``<db>.tagidx`` — memory-mapped tag postings + gene_id table (exact match to
  SQL tag scans; freshness tracked via ``tagidx_state(gen, dirty)``).
* ``<db>.tantivy`` — Tantivy Block-Max WAND BM25 index (2-3x faster BM25
  retrieval than SQLite FTS5; stamped with ``.cymatix_gen`` matching
  ``tagidx_state.gen`` so post-build writes trigger an automatic fallback to
  live SQLite FTS5 until the next rebuild).

Both builders are safe no-ops when ``cymatix_native`` is not installed or when
the store is in-memory.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import time
from typing import Any, Dict, Optional

from .. import native
from .ddl import _create_tag_clean_gen
from .tagidx import build_tag_index, tag_index_path

log = logging.getLogger(__name__)

_GEN_FILENAME = ".cymatix_gen"


def bm25_index_path(db_path: str) -> str:
    return f"{db_path}.tantivy"


def _is_file_store(db_path: str) -> bool:
    if not db_path or db_path == ":memory:" or db_path.startswith("file:"):
        return False
    return os.path.isfile(db_path)


def _stamp_or_read_gen(db_path: str, *, busy_timeout_s: float = 60.0) -> int:
    """Return current clean ``tagidx_state.gen``, stamping a fresh one if dirty."""
    conn = sqlite3.connect(db_path, timeout=busy_timeout_s)
    try:
        conn.isolation_level = None
        _create_tag_clean_gen(conn.cursor())
        row = conn.execute(
            "SELECT gen, dirty FROM tagidx_state WHERE id = 0"
        ).fetchone()
        if row is not None and int(row[1]) == 0 and int(row[0]) > 0:
            return int(row[0])
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE tagidx_state SET gen = gen + 1, dirty = 0 WHERE id = 0"
            )
            gen = int(
                conn.execute(
                    "SELECT gen FROM tagidx_state WHERE id = 0"
                ).fetchone()[0]
            )
            conn.execute("COMMIT")
            return gen
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def build_bm25_index(
    db_path: str,
    *,
    num_threads: int = 4,
    heap_mb: int = 512,
    gen: Optional[int] = None,
    busy_timeout_s: float = 60.0,
    schema: str = "v2",
) -> Dict[str, Any]:
    """Build (or rebuild) the Tantivy BM25 sidecar ``<db>.tantivy``.

    ``schema`` is ``"v2"`` (default, multi-field) or ``"v1"`` (legacy single
    body field); see ``[retrieval] tantivy_schema``.

    Builds into a sibling temp directory, stamps ``.cymatix_gen`` for freshness
    tracking, releases cached Tantivy readers, and swaps the directory into
    place. Raises when ``cymatix_native`` lacks ``bm25_build_from_sqlite``.
    """
    if not native.has("bm25_build_from_sqlite"):
        raise RuntimeError(
            "cymatix_native without bm25_build_from_sqlite; rebuild the extension"
        )
    db_path = os.path.abspath(db_path)
    out_dir = bm25_index_path(db_path)
    tmp_dir = f"{out_dir}.tmp-{os.getpid()}"
    old_dir = f"{out_dir}.old-{os.getpid()}"
    t0 = time.perf_counter()

    if gen is None:
        gen = _stamp_or_read_gen(db_path, busy_timeout_s=busy_timeout_s)

    if os.path.exists(tmp_dir):
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if os.path.exists(old_dir):
        shutil.rmtree(old_dir, ignore_errors=True)

    try:
        res = native.bm25_build_from_sqlite(
            db_path, tmp_dir, num_threads=num_threads, heap_mb=heap_mb, schema=schema
        )
        if res is None:
            raise RuntimeError("native.bm25_build_from_sqlite returned None")
        n_docs, _rust_s = res
        with open(os.path.join(tmp_dir, _GEN_FILENAME), "w", encoding="utf-8") as fh:
            fh.write(f"{int(gen)}\n")

        native.clear_bm25_pool(out_dir)
        swapped_old = False
        if os.path.exists(out_dir):
            os.replace(out_dir, old_dir)
            swapped_old = True
        try:
            os.replace(tmp_dir, out_dir)
        except BaseException:
            if swapped_old and os.path.exists(old_dir) and not os.path.exists(out_dir):
                os.replace(old_dir, out_dir)
            raise
        if swapped_old:
            shutil.rmtree(old_dir, ignore_errors=True)
    finally:
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return {
        "gen": int(gen),
        "n_docs": int(n_docs),
        "seconds": round(time.perf_counter() - t0, 2),
        "path": out_dir,
        "schema": schema,
    }


def build_all_sidecars(
    db_path: str,
    *,
    build_tagidx: bool = True,
    build_tantivy: bool = True,
    num_threads: int = 4,
    heap_mb: int = 512,
    busy_timeout_s: float = 60.0,
    tantivy_schema: str = "v2",
) -> Dict[str, Any]:
    """Build all enabled native sidecars for ``db_path``.

    Gracefully skips when ``cymatix_native`` is unavailable or ``db_path`` is
    not a file-backed store. Per-sidecar errors are logged and recorded under
    ``errors`` without raising, so ingest callers never fail on a sidecar hiccup.
    """
    report: Dict[str, Any] = {
        "tagidx": None,
        "tantivy": None,
        "skipped": None,
        "errors": [],
    }
    if not _is_file_store(db_path):
        report["skipped"] = "not a file-backed store"
        return report
    if not native.AVAILABLE:
        report["skipped"] = f"native unavailable ({native.status().get('reason', 'unknown')})"
        return report

    shared_gen: Optional[int] = None
    if build_tagidx and native.has("tagidx_build"):
        try:
            tagidx_res = build_tag_index(db_path, busy_timeout_s=busy_timeout_s)
            report["tagidx"] = tagidx_res
            shared_gen = int(tagidx_res["gen"])
        except Exception as exc:  # noqa: BLE001
            log.warning("tagidx sidecar build failed for %s: %s", db_path, exc)
            report["errors"].append({"sidecar": "tagidx", "error": f"{type(exc).__name__}: {exc}"})

    if build_tantivy and native.has("bm25_build_from_sqlite"):
        try:
            tantivy_res = build_bm25_index(
                db_path,
                num_threads=num_threads,
                heap_mb=heap_mb,
                gen=shared_gen,
                busy_timeout_s=busy_timeout_s,
                schema=tantivy_schema,
            )
            report["tantivy"] = tantivy_res
        except Exception as exc:  # noqa: BLE001
            log.warning("tantivy sidecar build failed for %s: %s", db_path, exc)
            report["errors"].append({"sidecar": "tantivy", "error": f"{type(exc).__name__}: {exc}"})

    return report


__all__ = [
    "bm25_index_path",
    "build_all_sidecars",
    "build_bm25_index",
    "build_tag_index",
    "tag_index_path",
]
