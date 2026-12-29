"""
Opt-in migration: build the covering indexes on ``genes``.

* ``idx_genes_id_chromatin`` (perf/tier-sql, PR #508): the tag tiers probe
  ``genes`` once per matched gene only to test ``chromatin < 2``; this answers
  it from a small hot b-tree. ~38 s and ~24.8 MB on a 947k store.
* ``idx_genes_authority`` (#552 follow-up): the authority signal's source path
  plus short promoter/epigenetics heads, so the per-query authority fetch
  skips the full JSON columns. ~106 s and ~336 MB on a 947k store.

Neither is created when a store opens. The build holds the database WRITE LOCK
(readers continue under WAL, writers wait). Query results are identical with
or without them. Indexes already present are left alone.

Idempotent and safe to re-run (``CREATE INDEX IF NOT EXISTS``; reports
``already_present`` when there is nothing to do).  Stop other writers first.

Usage:
    python scripts/migrate_genes_cover_index.py --db genomes/main/genome.db --dry-run
    python scripts/migrate_genes_cover_index.py --db genomes/main/genome.db
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Union


def _ensure_root_on_path():
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))


_ensure_root_on_path()

from cymatix_context.storage.ddl import GENES_COVER_INDEXES  # noqa: E402


def migrate(db_path: Union[str, Path], dry_run: bool = False) -> Dict[str, Any]:
    """Create the missing covering indexes on *db_path*.

    ``status``: ``created`` (at least one built) / ``already_present`` /
    ``dry_run``. ``indexes`` maps each index name to its own status and
    build time.
    """
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"knowledge store not found: {db_path}")
    report: Dict[str, Any] = {
        "tool": "scripts/migrate_genes_cover_index.py",
        "db": str(db_path),
        "index": ", ".join(name for name, _ in GENES_COVER_INDEXES),
        "dry_run": dry_run,
        "holds_write_lock": True,
        "indexes": {},
    }
    conn = sqlite3.connect(str(db_path), timeout=60)
    try:
        report["max_rowid"] = conn.execute(
            "SELECT MAX(rowid) FROM genes").fetchone()[0] or 0
        total = 0.0
        built = missing = 0
        for name, sql in GENES_COVER_INDEXES:
            present = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (name,),
            ).fetchone() is not None
            if present:
                report["indexes"][name] = {"status": "already_present", "elapsed_s": 0.0}
                continue
            missing += 1
            if dry_run:
                report["indexes"][name] = {"status": "dry_run", "elapsed_s": 0.0}
                continue
            t0 = time.perf_counter()
            conn.execute(sql)
            conn.commit()
            secs = round(time.perf_counter() - t0, 3)
            total += secs
            built += 1
            report["indexes"][name] = {"status": "created", "elapsed_s": secs}
        status = "created" if built else ("dry_run" if dry_run and missing else "already_present")
        report.update(status=status, elapsed_s=round(total, 3))
        return report
    finally:
        conn.close()


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--db", required=True, help="path to the knowledge store")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would happen, change nothing")
    args = ap.parse_args(argv)
    try:
        report = migrate(Path(args.db), dry_run=args.dry_run)
    except (FileNotFoundError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
