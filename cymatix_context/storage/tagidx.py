"""Tag index sidecar (`<db>.tagidx`, EXPERIMENTAL): build and locate.

The tag tiers (Tier 1 tag_exact + lex_anchor, Tier 2 tag_prefix) can read their
postings from a memory-mapped sidecar instead of ``promoter_index``: the sorted
tag dictionary, each tag's postings as integer document numbers in ``gene_id``
order, and the ``gene_id`` table (``rust/cymatix-core/src/kernels/tagidx.rs``). Results are
identical to the SQL scans.

Freshness lives in ``tagidx_state(gen, dirty)`` (``storage/ddl.py``). A build:

1. stamps a new ``gen`` with ``dirty = 0`` in a short write transaction;
2. builds in Rust inside ONE read transaction that must still see
   ``(gen, 0)`` (any write in between sets ``dirty`` and the build fails), and
   writes ``gen`` into the file;
3. replaces ``<db>.tagidx`` atomically (temp file + ``os.replace``).

Queries use the sidecar only while the store reads ``(gen, 0)`` and the file
carries the same ``gen``; the first postings or genes write after a build sets
``dirty`` and they read SQL until the next build. Off with ``CYMATIX_TAGIDX=0``.
"""
from __future__ import annotations

import glob
import os
import sqlite3
import time
from typing import Any, Dict

from .. import native
from .ddl import _create_tag_clean_gen


def tag_index_path(db_path: str) -> str:
    return f"{db_path}.tagidx"


def _install(tmp: str, out: str) -> None:
    """Move ``tmp`` to ``out``, even while a query still maps the old file.

    Windows refuses to replace or delete a mapped file but allows renaming it,
    so the old file is moved aside and deleted once nobody maps it (now, or by
    a later build).
    """
    try:
        os.replace(tmp, out)
    except PermissionError:
        aside = f"{out}.old-{os.getpid()}-{time.time_ns()}"
        os.rename(out, aside)
        try:
            os.replace(tmp, out)
        except BaseException:
            os.rename(aside, out)
            raise
    for stale in glob.glob(f"{glob.escape(out)}.old-*"):
        try:
            os.remove(stale)
        except OSError:
            pass  # still mapped; the next build retries


def build_tag_index(db_path: str, *, busy_timeout_s: float = 60.0) -> Dict[str, Any]:
    """Build (or rebuild) the tag index sidecar for the store at ``db_path``.

    Returns ``{gen, n_docs, n_tags, n_postings, n_skipped, bytes, seconds, path}``.
    Raises when the native extension lacks the builder, when the store changes
    during the build, or when the file cannot be replaced.
    """
    if not native.has("tagidx_build"):
        raise RuntimeError("cymatix_native without tagidx_build; rebuild the extension")
    db_path = os.path.abspath(db_path)
    out = tag_index_path(db_path)
    tmp = f"{out}.tmp-{os.getpid()}"
    t0 = time.perf_counter()
    conn = sqlite3.connect(db_path, timeout=busy_timeout_s)
    try:
        conn.isolation_level = None
        _create_tag_clean_gen(conn.cursor())
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("UPDATE tagidx_state SET gen = gen + 1, dirty = 0 WHERE id = 0")
            gen = int(conn.execute(
                "SELECT gen FROM tagidx_state WHERE id = 0").fetchone()[0])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    try:
        n_docs, n_tags, n_postings, n_skipped, nbytes = native.tagidx_build(db_path, tmp, gen)
        native.tagidx_release(out)
        _install(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return {
        "gen": gen, "n_docs": n_docs, "n_tags": n_tags, "n_postings": n_postings,
        "n_skipped": n_skipped, "bytes": nbytes,
        "seconds": round(time.perf_counter() - t0, 2), "path": out,
    }
