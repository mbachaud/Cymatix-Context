"""Background rebuild of existing native sidecars after writes.

``cymatix ingest`` rebuilds ``<db>.tagidx`` and ``<db>.tantivy`` itself. Every
other writer (POST /ingest, MCP ingest, folder sync, saved chat turns, another
process) only marks them stale. The server runs one ``SidecarRefresher`` thread
that polls the store and rebuilds once writes have gone quiet.

Between a write and the rebuild, results stay current: the tag tiers read SQL
and BM25 reads the old index plus the overlay of changed documents
(``KnowledgeStore._tantivy_source``). So the tag index is rebuilt after any
change, but the much slower BM25 build only runs when the overlay has grown.

It refreshes sidecars that exist and never creates one: whether a store has
them is the operator's choice (``build_sidecars_on_ingest``, ``--no-sidecars``)
and changes which documents are retrieved.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import struct
import threading
import time
from typing import Any, Callable, Dict, Optional

from .. import native
from . import sidecars
from .sidecars import bm25_index_path, build_all_sidecars, tag_index_path

log = logging.getLogger(__name__)

#: Rebuild BM25 once this many documents, or this share of the store, changed.
BM25_REBUILD_DOCS = 1000
BM25_REBUILD_SHARE = 0.10
#: Writes that never go quiet cannot postpone a due BM25 build past this many
#: quiet periods. (A tag index build needs a quiet store, so it just waits.)
_MAX_WAIT_PERIODS = 20
#: Idle at least this many build durations between builds (about 10% duty).
_COOLDOWN_FACTOR = 10.0
_MIN_COOLDOWN_S = 30.0
_MIN_FAILURE_COOLDOWN_S = 60.0


def _tagidx_file_gen(path: str) -> int:
    """Generation in a tag index header (``rust/cymatix-core/src/kernels/tagidx.rs``); 0 if unreadable."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
        return struct.unpack_from("<q", head, 16)[0]
    except (OSError, struct.error):
        return 0


def _bm25_gen(path: str) -> int:
    """Stamp of a BM25 index; -1 for an unstamped (legacy) one, 0 if unreadable."""
    stamp = os.path.join(path, ".cymatix_gen")
    if not os.path.isfile(stamp):
        return -1
    try:
        with open(stamp, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return 0


class SidecarRefresher:
    """Polls one store (``get_store()``, re-read each tick so a swapped store
    is followed) and rebuilds its stale sidecars."""

    def __init__(
        self,
        get_store: Callable[[], Any],
        *,
        quiet_s: float = 30.0,
        tantivy_schema: str = "v2",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._get_store = get_store
        self.quiet_s = float(quiet_s)
        self._schema = tantivy_schema
        self._clock = clock
        self._stop = threading.Event()
        self._seen: Any = None          # (path, newest log row, gen, dirty)
        self._quiet_since = 0.0
        self._due_since: Optional[float] = None
        self._not_before = float("-inf")
        self.thread = threading.Thread(
            target=self._main, name="sidecar-refresh", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Ask the thread to end. A running native build cannot be interrupted;
        it is left to finish (or die with the process) on its own files."""
        self._stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout)

    def _main(self) -> None:
        poll = min(5.0, max(0.5, self.quiet_s / 3))
        while not self._stop.wait(poll):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the loop must survive one bad tick
                log.warning("sidecar refresh tick failed", exc_info=True)

    def _need(self, path: str) -> Optional[Dict[str, Any]]:
        """Which sidecars of ``path`` are stale, and the store's change marker."""
        has_tag = os.path.isfile(tag_index_path(path)) and native.has("tagidx_build")
        bm25_dir = bm25_index_path(path)
        bm25_gen = _bm25_gen(bm25_dir) if os.path.isdir(bm25_dir) else -1
        has_bm25 = bm25_gen >= 0 and native.has("bm25_build_from_sqlite")
        if not (has_tag or has_bm25):
            return None
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            conn.execute("PRAGMA query_only = 1")
            gen, dirty = conn.execute(
                "SELECT gen, dirty FROM tagidx_state WHERE id = 0").fetchone()
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sidecar_delta").fetchone()[0]
            tag = has_tag and (dirty != 0 or _tagidx_file_gen(tag_index_path(path)) != gen)
            bm25 = False
            if has_bm25:
                tracked = conn.execute(
                    "SELECT tracked_from FROM sidecar_delta_state WHERE id = 0").fetchone()[0]
                rows = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM genes").fetchone()[0]
                limit = max(1, int(min(
                    BM25_REBUILD_DOCS, sidecars.OVERLAY_MAX_DOCS, rows * BM25_REBUILD_SHARE)))
                changed = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT DISTINCT gene_id FROM sidecar_delta "
                    "WHERE gen >= ? LIMIT ?)", (bm25_gen, limit)).fetchone()[0]
                bm25 = bm25_gen < tracked or changed >= limit
        finally:
            conn.close()
        return {"tag": tag, "bm25": bm25, "marker": (path, seq, gen, dirty)}

    def tick(self) -> Optional[Dict[str, Any]]:
        """One poll. Returns the build report when it built, else None."""
        store = self._get_store()
        path = getattr(store, "path", None)
        if (getattr(store, "read_only", False) or not native.AVAILABLE
                or not isinstance(path, str) or not os.path.isfile(path)):
            return None
        now = self._clock()
        try:
            need = self._need(path)
        except (sqlite3.Error, TypeError):
            # A store without the state tables (a shard router, an old file)
            # or a locked one: nothing to do now.
            log.debug("sidecar refresh: cannot read state of %s", path, exc_info=True)
            return None
        if need is None or not (need["tag"] or need["bm25"]):
            self._seen, self._due_since = None, None
            return None
        if need["marker"] != self._seen:
            self._seen, self._quiet_since = need["marker"], now
        if self._due_since is None:
            self._due_since = now
        if now < self._not_before:
            return None
        quiet = now - self._quiet_since >= self.quiet_s
        overdue = now - self._due_since >= _MAX_WAIT_PERIODS * self.quiet_s
        if not quiet and not (need["bm25"] and overdue):
            return None

        t0 = time.monotonic()
        report = build_all_sidecars(
            path,
            # A new BM25 build stamps a new generation, which retires the tag
            # index, so the two are rebuilt together.
            build_tagidx=os.path.isfile(tag_index_path(path)),
            build_tantivy=need["bm25"],
            num_threads=2,
            tantivy_schema=self._schema,
        )
        took = time.monotonic() - t0
        floor = _MIN_FAILURE_COOLDOWN_S if report.get("errors") else _MIN_COOLDOWN_S
        self._not_before = self._clock() + max(floor, _COOLDOWN_FACTOR * took)
        self._seen, self._due_since = None, None
        log.info("sidecar refresh: tag index=%s bm25=%s errors=%s in %.1fs (%s)",
                 bool(report.get("tagidx")), bool(report.get("tantivy")),
                 report.get("errors"), took, path)
        return report
