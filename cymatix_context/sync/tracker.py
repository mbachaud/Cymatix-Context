"""Tracking state for delta sync, stored in the knowledge store itself.

Three tables, created on first use:

- ``sync_tracked``: one row per tracked file — the sha256/mtime/size last
  synced, so an unchanged file costs one ``stat`` per pass. ``owned`` is 1
  once the file's genes are recorded in ``sync_gene_owner``.
- ``sync_gene_owner``: one row per (tracked file, gene id) the file's last
  ingest produced, its parent document included. gene_id is a content hash
  and ``genes.source_id`` holds one path, so identical text in two tracked
  files is one gene owned (``source_id``) by whichever was ingested last;
  this table remembers every file that holds it, so the worker never hides
  a gene another tracked file still holds.
- ``sync_lock``: a single-row lease so only one process syncs a given store
  (two lanes or a stray second server on the same DB would otherwise both
  ingest every change).

Every statement runs under the store's writer RLock and commits on the
shared connection — the same rule ``identity/registry.py`` follows.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .. import clock

_DDL = (
    "CREATE TABLE IF NOT EXISTS sync_tracked ("
    " path TEXT PRIMARY KEY,"
    " root TEXT NOT NULL,"
    " sha256 TEXT NOT NULL,"
    " mtime REAL NOT NULL,"
    " size INTEGER NOT NULL,"
    " synced_at REAL NOT NULL,"
    " owned INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS idx_sync_tracked_root ON sync_tracked(root)",
    "CREATE TABLE IF NOT EXISTS sync_gene_owner ("
    " path TEXT NOT NULL,"
    " gene_id TEXT NOT NULL,"
    " PRIMARY KEY (path, gene_id))",
    "CREATE INDEX IF NOT EXISTS idx_sync_gene_owner_gene ON sync_gene_owner(gene_id)",
    "CREATE TABLE IF NOT EXISTS sync_lock ("
    " id INTEGER PRIMARY KEY CHECK (id = 1),"
    " holder TEXT NOT NULL,"
    " heartbeat_at REAL NOT NULL)",
)


@dataclass(frozen=True)
class TrackedFile:
    sha256: str
    mtime: float
    size: int
    owned: bool = True


class SyncTracker:
    def __init__(self, genome) -> None:
        self.genome = genome
        with self._wlock():
            conn = self.genome.conn
            for stmt in _DDL:
                conn.execute(stmt)
            # Stores synced before sync_gene_owner existed: their rows get
            # owned = 0, so the worker re-ingests each such file once
            # (throttled by max_files_per_pass) to record what it holds.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sync_tracked)")}
            if "owned" not in cols:
                conn.execute(
                    "ALTER TABLE sync_tracked ADD COLUMN owned INTEGER NOT NULL DEFAULT 0")
            conn.commit()

    def _wlock(self):
        lock = getattr(self.genome, "_write_lock", None)
        return lock if lock is not None else contextlib.nullcontext()

    # ── tracked files ──────────────────────────────────────────────

    def for_root(self, root: str) -> Dict[str, TrackedFile]:
        with self._wlock():
            rows = self.genome.conn.execute(
                "SELECT path, sha256, mtime, size, owned FROM sync_tracked WHERE root = ?",
                (root,),
            ).fetchall()
        return {r[0]: TrackedFile(r[1], r[2], r[3], bool(r[4])) for r in rows}

    def root_of(self, path: str) -> Optional[str]:
        with self._wlock():
            row = self.genome.conn.execute(
                "SELECT root FROM sync_tracked WHERE path = ?", (path,)).fetchone()
        return row[0] if row else None

    def count(self) -> int:
        with self._wlock():
            return self.genome.conn.execute(
                "SELECT COUNT(*) FROM sync_tracked").fetchone()[0]

    def upsert(self, path: str, root: str, sha256: str, mtime: float, size: int) -> None:
        """Record new stat/sha for a file whose content did not change
        (its ``owned`` flag and owner rows are left as they are)."""
        with self._wlock():
            self._upsert(path, root, sha256, mtime, size)
            self.genome.conn.commit()

    def record_ingest(self, path: str, root: str, sha256: str, mtime: float,
                      size: int, gene_ids: Iterable[str]) -> None:
        """After ingesting *path*: its tracked row plus the exact set of
        genes it now holds, in one commit."""
        conn = self.genome.conn
        with self._wlock():
            self._upsert(path, root, sha256, mtime, size)
            conn.execute("DELETE FROM sync_gene_owner WHERE path = ?", (path,))
            conn.executemany(
                "INSERT OR IGNORE INTO sync_gene_owner (path, gene_id) VALUES (?, ?)",
                [(path, g) for g in set(gene_ids)],
            )
            conn.execute("UPDATE sync_tracked SET owned = 1 WHERE path = ?", (path,))
            conn.commit()

    def _upsert(self, path, root, sha256, mtime, size) -> None:
        self.genome.conn.execute(
            "INSERT INTO sync_tracked (path, root, sha256, mtime, size, synced_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET root = excluded.root, "
            "sha256 = excluded.sha256, mtime = excluded.mtime, "
            "size = excluded.size, synced_at = excluded.synced_at",
            (path, root, sha256, mtime, size, clock.now()),
        )

    def invalidate(self, path: str) -> None:
        """Make the next pass re-read and re-ingest *path*."""
        with self._wlock():
            self.genome.conn.execute(
                "UPDATE sync_tracked SET sha256 = '', mtime = -1, owned = 0 "
                "WHERE path = ?", (path,))
            self.genome.conn.commit()

    def delete(self, path: str) -> None:
        with self._wlock():
            self.genome.conn.execute("DELETE FROM sync_tracked WHERE path = ?", (path,))
            self.genome.conn.execute("DELETE FROM sync_gene_owner WHERE path = ?", (path,))
            self.genome.conn.commit()

    # ── gene ownership ─────────────────────────────────────────────

    def genes_of(self, path: str) -> Set[str]:
        with self._wlock():
            rows = self.genome.conn.execute(
                "SELECT gene_id FROM sync_gene_owner WHERE path = ?", (path,)).fetchall()
        return {r[0] for r in rows}

    def holders(self, gene_ids: Iterable[str], exclude: Iterable[str] = ()) -> Dict[str, List[str]]:
        """gene_id -> tracked paths (other than *exclude*) that hold it.
        Genes no other path holds are absent from the result."""
        skip = set(exclude)
        out: Dict[str, List[str]] = {}
        ids = list(set(gene_ids))
        with self._wlock():
            for i in range(0, len(ids), 500):
                batch = ids[i:i + 500]
                marks = ",".join("?" * len(batch))
                for gid, path in self.genome.conn.execute(
                    f"SELECT gene_id, path FROM sync_gene_owner WHERE gene_id IN ({marks})",
                    batch,
                ).fetchall():
                    if path not in skip:
                        out.setdefault(gid, []).append(path)
        return out

    # ── single-writer lease ────────────────────────────────────────

    def claim(self, holder: str, stale_after_s: float) -> Tuple[bool, Optional[str]]:
        """Take or renew the sync lease. Returns (ok, current holder)."""
        now = clock.now()
        with self._wlock():
            row = self.genome.conn.execute(
                "SELECT holder, heartbeat_at FROM sync_lock WHERE id = 1").fetchone()
            if row is not None and row[0] != holder and now - row[1] < stale_after_s:
                return False, row[0]
            self.genome.conn.execute(
                "INSERT INTO sync_lock (id, holder, heartbeat_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET holder = excluded.holder, "
                "heartbeat_at = excluded.heartbeat_at",
                (holder, now),
            )
            self.genome.conn.commit()
        return True, holder

    def release(self, holder: str) -> None:
        with self._wlock():
            self.genome.conn.execute(
                "DELETE FROM sync_lock WHERE id = 1 AND holder = ?", (holder,))
            self.genome.conn.commit()
