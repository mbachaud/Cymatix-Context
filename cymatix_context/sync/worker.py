"""The delta-sync pass.

Per root, per pass:

1. Walk the root (``include`` extensions, ``exclude`` directory names).
2. A file whose mtime and size match its tracked row is unchanged — one
   ``stat``, no read. Otherwise hash it; same sha256 = touched, not changed.
3. New or changed file: ingest it and record the genes it now holds (its
   parent doc included when it chunks into 2+) in ``sync_gene_owner``. The
   genes it held before (its owner rows, plus any live gene whose
   ``source_id`` is the file) and no longer holds are *released*.
4. Tracked files that vanished: drop all their owner rows first, then
   release every gene they held, and stop tracking them.

Releasing a gene: gene_id is a content hash and ``genes.source_id`` holds
one path, so identical text in two tracked files is ONE gene whose
``source_id`` is whichever file was ingested last. A released gene that no
other tracked file holds is tombstoned. One another tracked file still holds
stays live, and that file is re-ingested, which points ``source_id``, mtime
and the full-text row (it includes the path) back at it. A gene held only by
files that all vanished in the same pass is tombstoned.

Synced genes have no owner. A text some party owns is stored again without one
(``identity.ownership``). A party's copy ingested from a tracked path is
released with the file's own genes, but not while the file still holds its text.

Stores synced before ``sync_gene_owner`` existed have no owner rows: each
tracked file is re-ingested once (throttled by ``max_files_per_pass``) to
record them. Until a file has been, a gene it shares with another file is
not known to be shared.

Tombstones are soft (``compress_to_heterochromatin``): hot-tier retrieval
stops returning them, the rows and every foreign key that points at them
stay intact.

Guards: a root that is missing is skipped outright; a pass where more than
``max_delete_fraction`` of a root's tracked files vanished (and at least
two did) touches nothing in that root until a rescan with
``allow_mass_delete``; ``max_files_per_pass`` caps ingest work per pass.
"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional

from ..config import SyncConfig
from .tracker import SyncTracker

log = logging.getLogger("cymatix.sync")

# A lease older than this many intervals is treated as abandoned.
_LEASE_INTERVALS = 3
_MIN_LEASE_S = 60.0


@dataclass
class PassReport:
    started_at: float = field(default_factory=time.time)
    duration_s: float = 0.0
    ingested: int = 0
    unchanged: int = 0
    tombstoned: int = 0
    deleted: int = 0
    restored: int = 0
    skipped: int = 0
    errors: int = 0
    pending: int = 0
    guard_tripped: bool = False
    lock_held_by: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


def _content_type_for(path: Path) -> str:
    # Same code/text split as `cymatix ingest` (#224) so a synced file and a
    # CLI-ingested one chunk identically.
    from ..cli.cmd_ingest import _content_type_for as _cli_content_type
    return _cli_content_type(path)


def _record(event: str, n: int = 1) -> None:
    if n <= 0:
        return
    try:
        from ..telemetry.otel import sync_events_counter
        sync_events_counter().add(n, attributes={"event": event})
    except Exception:  # telemetry must never break a pass
        log.debug("sync telemetry failed", exc_info=True)


class SyncWorker:
    def __init__(self, cymatix, config: SyncConfig, holder: Optional[str] = None) -> None:
        self.cymatix = cymatix
        self.config = config
        self.holder = holder or f"{socket.gethostname()}:{os.getpid()}"
        self.roots: List[Path] = [Path(r).expanduser().resolve() for r in config.roots]
        self._include = {e.lower() for e in config.include}
        self._exclude = set(config.exclude)
        self.tracker = SyncTracker(cymatix.genome)
        self._pass_lock = threading.Lock()
        self._last: Optional[PassReport] = None
        self._guard_trips = 0
        self._missing_roots: List[str] = []
        self._budget = 0  # files this pass may still ingest
        self._unrestored: set = set()  # holders this pass could not re-ingest

    # ── public surface ─────────────────────────────────────────────

    def run_pass(self, allow_mass_delete: bool = False) -> PassReport:
        """Run one pass (serialized: a rescan waits for a running pass)."""
        with self._pass_lock:
            report = self._run_pass(allow_mass_delete)
            self._last = report
        return report

    def status(self) -> dict:
        return {
            "enabled": True,
            "roots": [str(r) for r in self.roots],
            "missing_roots": list(self._missing_roots),
            "tracked": self.tracker.count(),
            "guard_trips": self._guard_trips,
            "interval_s": self.config.interval_s,
            "holder": self.holder,
            "last_pass": self._last.to_dict() if self._last else None,
        }

    def close(self) -> None:
        try:
            self.tracker.release(self.holder)
        except Exception:
            log.warning("sync lease release failed", exc_info=True)

    # ── pass ───────────────────────────────────────────────────────

    def _run_pass(self, allow_mass_delete: bool) -> PassReport:
        report = PassReport()
        if getattr(self.cymatix.genome, "read_only", False):
            # Frozen store (or one swapped to read-only after boot).
            log.info("sync pass skipped: the store is read-only")
            return report
        t0 = time.monotonic()
        stale_after = max(_MIN_LEASE_S, _LEASE_INTERVALS * self.config.interval_s)
        ok, holder = self.tracker.claim(self.holder, stale_after)
        if not ok:
            report.lock_held_by = holder
            log.info("sync pass skipped: store is synced by %s", holder)
            return report

        self._budget = self.config.max_files_per_pass
        self._unrestored = set()
        missing: List[str] = []
        for root in self.roots:
            if not root.is_dir():
                missing.append(str(root))
                log.warning("sync root %s is missing; skipping it (nothing tombstoned)", root)
                continue
            self._sync_root(root, report, allow_mass_delete)
        self._missing_roots = missing

        report.duration_s = time.monotonic() - t0
        for event in ("ingested", "unchanged", "tombstoned", "deleted", "restored",
                      "skipped", "errors"):
            _record(event, getattr(report, event))
        if report.guard_tripped:
            _record("guard_tripped")
        if report.ingested or report.tombstoned or report.errors:
            log.info("sync pass: %s", report.to_dict())
        return report

    def _sync_root(self, root: Path, report: PassReport, allow_mass_delete: bool) -> None:
        root_key = str(root)
        tracked = self.tracker.for_root(root_key)
        seen = set()
        work = []
        for path in self._walk(root):
            key = str(path)
            try:
                st = path.stat()
            except OSError:
                continue  # raced with a delete; next pass sees it gone
            seen.add(key)
            if st.st_size > self.config.max_file_bytes:
                report.skipped += 1
                continue
            row = tracked.get(key)
            if (row is not None and row.owned
                    and row.mtime == st.st_mtime and row.size == st.st_size):
                report.unchanged += 1
                continue
            work.append((path, st, row))

        vanished = [p for p in tracked if p not in seen]
        if (not allow_mass_delete and len(vanished) >= 2
                and len(vanished) / len(tracked) > self.config.max_delete_fraction):
            report.guard_tripped = True
            self._guard_trips += 1
            log.warning(
                "sync mass-delete guard: %d of %d tracked files under %s vanished "
                "(> %.0f%%); touching nothing in this root. If the deletes are "
                "real, POST /sync/rescan with {\"allow_mass_delete\": true}.",
                len(vanished), len(tracked), root,
                self.config.max_delete_fraction * 100,
            )
            return

        gone = set(vanished)
        done: set = set()
        for path, st, row in work:
            if str(path) in done:
                continue  # already re-ingested this pass to restore a shared gene
            if self._budget <= 0:
                report.pending += 1
                continue
            try:
                data = path.read_bytes()
            except OSError:
                log.warning("sync: cannot read %s", path, exc_info=True)
                report.errors += 1
                continue
            sha = hashlib.sha256(data).hexdigest()
            if row is not None and row.owned and row.sha256 == sha:
                self.tracker.upsert(str(path), root_key, sha, st.st_mtime, st.st_size)
                report.unchanged += 1
                continue
            self._budget -= 1
            try:
                self._ingest_file(path, root_key, data, sha, st, report, gone, done)
            except Exception:
                log.warning("sync: ingest failed for %s (retried next pass)",
                            path, exc_info=True)
                report.errors += 1
                continue
            report.ingested += 1

        # Vanished files: drop every one's ownership first, so a gene held
        # only by files that all vanished this pass is hidden, and one some
        # other tracked file still holds is handed back to it.
        genome = self.cymatix.genome
        dropped: set = set()
        for key in vanished:
            dropped |= self.tracker.genes_of(key)
            dropped |= set(genome.live_gene_ids_for_source(key))
            self.tracker.delete(key)
            report.deleted += 1
        report.tombstoned += self._release(dropped, report, gone, done)

    def _ingest_file(self, path: Path, root_key: str, data: bytes, sha: str,
                     st: os.stat_result, report: PassReport, gone: set, done: set) -> None:
        """Ingest *path*'s content, record the genes it now holds, and
        release (tombstone, or hand back) the genes it no longer holds."""
        source = str(path)
        done.add(source)
        genome = self.cymatix.genome
        before = self.tracker.genes_of(source) | set(genome.live_gene_ids_for_source(source))
        text = data.decode("utf-8", errors="replace")
        new_ids = self.cymatix.ingest(text, _content_type_for(path), {"path": source}) or []
        keep = set(new_ids)
        if len(new_ids) >= 2:
            keep.add(self.cymatix._unowned_parent_doc_id(source))
        self.tracker.record_ingest(source, root_key, sha, st.st_mtime, st.st_size, keep)
        report.tombstoned += self._release(self._outdated(before - keep, keep), report, gone, done)

    def _outdated(self, gene_ids: set, keep: set) -> set:
        """``gene_ids`` minus the ones whose text the file still holds: a
        party's own copy of a chunk in ``keep``, ingested from this path."""
        if not gene_ids:
            return gene_ids
        genome = self.cymatix.genome
        with genome._write_lock:
            text = {
                g: genome.conn.execute(
                    "SELECT content_hash FROM genes WHERE gene_id = ?", (g,)).fetchone()
                for g in gene_ids | keep
            }
        current = {text[g][0] for g in keep if text[g] and text[g][0]}
        return {g for g in gene_ids if not (text[g] and text[g][0] in current)}

    def _release(self, gene_ids: set, report: PassReport, gone: set, done: set) -> int:
        """Genes no longer held by the file(s) that just changed or
        vanished: tombstone those no other tracked file holds; for the rest,
        re-ingest one holder, which restores the gene's ``source_id``, mtime
        and full-text row (the source path is part of it). A gene whose
        holders may not be read now stays live as it is. Returns the number
        tombstoned."""
        if not gene_ids:
            return 0
        held = self.tracker.holders(gene_ids, exclude=gone)
        genome = self.cymatix.genome
        tombstoned = len(genome.tombstone_genes(sorted(set(gene_ids) - set(held))))
        for gene_id in sorted(held):
            paths = set(held[gene_id])
            if paths & done - self._unrestored:
                continue  # a holder was re-ingested (or queued) this pass
            for holder in sorted(paths - done):
                if self._restore(holder, report, gone, done):
                    break
        return tombstoned

    def _in_scope(self, path: Path, root_key: Optional[str]) -> bool:
        """Whether a walk of the configured roots would yield *path*."""
        if root_key is None or Path(root_key) not in self.roots:
            return False
        try:
            folders = path.relative_to(root_key).parts[:-1]
        except ValueError:
            return False
        return path.suffix.lower() in self._include and not self._exclude.intersection(folders)

    def _restore(self, source: str, report: PassReport, gone: set, done: set) -> bool:
        """Re-ingest *source*, a tracked file that still holds a released
        gene, or queue it when the pass is out of budget. False: it could
        not be, so another holder should be tried."""
        path = Path(source)
        root_key = self.tracker.root_of(source)
        try:
            # Rows outlive a config change, so apply the walk's limits here too.
            if (not self._in_scope(path, root_key)
                    or path.stat().st_size > self.config.max_file_bytes):
                self._unrestored.add(source)
                return False
            if self._budget <= 0:
                done.add(source)
                self.tracker.invalidate(source)
                report.pending += 1
                return True
            self._budget -= 1
            st = path.stat()
            data = path.read_bytes()
            self._ingest_file(path, root_key, data, hashlib.sha256(data).hexdigest(),
                              st, report, gone, done)
        except Exception:
            # Its shared genes stay live (another file holds them); the
            # next pass re-reads the file and settles them.
            log.warning("sync: could not re-ingest %s to restore shared chunks "
                        "(retried next pass)", source, exc_info=True)
            done.add(source)
            self._unrestored.add(source)
            self.tracker.invalidate(source)
            report.errors += 1
            return False
        report.restored += 1
        return True

    def _walk(self, root: Path) -> Iterator[Path]:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in self._exclude)
            for name in sorted(filenames):
                if os.path.splitext(name)[1].lower() in self._include:
                    yield Path(dirpath) / name
