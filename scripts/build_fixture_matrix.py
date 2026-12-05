"""Build the test genomes per ``docs/benchmarks/GENOME_FIXTURE_MATRIX.md``.

Monolithic profiles (default, ``--mode blob``)
----------------------------------------------
small   4 roots — BookKeeper, CosmicTasha, two-brain-audit, MaxExpressKit
medium  6 roots — small + Education + cymatix-context (cymatix-context skips .db sidecars)
large   1 root  — F:/Projects whole tree, standard denylist
xl     13 roots — F:/Projects + 12 selected Steam/game installs (code/scripts/configs only)

Output (blob mode):
    <out-dir>/<profile>.db
    <out-dir>/manifest.json

Sharded profiles (``--mode sharded``)
-------------------------------------
Builds one shard per source root + a ``main.genome.db`` routing DB. The
matrix doc reserves ``medium-sharded`` and ``xl-sharded``; ``--mode sharded``
also accepts ``small`` and ``large`` for smoke-testing.

Output (sharded mode):
    <out-dir>-sharded/<profile>/main.genome.db
    <out-dir>-sharded/<profile>/<drive>/<mirrored-path>/<label>.genome.db
    <out-dir>-sharded/manifest.json

By default ``<out-dir> = F:/Projects/cymatix-context/genomes/bench/matrix``.

Usage
-----
    python scripts/build_fixture_matrix.py --profile small
    python scripts/build_fixture_matrix.py --profile small,medium
    python scripts/build_fixture_matrix.py --profile all
    python scripts/build_fixture_matrix.py --profile xl --out-dir F:/tmp/bench
    python scripts/build_fixture_matrix.py --profile medium --mode sharded
    python scripts/build_fixture_matrix.py --profile xl --mode sharded

Parallel modes (issue #92)
--------------------------
    --parallel              File-level mp.Pool + batched-SPLADE writer
                            (blob mode only).
    --workers N             Override worker count for --parallel
                            (0 = auto via cymatix_context.parallel.auto_workers).
    --shard-workers N       Run sharded builds with N concurrent shard
                            processes. 0 = auto from VRAM + CPU.
    --shard-file-workers N  CPU-only chunk/tag workers inside each shard
                            process. 0 = auto from CPU budget.
    --no-shard-sort         Disable largest-first shard ordering. Default
                            is enabled: pre-scan eligible bytes per shard
                            so the long pole dispatches first (issue #97).
    --batch-size N          SPLADE batch size in the writer (default 64).
    --rebuild               Delete the existing output before building.
                            Sharded mode and ``--parallel`` blob mode
                            otherwise resume into it (issue #150); the
                            sequential blob path has no resume and always
                            deletes and rebuilds, with or without the flag.

Examples:
    python scripts/build_fixture_matrix.py --profile medium --parallel
    python scripts/build_fixture_matrix.py --profile xl --parallel --workers 6
    python scripts/build_fixture_matrix.py --profile xl --mode sharded --shard-workers 2 --shard-file-workers 3

The script does not talk to the running Cymatix server -- it builds fresh
SQLite files directly. Use ``POST /admin/swap-db`` with ``mode="blob"``
or ``mode="sharded"`` (or the ``cymatix_swap_db`` MCP tool) to mount one
of the resulting files into a running server without restarting.
"""

from __future__ import annotations

import argparse
import contextlib
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
import logging
import multiprocessing as mp
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
# Also put this ``scripts/`` dir on the path so the sibling-module import of
# ``backfill_bgem3_v2`` resolves whether this file is run directly or
# imported as a module (e.g. by the test suite). See Tier-0 PR-2.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cymatix_context.tagger import CpuTagger
from cymatix_context.genome import Genome
from cymatix_context.codons import CodonChunker
from cymatix_context.sharding import corpus_shard_db, main_db_path
from cymatix_context.shard_schema import (
    init_main_db,
    open_main_db,
    register_shard,
)
from cymatix_context.retrieval.seeded_edges import (
    seed_edges,
    seed_cross_shard_edges,
)

# Tier-0 PR-2 (2026-05-16): reuse the operator backfill script's shared
# encode-and-pack loop so the fixture builder's post-build dense pass and
# ``scripts/backfill_bgem3_v2.py`` share one implementation and cannot drift.
from backfill_bgem3_v2 import backfill_dense_db

# Issue #212: crawl watchdog -- throughput-triggered escalation ladder for
# the dense ingest/backfill paths. The detector is pure (tests drive it
# with a fake feed); the CUDA helpers are guarded no-ops on CPU-only boxes.
from crawl_watchdog import (
    ACTION_DEMOTE,
    ACTION_EMPTY_CACHE,
    LOG_PREFIX as CRAWL_LOG_PREFIX,
    CrawlDetector,
    cuda_vram_fraction,
    release_cuda_cache,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("bench.matrix")


# ── SIGINT pause-then-resume (issue #151) ────────────────────────────────
#
# Module-level pause flag toggled by the SIGINT handler. The drain loop
# checks ``_PAUSE_REQUESTED`` at every batch boundary; on detection it
# raises ``_PauseRequested`` which ``_build_one_shard`` catches, writes a
# checkpoint marker to ``<profile_out_dir>/.paused-at-<shard>-<row>.json``,
# commits the partial shard, and exits cleanly. A second SIGINT short-
# circuits to ``os._exit(130)`` for the impatient-operator case.

_PAUSE_REQUESTED = False
# Set by ``main()`` so ``_build_one_shard`` can write the checkpoint marker
# to the right profile directory without plumbing the path through every
# call site. Only meaningful in the parent process; worker subprocesses
# inherit the value at fork but never set it themselves.
_PAUSE_CHECKPOINT_DIR: Optional[str] = None


class _PauseRequested(Exception):
    """Raised by the drain loop when ``_PAUSE_REQUESTED`` is set, so the
    caller (``_build_one_shard``) can commit + write a checkpoint marker
    before letting the process exit cleanly."""


def _install_sigint_handler() -> None:
    """Register a SIGINT handler that sets ``_PAUSE_REQUESTED`` on first
    Ctrl+C and ``os._exit(130)`` on the second. Idempotent — calling it
    twice replaces the previous handler with an equivalent one.
    """
    def _handler(signum, frame):
        global _PAUSE_REQUESTED
        if _PAUSE_REQUESTED:
            # Second SIGINT: operator is impatient, drop everything.
            log.warning(
                "second SIGINT received -- exiting immediately with 130"
            )
            os._exit(130)
        _PAUSE_REQUESTED = True
        log.warning(
            "pause requested, finishing current batch and exiting cleanly "
            "(send SIGINT again to force-exit)"
        )

    signal.signal(signal.SIGINT, _handler)


def _write_pause_checkpoint(shard: str, row: int) -> Optional[str]:
    """Write ``<_PAUSE_CHECKPOINT_DIR>/.paused-at-<shard>-<row>.json`` with
    a small JSON payload. Returns the path written, or None if no
    checkpoint dir was configured (e.g., called from a worker subprocess
    or before ``main()`` ran).
    """
    if not _PAUSE_CHECKPOINT_DIR:
        return None
    try:
        os.makedirs(_PAUSE_CHECKPOINT_DIR, exist_ok=True)
        path = os.path.join(
            _PAUSE_CHECKPOINT_DIR, f".paused-at-{shard}-{row}.json"
        )
        payload = {
            "shard": shard,
            "row": row,
            "paused_at": datetime.now(timezone.utc).isoformat(),
            "pid": os.getpid(),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        log.info("pause checkpoint written: %s", path)
        return path
    except Exception:
        log.warning("failed to write pause checkpoint", exc_info=True)
        return None


# ── Extension allow-list ──────────────────────────────────────────────────

TEXT_EXTS = {".txt", ".md", ".cfg", ".ini", ".conf", ".properties", ".vdf", ".acf"}
CODE_EXTS = {
    ".lua", ".py", ".cs", ".js", ".json", ".yaml", ".yml", ".toml",
    ".bat", ".sh", ".html", ".rs", ".go", ".java", ".c", ".cpp", ".h",
    ".rb", ".ts", ".tsx", ".jsx", ".sql", ".r", ".ps1",
}
INGEST_EXTS = TEXT_EXTS | CODE_EXTS


# ── Directory denylist (common across all profiles) ───────────────────────

SKIP_DIRS_COMMON = {
    # Build / cache / dependency
    "shadercache", "temp", "downloading", "depotcache", "__pycache__",
    ".git", "node_modules", "Mono", "MonoBleedingEdge", ".venv", "venv",
    "dist", "build", ".pytest_cache", "target", ".claude", ".serena",
    ".next", ".turbo", ".cache", ".ruff_cache",
    # Windows system
    "$RECYCLE.BIN", "System Volume Information", "WpSystem",
    "WUDownloadCache", "WindowsApps",
    # Cymatix-internal artifacts that should not pollute benches
    "benchmarks", "cwola_export", "logs", "training",
    "Cymatix-backup blobs", "D3D12",
}


# ── Per-profile file-extension exclusions ─────────────────────────────────

# SQLite sidecar suffixes that match by full-name pattern, not just ext.
SQLITE_SIDECAR_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm",
                           ".sqlite-wal", ".sqlite-shm")


MAX_FILE_SIZE = 200_000
MIN_FILE_SIZE = 50


def _profile_skip_dirs(profile: dict) -> set:
    """Directory denylist for one profile.

    ``SKIP_DIRS_COMMON`` protects internal-project roots from ingesting
    their own artifacts (training data, benchmark outputs, caches). For
    emitted bench corpora (e.g. the EnronQA roots) those names can be REAL
    data directories — Enron users had mail folders literally named
    'training' — so a profile may set ``skip_dirs_override`` (any set,
    including empty) to REPLACE the common list + extras entirely.
    """
    if "skip_dirs_override" in profile:
        return set(profile["skip_dirs_override"])
    return SKIP_DIRS_COMMON | profile["extra_skip_dirs"]


def _profile_min_file_bytes(profile: dict) -> int:
    """Smallest file size (bytes) one profile ingests.

    ``MIN_FILE_SIZE`` keeps stub files out of code corpora. Emitted corpora
    whose real documents are short (BEIR Quora: 44% of documents and 55% of
    gold under 50 bytes, issue #482) set ``min_file_bytes`` to lower it.
    Profiles without the key keep the 50-byte floor unchanged.
    """
    value = profile.get("min_file_bytes", MIN_FILE_SIZE)
    if type(value) is not int or value < 0:
        raise ValueError(f"min_file_bytes must be a non-negative int, got {value!r}")
    return value


def _is_sqlite_sidecar(path: str) -> bool:
    """Picklable filter for SQLite sidecars in process-pool shard tasks."""
    return any(path.lower().endswith(s) for s in SQLITE_SIDECAR_SUFFIXES)


# ── File -> gene-dict helper (shared by sequential + parallel paths) ──────

_worker_chunker = None
_worker_tagger = None

# Per-process "logged once" guard for exceptions raised by
# ``tagger.pack`` inside :func:`_chunk_and_tag_file`. Keys are
# exception class names. The first failure of each class emits a
# warning with traceback; subsequent occurrences are suppressed so a
# 500K-file run doesn't drown the operator in identical lines. The
# guard is per-process — each ``mp.Pool`` worker has its own.
#
# This exists because of the spaCy-missing bug on 2026-05-23: every
# strand of every file raised ``ModuleNotFoundError`` from
# ``tagger.pack`` and the previous ``try/except Exception: pass``
# silently dropped 100% of a corpus to zero genes with no operator
# signal.
_logged_pack_errors: set[str] = set()
_logged_file_errors: set[str] = set()


def _init_worker():
    """Per-worker init for mp.Pool -- loads tagger + chunker once."""
    global _worker_chunker, _worker_tagger
    from cymatix_context.codons import CodonChunker
    from cymatix_context.tagger import CpuTagger
    _worker_chunker = _make_chunker()
    _worker_tagger = CpuTagger()


def _chunk_and_tag_file(args: tuple[str, str]) -> list[dict]:
    """Read a single file, return list of Gene dicts.

    Runs in either the main process (sequential helper path) or in an
    ``mp.Pool`` worker (parallel path). Workers must have called
    :func:`_init_worker` first; the main process also initialises the
    module-level chunker/tagger before calling this helper.

    Returns ``model_dump()`` dicts (not Gene instances) so the mp.Pool
    can hand results back to the parent process across its IPC boundary.

    Per-strand failures from ``tagger.pack`` are non-fatal — strands
    that fail are skipped — but the first occurrence of each exception
    class is logged at WARNING level on the ``bench.matrix`` logger.
    See :data:`_logged_pack_errors` for why.
    """
    fpath, ext = args
    try:
        with open(fpath, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except Exception as exc:
        key = type(exc).__name__
        if key not in _logged_file_errors:
            _logged_file_errors.add(key)
            log.warning(
                "file read failed (%s) on %s: %s — suppressing further %s warnings in this worker",
                key, fpath, exc, key,
                exc_info=True,
            )
        return []

    ct = "code" if ext in CODE_EXTS else "text"
    strands = _worker_chunker.chunk(content, content_type=ct)
    genes: list[dict] = []
    for i, strand in enumerate(strands):
        try:
            gene = _worker_tagger.pack(
                strand.content,
                content_type=ct,
                source_id=fpath,
                sequence_index=i,
            )
            gene.is_fragment = strand.is_fragment
            genes.append(gene.model_dump())
        except Exception as exc:
            key = type(exc).__name__
            if key not in _logged_pack_errors:
                _logged_pack_errors.add(key)
                log.warning(
                    "tagger.pack failed (%s) on %s (sequence %d): %s — "
                    "suppressing further %s warnings in this worker",
                    key, fpath, i, exc, key,
                    exc_info=True,
                )
    return genes


# ── File discovery iterator (drop-in for ingest_tree's walk) ─────────────


def _estimate_eligible_bytes(
    root: str,
    skip_dirs: set[str],
    extra_filename_filters: list,
) -> tuple[int, int]:
    """Walk ``root`` and return ``(eligible_files, eligible_bytes)``.

    Counts only files that would pass the same ingestion filters as
    :func:`_iter_ingestable_files`: extension in ``INGEST_EXTS``, not
    filtered by ``extra_filename_filters``, and within
    ``MIN_FILE_SIZE..MAX_FILE_SIZE``. Used by sharded builds to order
    the shard queue largest-first so the long pole gets the longest
    head start on the worker pool (issue #97, option A.1).

    Filesystem errors on individual files are swallowed — the estimate
    is a sizing hint, not a contract; the actual ingest walks the tree
    again under the same filters and will report the truth.
    """
    if not os.path.exists(root):
        return 0, 0
    eligible_files = 0
    eligible_bytes = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in INGEST_EXTS:
                continue
            fpath = os.path.join(dirpath, fname)
            if any(f(fpath) for f in extra_filename_filters):
                continue
            try:
                size = os.path.getsize(fpath)
            except OSError:
                continue
            if size < MIN_FILE_SIZE or size > MAX_FILE_SIZE:
                continue
            eligible_files += 1
            eligible_bytes += size
    return eligible_files, eligible_bytes


def _iter_ingestable_files(
    roots: list[str],
    skip_dirs: set[str],
    extra_filename_filters: list,
    stats: dict,
    min_bytes: int = MIN_FILE_SIZE,
) -> list[tuple[str, str]]:
    """Walk ``roots`` and return [(fpath, ext)] passing all filters.

    Updates ``stats['missing_roots']`` and ``stats['skipped']`` in place.
    ``min_bytes`` is the profile's size floor (``_profile_min_file_bytes``).
    """
    files: list[tuple[str, str]] = []
    for root in roots:
        if not os.path.exists(root):
            log.warning("root %s does not exist, skipping", root)
            stats["missing_roots"].append(root)
            continue
        log.info("=== Discovering %s ===", root)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            for fname in filenames:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in INGEST_EXTS:
                    stats["skipped"] += 1
                    continue
                fpath = os.path.join(dirpath, fname)
                if any(f(fpath) for f in extra_filename_filters):
                    stats["skipped"] += 1
                    continue
                try:
                    size = os.path.getsize(fpath)
                except OSError:
                    continue
                if size < min_bytes or size > MAX_FILE_SIZE:
                    stats["skipped"] += 1
                    continue
                files.append((fpath, ext))
    return files


def _filter_to_unseen(
    files: list[tuple[str, str]], shard_db_path: str,
) -> list[tuple[str, str]]:
    """Drop files with a durable completion marker in the existing ``.db``.

    Used by ``_build_one_shard`` to make restart-after-kill cheap: re-
    walking + chunking + tagging the files an earlier partial run
    already ingested is pure waste. A gene's ``source_id`` alone is not
    enough: a pause or kill can leave only the first chunks of a file
    durable. The drain records ``bfm_completed_files`` only after every
    gene in that file succeeds, in the transaction containing its final
    chunk. Unmarked files (including legacy beds) are replayed safely via
    content-hash-idempotent upserts.

    Falls back to returning ``files`` unchanged if the shard ``.db``
    doesn't exist yet (fresh build), has no completion table, or the
    query fails for any other reason — file-level skip is a best-
    effort optimisation, not a correctness gate. (Issue #150.)
    """
    if not os.path.exists(shard_db_path):
        return files
    import sqlite3 as _sqlite3
    try:
        conn = _sqlite3.connect(
            f"file:{shard_db_path}?mode=ro", uri=True, timeout=5,
        )
    except _sqlite3.Error:
        return files
    try:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "bfm_completed_files" not in tables:
            return files
        try:
            seen = {
                r[0] for r in conn.execute(
                    "SELECT source_id FROM bfm_completed_files"
                ).fetchall()
                if r[0] is not None
            }
        except _sqlite3.Error:
            return files
    finally:
        conn.close()
    if not seen:
        return files
    filtered = [(fp, ext) for (fp, ext) in files if fp not in seen]
    log.info(
        "file-level resume: dropped %d/%d already-ingested files "
        "(shard=%s)",
        len(files) - len(filtered), len(files),
        os.path.basename(shard_db_path),
    )
    return filtered


# ── Commit batching (2026-08-26 write-amplification fix) ─────────────────


def _available_ram_mb():
    """Available physical RAM in MiB, or ``None`` when unknowable.

    psutil first; on Windows fall back to ``GlobalMemoryStatusEx``. A
    ``None`` return leaves the RAM valve inert rather than guessing.
    """
    try:
        import psutil

        return psutil.virtual_memory().available / (1024 ** 2)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(st)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return st.ullAvailPhys / (1024 ** 2)
        except Exception:
            pass
    return None


class _CommitBatcher:
    """Groups drained genes into ``genome.deferred_commits()`` scopes.

    ``batch <= 0`` (the default) is fully inert — every ``upsert_doc``
    keeps its historical commit-per-call behaviour via ``_write_unit``.
    With ``batch = K``, one durable commit covers up to K genes, so the
    dirty B-tree pages shared by consecutive inserts are written to the
    WAL once per scope instead of once per gene (measured 2026-08-24:
    806 write-ops / 2.06 MB per gene at commit-per-gene).

    Two valves close a scope early, making the flush pressure-driven
    rather than cadence-driven:

    * WAL size above ``wal_valve_mb`` (disk-backed, portable), and
    * available RAM below ``ram_floor_mb`` (psutil / win32; inert when
      neither probe works).

    Crash semantics: a scope that aborts rolls back whole — at most one
    batch of files is redone by file-level resume, which is why
    ``commit_now()`` must run before any deliberate pause raise
    (``_PauseRequested`` assumes all flushed genes are committed).
    """

    def __init__(self, genome, batch, wal_valve_mb=2048, ram_floor_mb=3072):
        self.genome = genome
        self.batch = int(batch or 0)
        self.enabled = self.batch > 0 and hasattr(genome, "deferred_commits")
        self.wal_valve_mb = wal_valve_mb
        self.ram_floor_mb = ram_floor_mb
        self.commits = 0
        self.valve_trips = 0
        self._cm = None
        self._since = 0
        path = getattr(genome, "path", None)
        self._wal = f"{path}-wal" if path and path != ":memory:" else None

    def before_flush(self):
        if self.enabled and self._cm is None:
            self._cm = self.genome.deferred_commits()
            self._cm.__enter__()

    def after_flush(self, n_genes):
        if not self.enabled or self._cm is None:
            return
        self._since += int(n_genes)
        if self._since >= self.batch or self._valve_tripped():
            self.commit_now()

    def commit_now(self):
        """Durably commit the open scope (no-op when none is open)."""
        if self._cm is None:
            return
        cm, self._cm = self._cm, None
        self._since = 0
        cm.__exit__(None, None, None)
        self.commits += 1

    def abort(self):
        """Roll back the open scope after a drain failure."""
        if self._cm is None:
            return
        cm, self._cm = self._cm, None
        self._since = 0
        exc = RuntimeError("commit batch aborted")
        try:
            cm.__exit__(RuntimeError, exc, None)
        except Exception:
            pass  # deferred_commits re-raises our sentinel; rollback already ran

    def _valve_tripped(self):
        if self._wal and self.wal_valve_mb:
            try:
                if os.path.getsize(self._wal) > self.wal_valve_mb * 1024 ** 2:
                    self.valve_trips += 1
                    log.info(
                        "commit batch: WAL valve tripped (> %d MiB) — committing "
                        "%d genes early", self.wal_valve_mb, self._since,
                    )
                    return True
            except OSError:
                pass
        if self.ram_floor_mb:
            avail = _available_ram_mb()
            if avail is not None and avail < self.ram_floor_mb:
                self.valve_trips += 1
                log.warning(
                    "commit batch: RAM valve tripped (%.0f MiB available < "
                    "%d floor) — committing %d genes early",
                    avail, self.ram_floor_mb, self._since,
                )
                return True
        return False


# ── Batched-SPLADE writer (drains gene dicts -> genome) ──────────────────


def _drain_with_batched_splade(
    gene_dict_iter,
    genome,
    stats: dict,
    batch_size: int = 64,
    crawl_detector=None,
    commit_batch: int | None = None,
) -> None:
    """Drain ``gene_dict_iter`` (yielding lists of gene dicts per file)
    into ``genome``. SPLADE encoding is batched across ``batch_size`` genes
    instead of per-gene. Stats are updated in place.

    Per-row failures during ``Gene(**gd)`` construction or
    ``genome.upsert_doc(...)`` are non-fatal but the first occurrence of
    each exception class is logged at WARNING level on the
    ``bench.matrix`` logger — the same once-per-process posture as
    :func:`_chunk_and_tag_file` (see :data:`_logged_pack_errors`). This
    prevents a systematic upsert failure (schema mismatch, disk full,
    etc.) from being hidden behind a silently-ticking ``stats["errors"]``
    counter that nobody looks at until the full-run summary lands.

    Crawl watchdog (issue #212): every flushed batch feeds
    ``crawl_detector`` (``None`` -> a :class:`crawl_watchdog.CrawlDetector`
    built from the ``CYMATIX_BFM_CRAWL_*`` env knobs) with the end-to-end
    genes/s for that batch plus the dedicated-VRAM fraction. Ladder rung 1
    releases the CUDA cache and continues; the terminal rung raises the
    existing :class:`_PauseRequested` at this (already-committed) batch
    boundary so the shard pauses cleanly and the #183 salvage +
    file-level-resume machinery restarts it with a fresh CUDA context --
    the only thing that reliably un-crawls an already-spilled WDDM
    context (2026-06-11 slack__eng-oncall incident). CPU-only boxes never
    trip: the VRAM probe returns ``None`` there.
    """
    from cymatix_context.backends import splade_backend
    from cymatix_context.schemas import Gene

    # SPLADE switch, honoured at drain time. Off unless ``CYMATIX_BFM_SPLADE=1``
    # (``_splade_build_enabled``); when off this must skip the batched
    # sparse encode entirely -- otherwise this drain loads the real SPLADE
    # model into the ``splade_backend`` process globals even when the caller
    # deliberately built a splade-dark genome (``build_profile`` passes the
    # same flag to ``Genome(splade_enabled=...)`` at construction). Read at
    # call time via the same ``_env_flag`` idiom so spawn workers inherit it
    # through the process environment. When present, a genome that was itself
    # built with SPLADE disabled (``_splade_enabled``) also forces the skip.
    splade_on = _splade_build_enabled() and getattr(
        genome, "_splade_enabled", True
    )

    if crawl_detector is None:
        crawl_detector = CrawlDetector.from_env(log_fn=log.warning, name="ingest")

    # Commit batching (default 0 = inert legacy commit-per-gene). One
    # deferred_commits() scope per ``commit_batch`` genes, with WAL-size
    # and free-RAM valves — see _CommitBatcher.
    if commit_batch is None:
        commit_batch = int(os.environ.get("CYMATIX_BFM_COMMIT_BATCH", "0") or 0)
    batcher = _CommitBatcher(
        genome,
        commit_batch,
        wal_valve_mb=int(os.environ.get("CYMATIX_BFM_WAL_VALVE_MB", "2048") or 0),
        ram_floor_mb=int(os.environ.get("CYMATIX_BFM_RAM_FLOOR_MB", "3072") or 0),
    )
    stats["commit_batch"] = batcher.batch if batcher.enabled else 0
    if batcher.enabled:
        log.info(
            "commit batching ON: %d genes/commit (wal valve %s MiB, ram floor %s MiB)",
            batcher.batch, batcher.wal_valve_mb, batcher.ram_floor_mb,
        )

    # A source becomes resumable only after all its genes have been written.
    # Keep its state alongside each buffered gene because an encode/commit
    # batch may end halfway through a file or contain several files.
    completion_conn = getattr(genome, "conn", None)
    if completion_conn is not None:
        completion_conn.execute(
            "CREATE TABLE IF NOT EXISTS bfm_completed_files "
            "(source_id TEXT PRIMARY KEY)"
        )
    buf: list = []  # (Gene, per-file completion state)
    last_feed_t = time.perf_counter()
    logged_drain_errors: set[str] = set()

    def _log_once(stage: str, exc: Exception) -> None:
        key = f"{stage}:{type(exc).__name__}"
        if key in logged_drain_errors:
            return
        logged_drain_errors.add(key)
        log.warning(
            "drain %s failed (%s): %s — suppressing further %s warnings in this drain",
            stage, type(exc).__name__, exc, key,
            exc_info=True,
        )

    def _flush(batch: list) -> None:
        if not batch:
            return
        if splade_on:
            sparses = splade_backend.encode_batch(
                [g.content[:1000] for g, _ in batch]
            )
        else:
            # SPLADE disabled: skip the batched sparse encode (do NOT touch
            # ``splade_backend`` -- keeps its process-lifetime singletons
            # unloaded) but still persist every gene so the lean/CI path
            # builds a complete, splade-dark corpus. ``splade_sparse=None``
            # is exactly a gene with no sparse expansion.
            sparses = [None] * len(batch)
        for (g, file_state), sp in zip(batch, sparses):
            try:
                genome.upsert_doc(g, apply_gate=True, splade_sparse=sp)
                stats["genes"] += 1
            except Exception as exc:
                file_state["failed"] = True
                stats["errors"] += 1
                _log_once("upsert_doc", exc)
            file_state["remaining"] -= 1
            if (completion_conn is not None and not file_state["remaining"]
                    and not file_state["failed"] and file_state["source_id"]):
                completion_conn.execute(
                    "INSERT OR IGNORE INTO bfm_completed_files VALUES (?)",
                    (file_state["source_id"],),
                )
                if not batcher.enabled:
                    # Per-gene upserts have already committed; persist the
                    # marker now too. Batched markers commit/roll back with
                    # their final gene through the enclosing batch scope.
                    completion_conn.commit()
        if stats["genes"] % 500 < batch_size and stats["genes"] > 0:
            elapsed = time.perf_counter() - stats["t0"]
            log.info(
                "[%d files, %d genes] %.1f genes/s",
                stats["files"], stats["genes"],
                stats["genes"] / max(elapsed, 0.001),
            )

    try:
        for gene_dicts in gene_dict_iter:
            if not gene_dicts:
                stats["errors"] += 1
                continue
            sources = {gd.get("source_id") for gd in gene_dicts}
            file_state = {
                "source_id": next(iter(sources)) if len(sources) == 1 else None,
                "remaining": len(gene_dicts),
                "failed": False,
            }
            for gd in gene_dicts:
                try:
                    buf.append((Gene(**gd), file_state))
                except Exception as exc:
                    file_state["failed"] = True
                    stats["errors"] += 1
                    _log_once("Gene", exc)
            stats["files"] += 1
            while len(buf) >= batch_size:
                batcher.before_flush()
                _flush(buf[:batch_size])
                batcher.after_flush(batch_size)
                del buf[:batch_size]
                # Crawl watchdog (issue #212): one observation per flushed
                # batch. dt spans producer + encode + upsert time since the
                # previous flush, i.e. true end-to-end genes/s -- the metric
                # the 2026-06-10/11 incidents were measured in.
                now = time.perf_counter()
                crawl_action = crawl_detector.feed(
                    batch_size, now - last_feed_t, cuda_vram_fraction(),
                )
                last_feed_t = now
                if crawl_action == ACTION_EMPTY_CACHE:
                    released = release_cuda_cache()
                    log.warning(
                        "%s rung 1 applied: gc.collect + torch.cuda.empty_cache "
                        "(released=%s)", CRAWL_LOG_PREFIX, released,
                    )
                elif crawl_action == ACTION_DEMOTE:
                    # Terminal rung for the ingest path: process recycle via
                    # the existing #183 pause machinery. commit_now() first —
                    # the pause contract is that every flushed gene is
                    # committed at this boundary; ``_build_one_shard`` writes
                    # the marker and the salvage + file-level-resume path
                    # picks the shard back up with a fresh CUDA context.
                    batcher.commit_now()
                    log.warning(
                        "%s recycle requested -- raising _PauseRequested at the "
                        "batch boundary (shard pauses cleanly; restart the same "
                        "command to resume with a fresh CUDA context)",
                        CRAWL_LOG_PREFIX,
                    )
                    raise _PauseRequested()
                # SIGINT batch boundary (issue #151): commit the open batch
                # scope, then raise -- the pause contract says every flushed
                # gene is committed so ``_build_one_shard`` can write the
                # pause marker and the caller can exit cleanly.
                if _PAUSE_REQUESTED:
                    batcher.commit_now()
                    raise _PauseRequested()

        if buf:
            batcher.before_flush()
            _flush(buf)
            batcher.after_flush(len(buf))
    except BaseException:
        # Roll back any open batch scope: a partially-drained batch must
        # not commit (file-level resume redoes those files instead).
        batcher.abort()
        raise
    batcher.commit_now()
    stats["batched_commits"] = batcher.commits
    stats["valve_trips"] = batcher.valve_trips


# ── Parallel mode: file-level mp.Pool + main-process writer ──────────────


def _parallel_ingest_to_genome(
    files: list[tuple[str, str]],
    genome,
    stats: dict,
    n_workers: int,
    batch_size: int = 64,
    chunksize: int = 4,
    ordered: bool = True,
) -> None:
    """Chunk+tag files in parallel via ``mp.Pool``; drain into ``genome``
    via the batched-SPLADE writer in the main process.

    Caller is responsible for opening / closing ``genome``.

    ``ordered`` (default True) drains via ``imap`` rather than
    ``imap_unordered`` so insertion order matches the sequential path.
    Chunking and tagging are pure and deterministic at v0.9.x defaults
    (``backend = "cpu"``), so the *only* thing worker parallelism changed was
    drain order — and ``gene_relations`` is order-sensitive.  Measured on a
    2,000-file ERB sample (2026-08-24): documents and content were
    byte-identical under ``imap_unordered``, but ``gene_relations`` came out
    28,767 rows vs 28,765 sequential.  Those edges are retrieval-live (co-
    activation neighbours, tie-breaking), so a bench builder must not vary
    them run to run.  Set ``ordered=False`` to restore the pre-2026-08-24
    behaviour if raw throughput ever outweighs reproducibility.
    """
    log.info(
        "parallel ingest: %d files, %d workers, batch_size=%d, ordered=%s",
        len(files), n_workers, batch_size, ordered,
    )

    with mp.Pool(n_workers, initializer=_init_worker) as pool:
        _map = pool.imap if ordered else pool.imap_unordered
        gene_dict_iter = _map(
            _chunk_and_tag_file, files, chunksize=chunksize,
        )
        _drain_with_batched_splade(
            gene_dict_iter, genome, stats, batch_size=batch_size,
        )


def _iter_chunked_file_gene_dicts(
    files: list[tuple[str, str]],
    file_workers: int,
    chunksize: int = 4,
    ordered: bool = True,
) -> Iterable[list[dict]]:
    """Yield per-file gene dict lists, optionally using shard-local CPU workers."""
    file_workers = max(1, int(file_workers or 1))
    if file_workers <= 1:
        _init_worker()
        for f in files:
            yield _chunk_and_tag_file(f)
        return

    log.info(
        "shard file ingest: %d files, %d file_workers, chunksize=%d",
        len(files), file_workers, chunksize,
    )
    with mp.Pool(file_workers, initializer=_init_worker) as pool:
        # Ordered by default for the same reason as the blob path: drain
        # order is the one thing parallelism changes, and gene_relations
        # is order-sensitive. See _parallel_ingest_to_genome.
        _map = pool.imap if ordered else pool.imap_unordered
        yield from _map(
            _chunk_and_tag_file, files, chunksize=chunksize,
        )


# ── Profile definitions ───────────────────────────────────────────────────

PROFILES: dict[str, dict] = {
    "small": {
        "label": "Focused project smoke corpus",
        "active_roots": 4,
        "roots": [
            r"F:\Projects\BookKeeper",
            r"F:\Projects\CosmicTasha",
            r"F:\Projects\two-brain-audit",
            r"F:\Projects\MaxExpressKit",
        ],
        # No extra denials beyond common.
        "extra_skip_dirs": set(),
        "extra_filename_filters": [],
    },
    "medium": {
        "label": "Broader project corpus",
        # NOTE: the published matrix doc summary says "6 active roots" — that
        # count includes Education plus cymatix-context. The 2026-05-13 doc
        # body listed only 5 paths; Education was the missing 6th. Authoritative
        # here.
        "active_roots": 6,
        "roots": [
            r"F:\Projects\BookKeeper",
            r"F:\Projects\CosmicTasha",
            r"F:\Projects\two-brain-audit",
            r"F:\Projects\MaxExpressKit",
            r"F:\Projects\Education",
            r"F:\Projects\cymatix-context",
        ],
        "extra_skip_dirs": set(),
        # Skip any .db / .sqlite sidecars under cymatix-context. The walker
        # already filters by extension; this is just an extra safety belt.
        "extra_filename_filters": [_is_sqlite_sidecar],
    },
    "large": {
        "label": "Full projects corpus",
        "active_roots": 1,
        "roots": [r"F:\Projects"],
        "extra_skip_dirs": set(),
        "extra_filename_filters": [_is_sqlite_sidecar],
    },
    "enterprise_rag_500k": {
        "label": "EnterpriseRAG-Bench subset (500K docs, full gold coverage)",
        "active_roots": 9,
        "roots": [
            r"F:\tmp\enterprise_rag_500k\sources\confluence",
            r"F:\tmp\enterprise_rag_500k\sources\fireflies",
            r"F:\tmp\enterprise_rag_500k\sources\github",
            r"F:\tmp\enterprise_rag_500k\sources\gmail",
            r"F:\tmp\enterprise_rag_500k\sources\google_drive",
            r"F:\tmp\enterprise_rag_500k\sources\hubspot",
            r"F:\tmp\enterprise_rag_500k\sources\jira",
            r"F:\tmp\enterprise_rag_500k\sources\linear",
            r"F:\tmp\enterprise_rag_500k\sources\slack",
        ],
        "extra_skip_dirs": set(),
        "extra_filename_filters": [],
    },
    "enronqa": {
        "label": "EnronQA second-bench corpus (73,772 real Enron emails, CC BY 4.0)",
        # Second-corpus lane (user-approved 2026-08-28; scouting report
        # docs/research/2026-08-28-second-corpus-scouting.md). Files emitted
        # from hf:MichaelR207/enron_qa_0922 by scripts/build_enronqa_corpus.py;
        # paired original/rephrased needle set under benchmarks/dogfood/enronqa.
        "active_roots": 1,
        "roots": [r"F:\Projects\enronqa\corpus"],
        "extra_skip_dirs": set(),
        # Emitted corpus root holds ONLY dataset emails — no internal
        # artifacts to protect against, and Enron mail folders literally
        # named 'training' are real bench data (user ruling 2026-08-29:
        # the internal-data exclusion must not drop QA-corpus files).
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    "locomo": {
        "label": "LoCoMo + LoCoMo-Plus (per-turn conversation memory + 401 cognitive cues)",
        # Semantic-portfolio lane (user-approved 2026-08-30, Sol's benchmark
        # reference doc). Files emitted from the LoCoMo-Plus repo data by
        # scripts/build_locomo_corpus.py; needle sets (1,986 LoCoMo QA +
        # 401 cognitive triggers) under benchmarks/dogfood/locomo.
        "active_roots": 1,
        "roots": [r"F:\Projects\locomo-plus\corpus"],
        "extra_skip_dirs": set(),
        # Emitted corpus root holds only dataset turns/cues — nothing
        # internal to protect (same ruling as the enronqa profiles).
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    "muloc": {
        "label": "MULocBench 45-repo Python snapshot corpus (issue -> file localization)",
        # Semantic-portfolio lane (user-approved 2026-08-30). Snapshots
        # fetched + extracted by scripts/build_mulocbench_corpus.py (one
        # pinned base_commit per repo; allowlisted text/code files only);
        # needle set (842 issues, file-level gold) under
        # benchmarks/dogfood/muloc.
        "active_roots": 1,
        "roots": [r"F:\Projects\mulocbench\corpus"],
        "extra_skip_dirs": set(),
        # Extracted snapshots are the bench data; 'test(s)'/'training'
        # directories inside them are real gold surface (same ruling as
        # the enronqa profiles).
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    "locomo_obs": {
        "label": "LoCoMo observation-enrichment variant (turns + cues + observation bridge docs)",
        # Write-time abstraction A/B vs the base "locomo" bed — emitted by
        # scripts/build_locomo_obs_variant.py; needle sets under
        # benchmarks/dogfood/locomo_obs.
        "active_roots": 1,
        "roots": [r"F:\Projects\locomo-plus\corpus_obs"],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    "financebench": {
        "label": "FinanceBench SEC-filing page corpus (368 PDFs, 150 QA, page-level gold)",
        # Semantic-portfolio lane, queued third by user ordering
        # (2026-08-31). Page texts extracted by
        # scripts/build_financebench_corpus.py; needle sets under
        # benchmarks/dogfood/financebench.
        "active_roots": 1,
        "roots": [r"F:\Projects\financebench\corpus"],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    "enronqa_padded": {
        "label": "EnronQA + raw-Enron distractor padding (~500k emails)",
        # Padded variant of "enronqa": same QA corpus (gold untouched) plus
        # the remaining raw Enron maildir dump emitted as distractors by
        # scripts/build_enron_padding.py (QA-covered paths excluded there,
        # so no email is represented under both roots by path). Parallel
        # ingest c=6 ruled acceptable by the user 2026-08-29 despite the
        # strict-gate FAIL (gene_relations -0.13%, query-inert at shipped
        # defaults — benchmarks/dogfood/receipts/ingest_equivalence_enronqa.json).
        "active_roots": 2,
        "roots": [
            r"F:\Projects\enronqa\corpus",
            r"F:\Projects\enronqa\padding",
        ],
        "extra_skip_dirs": set(),
        # Same ruling as "enronqa": emitted roots carry no internal
        # artifacts; 'training'-named Enron mail folders are real data.
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    # ── Second-wave code benches (user-approved 2026-09-04) ──────────────
    # Emitted as one file per document by scripts/build_coderag_corpus.py,
    # scripts/build_cosqa_corpus.py and scripts/build_swebench_corpus.py;
    # needle sets under benchmarks/dogfood/<profile>; gold resolved after
    # ingest by scripts/resolve_bench_needles.py. Emitted roots carry no
    # internal artifacts, so the common skip list is replaced (same ruling
    # as the enronqa/muloc profiles).
    "coderag_solutions": {
        "label": "CodeRAG-Bench programming-solutions corpus (1,128 canonical solutions; humaneval + mbpp queries)",
        "active_roots": 1,
        "roots": [r"F:\Projects\coderag\corpus_solutions"],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    "coderag_docs": {
        "label": "CodeRAG-Bench library-documentation corpus (34,003 pages; ds1000 + odex queries)",
        "active_roots": 1,
        "roots": [r"F:\Projects\coderag\corpus_docs"],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    "cosqa": {
        "label": "CoIR CosQA corpus (20,604 Python snippets; 500 web-query test needles)",
        "active_roots": 1,
        "roots": [r"F:\Projects\cosqa\corpus"],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    "swebench": {
        "label": "SWE-bench Verified 12-repo Python snapshot corpus (issue -> file localization)",
        "active_roots": 1,
        "roots": [r"F:\Projects\swebench\corpus"],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
    },
    # ── BEIR round 1 (issue #482, user-approved 2026-10-03) ─────────────
    # One .txt per document, emitted by scripts/build_beir_corpus.py into
    # F:\Projects\beir\<tag>\corpus (sha1-prefix shard dirs); needles and
    # graded gold under benchmarks/dogfood/<tag>. Same emitted-root ruling
    # as the code benches: no internal artifacts, common skip list replaced.
    # min_file_bytes 1 (user-approved 2026-10-03): BEIR documents are real
    # even when short — Quora has 44% of documents under the 50-byte floor —
    # so only empty files are dropped. Round-1 beds (scifact, nfcorpus,
    # arguana, scidocs, fiqa) were built under the 50-byte floor before this
    # key existed; their manifests carry no min_file_bytes.
    **{
        f"beir_{name}": {
            "label": f"BEIR {name} corpus (issue #482 round 1)",
            "active_roots": 1,
            "roots": [rf"F:\Projects\beir\beir_{name}\corpus"],
            "extra_skip_dirs": set(),
            "skip_dirs_override": set(),
            "extra_filename_filters": [],
            "min_file_bytes": 1,
        }
        for name in ("arguana", "nfcorpus", "scifact", "fiqa", "scidocs",
                     "trec_covid", "webis_touche2020", "quora",
                     # CQADupStack: BEIR scores each StackExchange forum as
                     # its own corpus and reports the mean over the 12.
                     *(f"cqadupstack_{forum}" for forum in (
                         "android", "english", "gaming", "gis", "mathematica",
                         "physics", "programmers", "stats", "tex", "unix",
                         "webmasters", "wordpress")))
    },
    # ── External public benches (user-approved 2026-12-04, cc-exchange
    # v013-external-bench-suite) ──────────────────────────────────────────
    # One file per document under F:\Projects\<bench>\<tag>\corpus, emitted by
    # scripts/build_bright_corpus.py, build_multihoprag_corpus.py and
    # build_musique_corpus.py; needles and gold under benchmarks/dogfood/<tag>.
    # Same emitted-root ruling as the BEIR beds (common skip list replaced,
    # min_file_bytes 1: BRIGHT passages are short, 15% under 50 bytes).
    **{
        f"bright_{domain}": {
            "label": f"BRIGHT {domain} corpus (xlangai/BRIGHT, CC-BY-4.0; one domain per bed)",
            "active_roots": 1,
            "roots": [rf"F:\Projects\bright\bright_{domain}\corpus"],
            "extra_skip_dirs": set(),
            "skip_dirs_override": set(),
            "extra_filename_filters": [],
            "min_file_bytes": 1,
        }
        for domain in ("biology", "earth_science", "economics", "psychology", "robotics",
                       "stackoverflow", "sustainable_living", "leetcode", "pony", "aops",
                       "theoremqa_questions", "theoremqa_theorems")
    },
    "multihoprag": {
        "label": "MultiHop-RAG news corpus (609 articles; yixuantt/MultiHopRAG, ODC-BY)",
        "active_roots": 1,
        "roots": [r"F:\Projects\multihoprag\corpus"],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
        "min_file_bytes": 1,
    },
    # CoIR (BEIR schema; scripts/build_coir_corpus.py -> build_beir_corpus.py,
    # corpus under F:\Projects\beir\<tag>\corpus). CodeSearchNet and its
    # code-to-code variant are one bed per language (CoIR reports the mean).
    **{
        tag: {
            "label": f"CoIR {tag[5:]} corpus (CoIR-Retrieval on Hugging Face)",
            "active_roots": 1,
            "roots": [rf"F:\Projects\beir\{tag}\corpus"],
            "extra_skip_dirs": set(),
            "skip_dirs_override": set(),
            "extra_filename_filters": [],
            "min_file_bytes": 1,
        }
        for tag in ("coir_stackoverflow_qa", "coir_apps", "coir_synthetic_text2sql",
                    "coir_codefeedback_st", "coir_codefeedback_mt", "coir_codetrans_contest",
                    "coir_codetrans_dl",
                    *(f"coir_csn_{lang}" for lang in ("go", "java", "javascript", "php", "python", "ruby")),
                    *(f"coir_csnccr_{lang}" for lang in ("go", "java", "javascript", "php", "python", "ruby")))
    },
    "musique": {
        "label": "MuSiQue answerable dev paragraph pool (bdsaglam/musique mirror, CC-BY-4.0)",
        "active_roots": 1,
        "roots": [r"F:\Projects\musique\corpus"],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
        "min_file_bytes": 1,
    },
    "xl": {
        "label": "Projects plus external Steam/game code corpus",
        "active_roots": 13,
        "roots": [
            r"F:\Projects",
            r"F:\Factorio",
            r"F:\SteamLibrary\steamapps\common\Universe Sandbox 2",
            r"F:\SteamLibrary\steamapps\common\Satisfactory Modeler",
            r"F:\SteamLibrary\steamapps\common\Dyson Sphere Program",
            r"F:\SteamLibrary\steamapps\common\Cities Skylines II",
            r"E:\SteamLibrary\steamapps\common\SpaceEngineers2",
            r"E:\SteamLibrary\steamapps\common\BeamNG.drive",
            r"D:\SteamLibrary\steamapps\common\Kerbal Space Program",
            r"D:\SteamLibrary\steamapps\common\Turing Complete",
            r"C:\Program Files (x86)\Steam\steamapps\common\The Farmer Was Replaced",
            r"C:\Program Files (x86)\Steam\steamapps\common\Stationeers",
        ],
        # Game asset / save / cache directories that may sneak through.
        "extra_skip_dirs": {
            "saves", "Saves", "SaveGame", "SaveGames",
            "screenshots", "Screenshots",
            "crashdump", "CrashDump", "Crashes",
            "PlayerData", "Recordings",
        },
        "extra_filename_filters": [_is_sqlite_sidecar],
    },
}


# ── Walk + ingest ─────────────────────────────────────────────────────────


def ingest_tree(
    root: str,
    genome: Genome,
    tagger: CpuTagger,
    chunker: CodonChunker,
    stats: dict,
    skip_dirs: set[str],
    extra_filename_filters: list,
    min_bytes: int = MIN_FILE_SIZE,
) -> None:
    """Walk ``root`` and ingest matching files, respecting ``skip_dirs``
    and the profile's ``min_bytes`` size floor."""
    if not os.path.exists(root):
        log.warning("root %s does not exist, skipping", root)
        stats["missing_roots"].append(root)
        return

    log.info("=== Ingesting %s ===", root)

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]

        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in INGEST_EXTS:
                stats["skipped"] += 1
                continue

            fpath = os.path.join(dirpath, fname)

            # Per-profile filename filters
            if any(f(fpath) for f in extra_filename_filters):
                stats["skipped"] += 1
                continue

            try:
                size = os.path.getsize(fpath)
            except OSError:
                continue

            if size < min_bytes or size > MAX_FILE_SIZE:
                stats["skipped"] += 1
                continue

            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except Exception:
                stats["errors"] += 1
                continue

            ct = "code" if ext in CODE_EXTS else "text"
            strands = chunker.chunk(content, content_type=ct)
            for i, strand in enumerate(strands):
                try:
                    gene = tagger.pack(
                        strand.content,
                        content_type=ct,
                        source_id=fpath,
                        sequence_index=i,
                    )
                    gene.is_fragment = strand.is_fragment
                    genome.upsert_gene(gene)
                    stats["genes"] += 1
                except Exception:
                    stats["errors"] += 1

            stats["files"] += 1

            if stats["genes"] % 500 == 0 and stats["genes"] > 0:
                elapsed = time.perf_counter() - stats["t0"]
                rate = stats["genes"] / max(elapsed, 0.001)
                log.info(
                    "[%d files, %d genes] %.1f genes/s | %s",
                    stats["files"], stats["genes"], rate,
                    os.path.basename(dirpath)[:60],
                )


# ── Build one profile ─────────────────────────────────────────────────────


def _env_hub_cutoff() -> int:
    """``CYMATIX_BFM_HUB_CUTOFF`` — entity auto-link posting-count cutoff
    for bench builds ([ingestion] entity_autolink_hub_cutoff semantics,
    PR #412). The builder constructs ``Genome`` directly and never loads
    cymatix.toml, so the knob must arrive via env. 0 (default) = legacy
    unbounded linking.
    """
    return int(os.environ.get("CYMATIX_BFM_HUB_CUTOFF", "0") or 0)


DEFAULT_CHUNK_CHARS = 4000


def _env_chunk_chars() -> int:
    """``CYMATIX_BFM_CHUNK_CHARS`` — max characters per chunk (strand) for
    bench builds. Env-only for the same reason as the hub cutoff; spawn
    workers inherit it. Default 4000 = the shipped CodonChunker size.
    """
    return int(os.environ.get("CYMATIX_BFM_CHUNK_CHARS", "0") or 0) or DEFAULT_CHUNK_CHARS


def _make_chunker():
    """CodonChunker at the env-selected chunk size (see _env_chunk_chars)."""
    from cymatix_context.codons import CodonChunker
    return CodonChunker(max_chars_per_strand=_env_chunk_chars())


def _env_flag(name: str, default: str = "1") -> bool:
    """Read a boolean env toggle. Truthy unless set to 0/false/no/off.

    Used for builder toggles such as ``CYMATIX_BFM_DENSE_BACKFILL`` and,
    with ``default="0"``, ``CYMATIX_BFM_SPLADE``. Read at call time (not import time) and
    inherited by spawn workers via the process environment, so a test can
    ``monkeypatch.setenv`` in the parent and have the ProcessPoolExecutor
    children honour it — monkeypatching module attributes does NOT cross
    the Windows spawn boundary.
    """
    return os.environ.get(name, default).strip().lower() not in (
        "0", "false", "no", "off",
    )


def _splade_build_enabled() -> bool:
    """SPLADE sparse encode during a bench build: OFF unless ``CYMATIX_BFM_SPLADE=1``.

    Shipped ``[ingestion] splade_enabled`` is false (since 2026-08-16) and the
    board beds are SPLADE-dark, so a build that forgot the pin used to load
    the SPLADE model, ingest ~7x slower (LoCoMo: ~10 vs ~74 genes/s) and
    write a splade_terms table its reference bed lacks.
    """
    return _env_flag("CYMATIX_BFM_SPLADE", default="0")


def _build_cover_index(db_path: str) -> dict:
    """Post-build: create the shipped genes cover index on ``db_path``.

    ``idx_genes_id_chromatin`` (storage.ddl.GENES_COVER_INDEX_SQL) is what
    the store's background autobuild creates on a writable open of a 50k+
    row store — bench builds and read-only ladders never trigger it, so
    bench beds lacked it and the tag tiers' chromatin validity join read a
    table row per candidate (ERB 5.1M-gene c580 bed, 'and'/'eng' postings:
    39.7 s -> 4.6 s once built). Index only: no row changes, so retrieval
    results are unchanged. ``CYMATIX_BFM_COVER_INDEX=0`` skips it.
    """
    if not _env_flag("CYMATIX_BFM_COVER_INDEX"):
        log.info("cover index skipped (CYMATIX_BFM_COVER_INDEX=0): %s", db_path)
        return {"cover_index": False}
    import sqlite3
    from cymatix_context.storage.ddl import GENES_COVER_INDEX_SQL
    t0 = time.perf_counter()
    con = sqlite3.connect(db_path, timeout=600)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(genes)")}
        if not {"gene_id", "chromatin"} <= cols:
            # Not a knowledge-store schema (stub/test DBs): nothing to index.
            log.warning("cover index skipped: no genes(gene_id, chromatin) in %s", db_path)
            return {"cover_index": False, "cover_index_skipped": "no genes.chromatin"}
        con.execute(GENES_COVER_INDEX_SQL)
        con.commit()
    finally:
        con.close()
    secs = round(time.perf_counter() - t0, 1)
    log.info("cover index built in %.1fs: %s", secs, db_path)
    return {"cover_index": True, "cover_index_s": secs}


def _backfill_dense(db_path: str) -> dict:
    """Post-build pass: populate ``genes.embedding_dense_v2`` on ``db_path``.

    Tier-0 PR-2 (2026-05-16). The fixture builder's per-gene write path
    (``Genome.upsert_doc`` via the batched-SPLADE writer) is deliberately
    kept lean — it does not encode dense vectors inline. Instead, once a
    profile or shard ``.db`` is fully built and closed, this runs an
    explicit BGE-M3 dense backfill over it so the bench fixtures exercise
    the real (dense-populated) retrieval pipeline rather than a
    dense-dark one.

    Delegates to :func:`backfill_bgem3_v2.backfill_dense_db` — the shared
    encode-and-pack loop also used by the standalone operator backfill
    script — so the two paths cannot drift. ``dim`` defaults to
    ``retrieval.dense_embedding_dim`` from ``cymatix.toml``.

    Call sites:
      * blob mode — at the end of :func:`build_profile`, after
        ``genome.close()``, on ``<profile>.db``.
      * sharded mode — in :func:`_build_one_shard`, after the shard's
        ``Genome`` is closed, on each per-shard ``.db``. The cross-shard
        ``main.genome.db`` routing DB holds no ``genes`` rows and is not
        backfilled.

    Returns the coverage report dict from :func:`backfill_dense_db`
    (includes ``dense_coverage`` in ``[0.0, 1.0]``). On any failure the
    error is logged and a degraded report with ``dense_coverage = 0.0``
    and an ``error`` key is returned, so a dense-encode failure surfaces
    in the manifest rather than silently producing a dense-dark fixture.
    """
    if not _env_flag("CYMATIX_BFM_DENSE_BACKFILL"):
        log.info(
            "dense backfill skipped (CYMATIX_BFM_DENSE_BACKFILL=0): %s", db_path,
        )
        return {
            "db_path": db_path,
            "dense_coverage": 0.0,
            "rows_processed": 0,
            "skipped": True,
        }
    log.info("dense backfill: %s", db_path)
    try:
        report = backfill_dense_db(db_path, log_fn=lambda msg: log.info("%s", msg))
    except Exception as exc:  # noqa: BLE001 — model load / encode failure
        log.error("dense backfill FAILED for %s: %s", db_path, exc)
        return {
            "db_path": db_path,
            "dense_coverage": 0.0,
            "rows_processed": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    log.info(
        "dense backfill done: %s coverage=%.1f%% (%d/%d genes, %d processed)",
        db_path,
        100.0 * report["dense_coverage"],
        report["populated_after"],
        report["total"],
        report["rows_processed"],
    )
    return report


def build_profile(
    name: str,
    db_path: str,
    parallel: bool = False,
    n_workers: int = 0,
    batch_size: int = 64,
    chunksize: int = 4,
    rebuild: bool = True,
) -> dict:
    """Build the profile named ``name`` into a ``.db`` at ``db_path``.

    When ``parallel=True`` use the mp.Pool + batched-SPLADE path (issue
    #92). When False (default) preserve the original sequential
    :func:`ingest_tree` behaviour byte-for-byte.

    ``rebuild=True`` (the default, and the historical behaviour) deletes any
    existing ``.db`` first. ``rebuild=False`` keeps it and drops files with
    durable completion markers via :func:`_filter_to_unseen`, i.e. the
    file-level resume the sharded path has had since issue #150.  A 500k-file
    blob build runs for many hours, so losing all of it to a kill -- or to a
    mid-flight retune -- was pure waste.

    Resume applies to the **parallel** branch only.  The sequential branch
    walks roots through :func:`ingest_tree` and never materialises a file
    list, so :func:`_filter_to_unseen` has nothing to filter: honouring
    ``rebuild=False`` there would keep the old ``.db`` and re-ingest every
    root into it -- a double-ingested bed, not a resume.  So
    ``rebuild=False`` on the sequential path falls back to the historical
    delete-and-rebuild (with a warning), which is what blob mode did for
    every invocation before 2026-08-24.
    """
    profile = PROFILES[name]

    out_dir = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(out_dir, exist_ok=True)

    # ``rebuild=False`` is only meaningful where a resume exists (parallel).
    if not rebuild and not parallel:
        if os.path.exists(db_path):
            log.warning(
                "sequential blob mode has no file-level resume "
                "(ingest_tree walks roots, there is no file list for "
                "_filter_to_unseen); rebuilding %s from scratch as before. "
                "Pass --parallel to resume into an existing .db, or "
                "--rebuild to make the delete explicit.",
                db_path,
            )
        rebuild = True

    if rebuild and os.path.exists(db_path):
        log.info("removing existing %s", db_path)
        os.remove(db_path)
        for suffix in ("-wal", "-shm"):
            sidecar = db_path + suffix
            if os.path.exists(sidecar):
                os.remove(sidecar)
    elif not rebuild and os.path.exists(db_path):
        log.info("resume: keeping existing %s", db_path)

    log.info("opening genome at %s", db_path)
    genome = Genome(
        path=db_path,
        synonym_map={},
        splade_enabled=_splade_build_enabled(),
        entity_graph=True,
        # 2026-08-30 ingest-decay receipt: off skips per-insert COVER-edge
        # formation (89.5% of writer wall time at 289k genes on
        # enronqa_padded); entity_graph rows and all documents+content
        # digests are unchanged. Default on = byte-identical to prior builds.
        entity_autolink=_env_flag("CYMATIX_BFM_ENTITY_AUTOLINK"),
        entity_autolink_hub_cutoff=_env_hub_cutoff(),
        # Lean beds: CYMATIX_BFM_PKI_WRITE=0 skips query-inert PKI rows.
        pki_write=_env_flag("CYMATIX_BFM_PKI_WRITE"),
        # Lean beds (opt-in): CYMATIX_BFM_FILE_TAGS=1 dedups tags per file.
        file_tags=_env_flag("CYMATIX_BFM_FILE_TAGS", "0"),
    )
    log.info("entity_autolink_hub_cutoff=%d (CYMATIX_BFM_HUB_CUTOFF)",
             _env_hub_cutoff())

    skip_dirs = _profile_skip_dirs(profile)
    extra_filename_filters = profile["extra_filename_filters"]
    min_bytes = _profile_min_file_bytes(profile)

    stats = {
        "profile": name,
        "label": profile["label"],
        "active_roots": profile["active_roots"],
        "roots": profile["roots"],
        "db_path": db_path,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "files": 0,
        "genes": 0,
        "skipped": 0,
        "errors": 0,
        "missing_roots": [],
        "t0": time.perf_counter(),
        "mode": "parallel" if parallel else "sequential",
        "entity_autolink": _env_flag("CYMATIX_BFM_ENTITY_AUTOLINK"),
    }
    if min_bytes != MIN_FILE_SIZE:
        # Recorded only when overridden, so default-profile manifests keep
        # their exact pre-#482 shape.
        stats["min_file_bytes"] = min_bytes
    if _env_chunk_chars() != DEFAULT_CHUNK_CHARS:
        # Bed identity: a non-default grain size makes a different bed.
        stats["chunk_chars"] = _env_chunk_chars()
    if not _env_flag("CYMATIX_BFM_PKI_WRITE"):
        stats["pki_write"] = False
    if _env_flag("CYMATIX_BFM_FILE_TAGS", "0"):
        stats["file_tags"] = True
    if os.environ.get("CYMATIX_LEAN_INDEXES", "").strip().lower() in ("1", "true", "yes", "on"):
        stats["lean_indexes"] = True

    # Bulk mode (CYMATIX_BFM_DEFER_INDEXES=1, default off): drop the deferrable
    # secondary indexes for the whole ingest and rebuild each once at the end.
    # Rows are identical to a normal build; the rebuild time is inside
    # elapsed_s. See cymatix_context/storage/bulk.py for the receipts.
    defer_stack = contextlib.ExitStack()
    if _env_flag("CYMATIX_BFM_DEFER_INDEXES", default="0"):
        from cymatix_context.storage.bulk import deferred_secondary_indexes
        stats["deferred_indexes"] = defer_stack.enter_context(
            deferred_secondary_indexes(genome))

    with defer_stack:
        if parallel:
            from cymatix_context.parallel import auto_workers
            if n_workers <= 0:
                n_workers = auto_workers()
            files = _iter_ingestable_files(
                profile["roots"], skip_dirs, extra_filename_filters, stats,
                min_bytes=min_bytes,
            )
            stats["discovered_files"] = len(files)
            # Scale-test cap (2026-08-27): keep only the first N files of the
            # deterministic discovery order, so a capped build is byte-wise a
            # PREFIX of the full build (same roots, same sort). 0 = no cap.
            max_files = int(os.environ.get("CYMATIX_BFM_MAX_FILES", "0") or 0)
            if max_files > 0:
                files = files[:max_files]
                stats["max_files_cap"] = max_files
                log.info("max-files cap: building first %d of %d discovered",
                         len(files), stats["discovered_files"])
            if not rebuild:
                files = _filter_to_unseen(files, db_path)
                stats["resumed_files_remaining"] = len(files)
            _parallel_ingest_to_genome(
                files=files,
                genome=genome,
                stats=stats,
                n_workers=n_workers,
                batch_size=batch_size,
                chunksize=chunksize,
            )
            stats["workers"] = n_workers
        else:
            tagger = CpuTagger()
            chunker = _make_chunker()
            for root in profile["roots"]:
                ingest_tree(
                    root=root,
                    genome=genome,
                    tagger=tagger,
                    chunker=chunker,
                    stats=stats,
                    skip_dirs=skip_dirs,
                    extra_filename_filters=extra_filename_filters,
                    min_bytes=min_bytes,
                )

    elapsed = time.perf_counter() - stats["t0"]
    stats["elapsed_s"] = round(elapsed, 1)
    stats["finished_at"] = datetime.now(timezone.utc).isoformat()

    genome_stats = genome.stats()
    stats["total_genes"] = genome_stats.get("total_genes", 0)
    stats["compression_ratio"] = round(genome_stats.get("compression_ratio", 0.0), 4)

    try:
        hl_row = genome.conn.execute(
            "SELECT COUNT(*) AS n FROM harmonic_links"
        ).fetchone()
        stats["harmonic_links"] = int(hl_row["n"]) if hl_row else 0
    except Exception:
        stats["harmonic_links"] = 0

    try:
        stats["bytes"] = os.path.getsize(db_path)
    except OSError:
        stats["bytes"] = -1

    log.info("=" * 60)
    log.info("DONE %s (%s) in %.1fs", name, stats["mode"], elapsed)
    log.info("  files=%d genes=%d skipped=%d errors=%d",
             stats["files"], stats["genes"], stats["skipped"], stats["errors"])
    log.info("  total_genes=%d harmonic_links=%d bytes=%d",
             stats["total_genes"], stats["harmonic_links"], stats["bytes"])
    if stats["missing_roots"]:
        log.warning("  missing roots: %s", stats["missing_roots"])

    genome.close()

    stats.update(_build_cover_index(db_path))
    try:
        stats["bytes"] = os.path.getsize(db_path)
    except OSError:
        pass

    # Tier-0 PR-2: post-build dense pass. The builder's per-gene write path
    # is lean (no inline BGE-M3 encode); populate ``embedding_dense_v2`` here
    # now that the ``.db`` is fully written and closed.
    dense_report = _backfill_dense(db_path)
    stats["dense_coverage"] = dense_report["dense_coverage"]
    stats["dense_genes_populated"] = dense_report.get("populated_after", 0)
    if dense_report.get("error"):
        stats["dense_error"] = dense_report["error"]

    # Drop perf_counter t0 before serializing
    stats.pop("t0", None)
    return stats


# ── Sharded build ─────────────────────────────────────────────────────────


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug_for_root(root: str) -> str:
    """Stable lowercase slug for a source root's last path segment."""
    base = os.path.basename(root.rstrip("/\\")) or root
    slug = _SLUG_RE.sub("-", base.lower()).strip("-")
    return slug or "root"


def _try_salvage_complete_shard(
    p: Path, label: str, root: str,
) -> Optional[dict]:
    """Return a result dict for an already-complete shard on disk, or None.

    Used by ``_build_one_shard`` to skip a rebuild when a prior run already
    produced a fully-ingested + fully-dense-backfilled shard ``.db``. A shard
    is considered complete iff (a) the file exists with no live WAL sidecar,
    (b) the ``genes`` table has rows, AND (c) every row has a populated
    ``embedding_dense_v2`` column (dense_coverage == 100%). Anything else
    falls back to a full rebuild.

    Returns the same result-dict shape that the build path constructs, so
    the parent's ``_commit_shard_result`` can register the shard idempotently
    (main.db uses ``INSERT OR REPLACE`` on both fingerprint_index and
    source_index — duplicate registrations are safe).
    """
    import sqlite3 as _sqlite3
    # WAL sidecar with non-zero size means an uncommitted transaction; treat
    # as incomplete and rebuild to avoid resurrecting partial state.
    wal_path = Path(str(p) + "-wal")
    if wal_path.exists() and wal_path.stat().st_size > 0:
        return None
    try:
        conn = _sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        conn.row_factory = _sqlite3.Row
        try:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "genes" not in tables:
                return None
            cur = conn.execute("SELECT COUNT(*) FROM genes")
            gene_count = cur.fetchone()[0]
            if gene_count == 0:
                return None
            cols = {
                r[1] for r in conn.execute(
                    "PRAGMA table_info(genes)"
                ).fetchall()
            }
            if "embedding_dense_v2" not in cols:
                return None
            populated = conn.execute(
                "SELECT COUNT(*) FROM genes "
                "WHERE embedding_dense_v2 IS NOT NULL"
            ).fetchone()[0]
            if populated != gene_count:
                return None
            fp_rows = conn.execute(
                "SELECT gene_id, source_id, repo_root, source_kind, "
                "observed_at, mtime, content_hash, volatility_class, "
                "authority_class, support_span, last_verified_at, "
                "promoter, key_values, is_fragment "
                "FROM genes"
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return None

    now = time.time()
    fp_payload = []
    si_payload = []
    for r in fp_rows:
        promoter_blob = r["promoter"]
        domains_json = None
        entities_json = None
        if promoter_blob:
            try:
                pm = json.loads(promoter_blob)
                domains_json = json.dumps(pm.get("domains") or [])
                entities_json = json.dumps(pm.get("entities") or [])
            except Exception:
                pass
        fp_payload.append((
            r["gene_id"], label, r["source_id"],
            domains_json, entities_json, r["key_values"],
            0 if r["is_fragment"] else 1, None, now,
        ))
        observed_at = r["observed_at"] if r["observed_at"] is not None else now
        last_verified_at = (
            r["last_verified_at"] if r["last_verified_at"] is not None else now
        )
        si_payload.append((
            r["gene_id"], label, r["source_id"], r["repo_root"],
            r["source_kind"], observed_at, r["mtime"], r["content_hash"],
            r["volatility_class"] or "medium",
            r["authority_class"] or "primary",
            r["support_span"], last_verified_at,
            None, now,
        ))
    try:
        byte_size = p.stat().st_size if p.is_file() else 0
    except OSError:
        byte_size = 0
    return {
        "label": label,
        "root": root,
        "shard_db_path": str(p),
        "gene_count": gene_count,
        "byte_size": byte_size,
        "elapsed_s": 0.0,
        "files": 0,
        "genes": gene_count,
        "skipped": 0,
        "errors": 0,
        "missing_roots": [],
        "fingerprint_payload": fp_payload,
        "source_index_payload": si_payload,
        "dense_coverage": 100.0,
        "dense_genes_populated": gene_count,
        "salvaged": True,
    }


# Auto-subshard defaults (issue #147). The 500K EnterpriseRAG-Bench
# attempt on 2026-05-23/24 surfaced the bottleneck: one shard per
# profile root produced an 18 GB slack ``.db`` whose dense backfill
# rate decayed from 27 g/s to 0.12 g/s once it exceeded the OS file-
# cache budget. Splitting large roots along their top-level subdirs
# (depth-2 max) keeps each subshard within the cache range so the
# backfill rate stays at its fresh value throughout. 5 GB / 100K files
# is a conservative cap matched to a 16 GB-RAM dev host; tune per
# deployment via the ``--auto-subshard-threshold-{bytes,files}`` CLI
# args or set both to ``0`` to disable the decomposition pass.
DEFAULT_AUTO_SUBSHARD_THRESHOLD_BYTES = 5_000_000_000
DEFAULT_AUTO_SUBSHARD_THRESHOLD_FILES = 100_000
_AUTO_SUBSHARD_MAX_DEPTH = 2


def _has_rootlevel_eligible_files(
    root: str, extra_filename_filters: list,
) -> bool:
    """True iff at least one file DIRECTLY at ``root`` (no subdir) passes
    the same ingestion filters as :func:`_iter_ingestable_files`.

    Used by :func:`_decompose_oversized_root` (#213) to decide whether a
    decomposed root needs a ``<root-slug>__root`` catch-all entry. A
    non-recursive scan: subdir contents are the subshards' business.
    """
    try:
        entries = os.listdir(root)
    except OSError:
        return False
    for fname in entries:
        ext = os.path.splitext(fname)[1].lower()
        if ext not in INGEST_EXTS:
            continue
        fpath = os.path.join(root, fname)
        if not os.path.isfile(fpath):
            continue
        if any(f(fpath) for f in extra_filename_filters):
            continue
        try:
            size = os.path.getsize(fpath)
        except OSError:
            continue
        if size < MIN_FILE_SIZE or size > MAX_FILE_SIZE:
            continue
        return True
    return False


def _catchall_indices(entries: list[tuple[str, str]]) -> set[int]:
    """Indices of ``(slug, path)`` entries whose path is a strict ancestor
    of another entry's path — i.e. the ``__root`` catch-alls emitted by
    :func:`_decompose_oversized_root` (#213).

    Structural (label-agnostic) so a genuine subdir that happens to slug
    to ``root`` is never misclassified: a non-decomposed subdir entry has
    no other entry's path underneath it.
    """
    norm = [os.path.normpath(p) for _slug, p in entries]
    out: set[int] = set()
    for i, pi in enumerate(norm):
        prefix = pi + os.sep
        for j, pj in enumerate(norm):
            if i != j and pj.startswith(prefix):
                out.add(i)
                break
    return out


def _rootfiles_only_skip_dirs(root: str, skip_dirs: set[str]) -> set[str]:
    """Skip-set for a ``__root`` catch-all task (#213): the shared
    ``skip_dirs`` plus every immediate subdirectory name of ``root``.

    With all level-1 dirs skipped, ``os.walk`` never descends, so the
    catch-all shard ingests exactly the root-level files and cannot
    duplicate the per-subdir shards.
    """
    try:
        subdirs = {
            entry for entry in os.listdir(root)
            if os.path.isdir(os.path.join(root, entry))
        }
    except OSError:
        subdirs = set()
    return set(skip_dirs) | subdirs


def _decompose_oversized_root(
    root: str,
    skip_dirs: set[str],
    extra_filename_filters: list,
    *,
    threshold_bytes: int = DEFAULT_AUTO_SUBSHARD_THRESHOLD_BYTES,
    threshold_files: int = DEFAULT_AUTO_SUBSHARD_THRESHOLD_FILES,
    max_depth: int = _AUTO_SUBSHARD_MAX_DEPTH,
    _depth: int = 0,
) -> list[tuple[str, str]]:
    """Return ``[(slug, path), ...]`` for ``root``, decomposing along
    top-level subdir boundaries when ``root`` exceeds either threshold.

    Returns a single-element list ``[(_slug_for_root(root), root)]`` when:
      * ``root`` is under both thresholds, or
      * ``root`` is over threshold but has no decomposable subdirs
        (flat-layout fallback), or
      * ``_depth`` has reached ``max_depth`` (recursion guard).

    When a subdir is itself oversized and has its own decomposable
    subdirs, the function recurses one level further. Labels nest with
    ``__`` (parent__child); the resulting `shards.shard_name` column
    stays flat at the main-DB level. See issue #147 for the design and
    diagnostic that motivated this.

    When the decomposed root also has eligible files DIRECTLY at its top
    level, a ``<root-slug>__root`` catch-all entry for those files is
    appended (#213) — without it they matched no sub-shard prefix and
    were silently never ingested.

    A non-existent root returns ``[]`` — caller (typically
    :func:`build_profile_sharded`) tracks the missing entry in
    ``stats["missing_roots"]`` separately, same as the pre-#147
    behaviour.

    Setting both thresholds to ``0`` disables decomposition: any
    non-zero file count will be over the threshold, but no subdirs
    means the flat-layout fallback returns a single shard. Set to a
    very large number (e.g. ``sys.maxsize``) to also disable.
    """
    if not os.path.exists(root):
        return []
    parent_slug = _slug_for_root(root)
    files, bytes_ = _estimate_eligible_bytes(
        root, skip_dirs, extra_filename_filters,
    )
    over = files >= threshold_files or bytes_ >= threshold_bytes
    if not over or _depth >= max_depth:
        return [(parent_slug, root)]
    try:
        subdirs = sorted(
            entry for entry in os.listdir(root)
            if entry not in skip_dirs
            and os.path.isdir(os.path.join(root, entry))
        )
    except OSError:
        return [(parent_slug, root)]
    parts: list[tuple[str, str]] = []
    for sub_entry in subdirs:
        sub_root = os.path.join(root, sub_entry)
        sub_parts = _decompose_oversized_root(
            sub_root,
            skip_dirs,
            extra_filename_filters,
            threshold_bytes=threshold_bytes,
            threshold_files=threshold_files,
            max_depth=max_depth,
            _depth=_depth + 1,
        )
        # Nest the subshard's slug under this root's slug so labels
        # carry the full path lineage in the main-DB shards table.
        for sub_slug, sub_path in sub_parts:
            parts.append((f"{parent_slug}__{sub_slug}", sub_path))
    # Root-level catch-all (#213): decomposing along subdirs must not
    # drop files living DIRECTLY at the root (e.g. ``slack/<epoch>-*.json``
    # with no channel subfolder — measured as 0-indexed-anywhere across
    # all 100 shards of the v2 Onyx corpus). Emit a dedicated
    # ``<root-slug>__root`` entry pointing at the root itself;
    # ``build_profile_sharded`` marks it ``rootfiles_only`` so its walk
    # skips every immediate subdir and ingests only the root-level
    # files. Omitted when nothing eligible lives at the root, keeping
    # the pre-#213 (#147) output unchanged for subdir-only roots.
    if parts and _has_rootlevel_eligible_files(root, extra_filename_filters):
        taken = {slug for slug, _path in parts}
        catchall_slug = f"{parent_slug}__root"
        n = 2
        while catchall_slug in taken:
            # A genuine subdir named ``root`` already owns
            # ``<parent>__root``; disambiguate deterministically
            # instead of clobbering its label.
            catchall_slug = f"{parent_slug}__root{n}"
            n += 1
        parts.append((catchall_slug, root))
    # Flat-layout fallback: no subdirs (or all skipped) → single shard.
    return parts or [(parent_slug, root)]


def _build_one_shard(
    label: str,
    root: str,
    shard_db_path: str,
    skip_dirs: set[str],
    extra_filename_filters: list,
    use_batched_splade: bool = True,
    batch_size: int = 64,
    file_workers: int = 1,
    file_chunksize: int = 4,
    rebuild: bool = False,
) -> dict:
    """Build a single shard ``.db`` for ``root``. Returns the shard's
    fingerprint payload + stats -- caller writes rows into main.db.

    Runs one SPLADE-owning shard process; chunk+tag may fan out to a
    shard-local CPU-only file pool before batched SPLADE upsert. Used by
    both the serial sharded build (called from the parent process) and the
    parallel shard executor (called inside subprocesses via
    :func:`_shard_worker_entry`).

    ``rebuild=True`` restores the pre-resume behaviour: any existing
    shard ``.db`` (plus its WAL/SHM sidecars) is unconditionally unlinked
    before the build starts. Default ``rebuild=False`` keeps a partial
    shard on disk so the file-level resume path (:func:`_filter_to_unseen`)
    can skip already-ingested files (issue #150).
    """
    p = Path(shard_db_path)
    if rebuild:
        # Operator opted into the legacy "nuke and rebuild" behaviour. Skip
        # the salvage/resume path entirely so a corrupt shard from a
        # previous run cannot leak into the fresh build.
        if p.exists():
            log.info("--rebuild: unlinking existing shard %s", p)
            p.unlink()
            for s in (str(p) + "-wal", str(p) + "-shm"):
                if os.path.exists(s):
                    os.remove(s)
    elif p.exists():
        # Resume support: if a prior run left a complete shard on disk
        # (genes ingested + 100% dense coverage), skip rebuild. Returning
        # early lets ``_commit_shard_result`` re-register via INSERT OR
        # REPLACE. Incomplete shards are kept on disk so file-level
        # resume can skip the files they already ingested.
        salvaged = _try_salvage_complete_shard(p, label, root)
        if salvaged is not None:
            return salvaged
        # Clear stale WAL/SHM sidecars so the new connection starts clean.
        # The .db itself is preserved -- ``_filter_to_unseen`` reads its
        # ingested ``source_id`` set to skip files an earlier partial run
        # already handled. ``Genome.upsert_doc`` is content-hash idempotent
        # so even repeat-ingested rows can't duplicate.
        for s in (str(p) + "-wal", str(p) + "-shm"):
            if os.path.exists(s):
                os.remove(s)
    p.parent.mkdir(parents=True, exist_ok=True)

    shard = Genome(
        path=str(p), synonym_map={},
        splade_enabled=_splade_build_enabled(), entity_graph=True,
        entity_autolink=_env_flag("CYMATIX_BFM_ENTITY_AUTOLINK"),
        entity_autolink_hub_cutoff=_env_hub_cutoff(),
        # Lean beds: CYMATIX_BFM_PKI_WRITE=0 skips query-inert PKI rows.
        pki_write=_env_flag("CYMATIX_BFM_PKI_WRITE"),
        file_tags=_env_flag("CYMATIX_BFM_FILE_TAGS", "0"),
    )
    s_stats = {
        "files": 0, "genes": 0, "skipped": 0, "errors": 0,
        "missing_roots": [],
        "t0": time.perf_counter(),
    }
    paused = False
    try:
        if use_batched_splade:
            files = _iter_ingestable_files(
                [root], skip_dirs, extra_filename_filters, s_stats,
            )
            # File-level resume (issue #150): if a previous partial run
            # left some files already ingested in this shard, skip them.
            # No-op for ``rebuild=True`` since the shard was unlinked above.
            if not rebuild:
                files = _filter_to_unseen(files, str(p))
            gen = _iter_chunked_file_gene_dicts(
                files, file_workers=file_workers, chunksize=file_chunksize,
            )
            try:
                _drain_with_batched_splade(
                    gen, shard, s_stats, batch_size=batch_size,
                    # Issue #212: shard-attributed crawl-watchdog logs.
                    crawl_detector=CrawlDetector.from_env(
                        log_fn=log.warning, name=label,
                    ),
                )
            except _PauseRequested:
                # SIGINT was raised at a batch boundary. The genes in
                # ``s_stats['genes']`` are already committed to the shard
                # DB (each batch flushes through ``Genome.upsert_doc``);
                # write the checkpoint marker and let the caller exit.
                paused = True
                _write_pause_checkpoint(label, s_stats["genes"])
                log.info(
                    "shard %s paused at row %d (genes committed); "
                    "restart the same command to resume",
                    label, s_stats["genes"],
                )
        else:
            tagger = CpuTagger()
            chunker = _make_chunker()
            ingest_tree(
                root=root,
                genome=shard,
                tagger=tagger,
                chunker=chunker,
                stats=s_stats,
                skip_dirs=skip_dirs,
                extra_filename_filters=extra_filename_filters,
            )

        gene_count = shard.stats().get("total_genes", 0)
        try:
            byte_size = p.stat().st_size if p.is_file() else 0
        except OSError:
            byte_size = 0
        elapsed = round(time.perf_counter() - s_stats["t0"], 1)

        # Build fingerprint + source_index payloads here (with the shard
        # still open) so the parent process can write to main.db without
        # re-opening the shard. Mirrors the column set copied by
        # ``scripts/ingest_all.py:_copy_indexes_from_shard`` so bench
        # fixtures exercise the same packet-freshness path that real
        # ingest produces (PR #113 + follow-up).
        fp_rows = shard.conn.execute(
            "SELECT gene_id, source_id, repo_root, source_kind, observed_at, "
            "mtime, content_hash, volatility_class, authority_class, "
            "support_span, last_verified_at, promoter, key_values, is_fragment "
            "FROM genes"
        ).fetchall()

        # Issue #223 fixture gap: sharded fixtures shipped ZERO harmonic_links
        # rows (seed_edges() was referenced only by tests), which left
        # ShardRouter._expand_cross_shard_coactivation permanently unreachable
        # in every sharded receipt. Seed INTRA-shard edges here while the
        # shard's Genome is still open; the parent process seeds CROSS-shard
        # edges once all shards are built (build_profile_sharded, below).
        harmonic_links_seeded = 0
        if not paused and _env_flag("CYMATIX_BFM_SEED_EDGES"):
            try:
                harmonic_links_seeded = seed_edges(
                    shard, [r["gene_id"] for r in fp_rows],
                )
                log.info(
                    "shard %s: seeded %d intra-shard harmonic_links edges",
                    label, harmonic_links_seeded,
                )
            except Exception:
                log.warning(
                    "shard %s: seed_edges failed", label, exc_info=True,
                )
                harmonic_links_seeded = 0

        now = time.time()
        fp_payload = []
        si_payload = []
        for r in fp_rows:
            promoter_blob = r["promoter"]
            domains_json = None
            entities_json = None
            if promoter_blob:
                try:
                    pm = json.loads(promoter_blob)
                    domains_json = json.dumps(pm.get("domains") or [])
                    entities_json = json.dumps(pm.get("entities") or [])
                except Exception:
                    pass
            fp_payload.append((
                r["gene_id"], label, r["source_id"],
                domains_json, entities_json, r["key_values"],
                0 if r["is_fragment"] else 1, None, now,
            ))
            # source_index row -- defaults match the table DDL so build-time
            # rows look like a real ingest's "never observed/verified yet"
            # state. ``observed_at`` / ``last_verified_at`` fall back to
            # build time so freshness logic has a non-NULL timestamp to
            # reason about; volatility_class / authority_class default
            # to ``medium`` / ``primary`` per the column defaults.
            observed_at = r["observed_at"] if r["observed_at"] is not None else now
            last_verified_at = (
                r["last_verified_at"]
                if r["last_verified_at"] is not None
                else now
            )
            si_payload.append((
                r["gene_id"], label, r["source_id"], r["repo_root"],
                r["source_kind"], observed_at, r["mtime"], r["content_hash"],
                r["volatility_class"] or "medium",
                r["authority_class"] or "primary",
                r["support_span"], last_verified_at,
                None,  # invalidated_at
                now,   # updated_at
            ))

        result = {
            "label": label,
            "root": root,
            "shard_db_path": str(p),
            "gene_count": gene_count,
            "byte_size": byte_size,
            "elapsed_s": elapsed,
            "files": s_stats["files"],
            "genes": s_stats["genes"],
            "skipped": s_stats["skipped"],
            "errors": s_stats["errors"],
            "missing_roots": s_stats["missing_roots"],
            "fingerprint_payload": fp_payload,
            "source_index_payload": si_payload,
            "paused": paused,
            "harmonic_links_seeded": harmonic_links_seeded,
        }
    finally:
        shard.close()

    # Skip the expensive dense backfill if the shard was paused mid-ingest
    # -- a partial shard will be rebuilt-and-resumed on the next run, and
    # the next run's ``_backfill_dense`` covers the final set in one pass.
    if paused:
        result["dense_coverage"] = 0.0
        result["dense_genes_populated"] = 0
        return result

    # Tier-0 PR-2: post-build dense pass on this per-shard ``.db`` — run
    # only after the shard's ``Genome`` has been closed above. The
    # cross-shard ``main.genome.db`` routing DB is NOT backfilled here: it
    # carries no ``genes`` rows (only fingerprint_index / source_index), so
    # per-shard dense recall reads each shard's own ``embedding_dense_v2``.
    result.update(_build_cover_index(str(p)))
    dense_report = _backfill_dense(str(p))
    result["dense_coverage"] = dense_report["dense_coverage"]
    result["dense_genes_populated"] = dense_report.get("populated_after", 0)
    if dense_report.get("error"):
        result["dense_error"] = dense_report["error"]
    return result


def _shard_worker_entry(task: dict) -> dict:
    """``mp.Pool`` entry point -- accepts a task dict, returns shard result."""
    return _build_one_shard(
        label=task["label"],
        root=task["root"],
        shard_db_path=task["shard_db_path"],
        skip_dirs=task["skip_dirs"],
        extra_filename_filters=task["extra_filename_filters"],
        use_batched_splade=True,
        batch_size=task.get("batch_size", 64),
        file_workers=task.get("shard_file_workers", 1),
        file_chunksize=task.get("shard_file_chunksize", 4),
        rebuild=task.get("rebuild", False),
    )


def _assert_shard_coverage(
    roots: list[str],
    tasks: list[dict],
    skip_dirs: set[str],
    extra_filename_filters: list,
) -> None:
    """Builder coverage assertion (#213): every eligible file under the
    profile roots must fall under at least one task's root prefix.

    The slack-root gap shipped silently — 4/84 never-surfaced golds were
    files no shard ever ingested. This turns the fall-through into a
    build error: on violation, log ERROR with the orphan list and raise
    ``RuntimeError``. Set ``CYMATIX_BFM_COVERAGE_CHECK=0`` to skip on huge
    corpora (default ON).

    Cost: ONE walk of the roots (same pruning + eligibility filters as
    ingest) with a per-directory coverage cache — a directory's verdict
    is shared by all files in it, so the inner prefix loop runs once per
    directory, not once per file, and per-file ``stat`` eligibility only
    runs inside uncovered directories. No re-walk per task.

    A ``rootfiles_only`` task (the ``__root`` catch-all) covers only the
    files directly at its root: counting its whole subtree as covered
    would let a dropped-subdir bug slide through unnoticed.
    """
    if not _env_flag("CYMATIX_BFM_COVERAGE_CHECK"):
        log.info(
            "shard coverage check skipped (CYMATIX_BFM_COVERAGE_CHECK=0)",
        )
        return
    prefixes = [
        (os.path.normpath(t["root"]), bool(t.get("rootfiles_only")))
        for t in tasks
    ]
    orphans: list[str] = []
    dir_covered: dict[str, bool] = {}
    for root in roots:
        if not os.path.exists(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            dpath = os.path.normpath(dirpath)
            covered = dir_covered.get(dpath)
            if covered is None:
                covered = False
                for troot, rootfiles_only in prefixes:
                    if rootfiles_only:
                        if dpath == troot:
                            covered = True
                            break
                    elif dpath == troot or dpath.startswith(troot + os.sep):
                        covered = True
                        break
                dir_covered[dpath] = covered
            if covered:
                continue
            for fname in filenames:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in INGEST_EXTS:
                    continue
                fpath = os.path.join(dirpath, fname)
                if any(f(fpath) for f in extra_filename_filters):
                    continue
                try:
                    size = os.path.getsize(fpath)
                except OSError:
                    continue
                if size < MIN_FILE_SIZE or size > MAX_FILE_SIZE:
                    continue
                orphans.append(fpath)
    if orphans:
        preview = orphans[:20]
        log.error(
            "shard coverage gap (#213): %d eligible file(s) under the "
            "profile roots map to no shard task and would be silently "
            "skipped — first %d: %s",
            len(orphans), len(preview), preview,
        )
        raise RuntimeError(
            f"shard coverage gap (#213): {len(orphans)} eligible file(s) "
            f"map to no shard task; first orphans: {preview}"
        )


def build_profile_sharded(
    name: str,
    profile_out_dir: str,
    shard_category: str = "reference",
    shard_workers: int = 1,
    shard_file_workers: int = 0,
    batch_size: int = 64,
    sort_largest_first: bool = True,
    rebuild: bool = False,
    auto_subshard_threshold_bytes: int = DEFAULT_AUTO_SUBSHARD_THRESHOLD_BYTES,
    auto_subshard_threshold_files: int = DEFAULT_AUTO_SUBSHARD_THRESHOLD_FILES,
) -> dict:
    """Build the profile as a sharded layout under ``profile_out_dir``.

    When ``shard_workers > 1`` the per-shard builds run in a process
    executor; main.db writes happen in the parent process after each shard
    returns, serialized through SQLite's ``busy_timeout``. Each shard may
    also run ``shard_file_workers`` CPU-only workers for chunk+tag prep;
    ``0`` auto-sizes from the CPU budget.

    When ``sort_largest_first`` is True (default), shards are pre-scanned
    for eligible-byte count and submitted to the worker pool from
    largest to smallest. On uneven workloads (#97) this gives the long
    pole the longest head start: e.g., XL's ``F:/Projects`` (~60% of
    eligible bytes) dispatches first instead of waiting for 11 small
    shards to drain. The pre-scan is a quick metadata walk, dwarfed by
    the actual ingest cost.

    Auto-subshard (issue #147): each profile root is passed through
    :func:`_decompose_oversized_root`, which splits a root along its
    top-level subdirectories when the root exceeds either threshold.
    Default thresholds are 5 GB / 100K files. A root under both
    thresholds becomes one shard as before; an oversized root with no
    decomposable subdirs falls back to single-shard (flat-layout
    fallback). The shard label nests under ``__`` so the slack root
    decomposes into e.g. ``slack__aditya_rao``, ``slack__eng_sre`` in
    the main-DB ``shards`` table. Files living directly at a decomposed
    root get a dedicated ``<root-slug>__root`` catch-all shard (#213),
    and a post-construction coverage assertion verifies every eligible
    file falls under some task's root (``CYMATIX_BFM_COVERAGE_CHECK=0``
    to skip).
    """
    profile = PROFILES[name]
    # Shard workers check the size floor in their own walks against the
    # module constant; refuse an override instead of silently ignoring it.
    if _profile_min_file_bytes(profile) != MIN_FILE_SIZE:
        raise ValueError(
            f"profile {name!r} sets min_file_bytes; sharded mode does not "
            "support a per-profile size floor — build it with --mode blob")
    if shard_file_workers <= 0:
        from cymatix_context.parallel import auto_shard_file_workers
        shard_file_workers = auto_shard_file_workers(shard_workers)
    else:
        shard_file_workers = max(1, int(shard_file_workers))
    os.makedirs(profile_out_dir, exist_ok=True)

    main_path = main_db_path(profile_out_dir)
    # Wipe the routing DB only when the operator opted into ``--rebuild``.
    # Preserving it on resume keeps the ``shards`` / ``fingerprint_index`` /
    # ``source_index`` registrations from prior runs so the orchestrator
    # can decide which shards to skip without re-querying each one. The
    # per-shard ``_try_salvage_complete_shard`` path then re-registers
    # via INSERT OR REPLACE, so re-running a completed shard is idempotent
    # even if main.db was preserved.
    if rebuild and main_path.exists():
        log.info("--rebuild: removing existing %s", main_path)
        main_path.unlink()
        for sidecar in (str(main_path) + "-wal", str(main_path) + "-shm"):
            if os.path.exists(sidecar):
                os.remove(sidecar)
    main_conn = open_main_db(str(main_path))
    init_main_db(main_conn)
    try:
        main_conn.execute("PRAGMA busy_timeout = 30000")
    except Exception:
        log.debug("busy_timeout pragma failed", exc_info=True)
    log.info(
        "sharded main.db at %s (shard_workers=%d, shard_file_workers=%d)",
        main_path, shard_workers, shard_file_workers,
    )

    skip_dirs = _profile_skip_dirs(profile)
    extra_filename_filters = profile["extra_filename_filters"]

    totals = {
        "profile": name,
        "label": profile["label"],
        "active_roots": profile["active_roots"],
        "roots": profile["roots"],
        "out_dir": profile_out_dir,
        "main_db": str(main_path),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "files": 0,
        "genes": 0,
        "skipped": 0,
        "errors": 0,
        "missing_roots": [],
        "shards": [],
        "shard_workers": shard_workers,
        "shard_file_workers": shard_file_workers,
        "harmonic_links_intra_shard": 0,
        "harmonic_links_cross_shard": 0,
        "t0": time.perf_counter(),
    }

    # Build the task list (filter out missing roots up front). Each
    # profile root is passed through ``_decompose_oversized_root`` so
    # oversized roots become a list of subshard tasks (issue #147).
    tasks: list[dict] = []
    decomposed_count = 0
    for root in profile["roots"]:
        if not os.path.exists(root):
            log.warning("root %s does not exist, skipping", root)
            totals["missing_roots"].append(root)
            continue
        sub_entries = _decompose_oversized_root(
            root, skip_dirs, extra_filename_filters,
            threshold_bytes=auto_subshard_threshold_bytes,
            threshold_files=auto_subshard_threshold_files,
        )
        if len(sub_entries) > 1:
            decomposed_count += 1
            log.info(
                "auto-subshard: root %s exceeded thresholds "
                "(bytes>=%d or files>=%d), decomposed into %d subshards",
                root, auto_subshard_threshold_bytes,
                auto_subshard_threshold_files, len(sub_entries),
            )
        catchall_idx = _catchall_indices(sub_entries)
        for i, (label, sub_root) in enumerate(sub_entries):
            shard_db = corpus_shard_db(sub_root, label, profile_out_dir)
            task = {
                "label": label,
                "root": sub_root,
                "shard_db_path": str(shard_db),
                "skip_dirs": skip_dirs,
                "extra_filename_filters": extra_filename_filters,
                "batch_size": batch_size,
                "shard_file_workers": shard_file_workers,
                "shard_file_chunksize": 4,
                "rebuild": rebuild,
            }
            if i in catchall_idx:
                # Root-level catch-all (#213): this shard owns only the
                # files living directly at its root — every immediate
                # subdir already has (or contains) its own shard task,
                # so the walk skips them all.
                task["rootfiles_only"] = True
                task["skip_dirs"] = _rootfiles_only_skip_dirs(
                    sub_root, skip_dirs,
                )
            tasks.append(task)
    if decomposed_count:
        log.info(
            "auto-subshard: decomposed %d of %d profile roots into %d total shards",
            decomposed_count, len(profile["roots"]), len(tasks),
        )

    # Builder coverage assertion (#213): every eligible file under the
    # profile roots must fall under some task's root, or the build dies
    # here instead of shipping a fixture with 0-indexed-anywhere docs.
    try:
        _assert_shard_coverage(
            profile["roots"], tasks, skip_dirs, extra_filename_filters,
        )
    except Exception:
        main_conn.close()
        raise

    # Pre-ingest sizing — order shards largest-first so the long pole
    # gets the longest head start on the worker pool (issue #97 A.1).
    # When ``shard_workers <= 1`` the order doesn't affect wall-clock,
    # but we still record the estimate in the manifest for diagnostics.
    if sort_largest_first and tasks:
        sizing_t0 = time.perf_counter()
        for task in tasks:
            # Per-task skip set (#213): a ``__root`` catch-all walks only
            # its root-level files, so size it the same way.
            files, bytes_ = _estimate_eligible_bytes(
                task["root"], task["skip_dirs"],
                task["extra_filename_filters"],
            )
            task["eligible_files"] = files
            task["eligible_bytes"] = bytes_
        tasks.sort(key=lambda t: t["eligible_bytes"], reverse=True)
        sizing_elapsed = time.perf_counter() - sizing_t0
        log.info(
            "pre-ingest sizing complete in %.1fs — shard order:", sizing_elapsed,
        )
        for task in tasks:
            log.info(
                "  %s: %d eligible files, %.1f MB",
                task["label"], task["eligible_files"],
                task["eligible_bytes"] / 1_048_576,
            )
        totals["sizing_elapsed_s"] = round(sizing_elapsed, 1)
        totals["sort_largest_first"] = True
    else:
        totals["sort_largest_first"] = False

    # Per-shard execution -- serial or pool.
    def _commit_shard_result(res: dict) -> None:
        register_shard(
            main_conn,
            shard_name=res["label"],
            category=shard_category,
            path=res["shard_db_path"],
            gene_count=res["gene_count"],
            byte_size=res["byte_size"],
        )
        if res["fingerprint_payload"]:
            main_conn.executemany(
                "INSERT OR REPLACE INTO fingerprint_index "
                "(gene_id, shard_name, source_id, domains, entities, "
                "key_values, is_parent, sequence_idx, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                res["fingerprint_payload"],
            )
        si_payload = res.get("source_index_payload") or []
        if si_payload:
            # Mirror ``ingest_all._copy_indexes_from_shard`` so bench fixtures
            # exercise the same packet-freshness path as real ingest. Without
            # this the table is empty and ``context_packet._lookup_source_row``
            # returns None for every gene_id (PR #113).
            main_conn.executemany(
                "INSERT OR REPLACE INTO source_index "
                "(gene_id, shard_name, source_id, repo_root, source_kind, "
                "observed_at, mtime, content_hash, volatility_class, "
                "authority_class, support_span, last_verified_at, "
                "invalidated_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                si_payload,
            )
        main_conn.commit()
        log.info(
            "  %s: %d genes, %d fingerprint rows, %d source rows, %.1f MB (%.1fs)",
            res["label"], res["gene_count"],
            len(res["fingerprint_payload"]),
            len(si_payload),
            res["byte_size"] / 1_048_576, res["elapsed_s"],
        )
        shard_entry = {
            "name": res["label"],
            "root": res["root"],
            "path": res["shard_db_path"],
            "genes": res["gene_count"],
            "fingerprint_rows": len(res["fingerprint_payload"]),
            "source_index_rows": len(si_payload),
            "bytes": res["byte_size"],
            "elapsed_s": res["elapsed_s"],
            # Tier-0 PR-2: per-shard dense coverage from the post-build
            # backfill that ran inside ``_build_one_shard``.
            "dense_coverage": res.get("dense_coverage", 0.0),
            "dense_genes_populated": res.get("dense_genes_populated", 0),
        }
        if res.get("dense_error"):
            shard_entry["dense_error"] = res["dense_error"]
        shard_entry["harmonic_links_seeded"] = res.get("harmonic_links_seeded", 0)
        totals["shards"].append(shard_entry)
        for k in ("files", "genes", "skipped", "errors"):
            totals[k] += res[k]
        totals["missing_roots"].extend(res["missing_roots"])
        totals["harmonic_links_intra_shard"] += res.get("harmonic_links_seeded", 0)

    paused_mid_run = False
    if shard_workers <= 1:
        for task in tasks:
            log.info(
                "=== Shard %s @ %s -> %s ===",
                task["label"], task["root"], task["shard_db_path"],
            )
            res = _shard_worker_entry(task)
            _commit_shard_result(res)
            if res.get("paused") or _PAUSE_REQUESTED:
                paused_mid_run = True
                log.warning(
                    "pause acknowledged after shard %s -- skipping "
                    "remaining shards", task["label"],
                )
                break
    else:
        log.info(
            "dispatching %d shards across %d workers (%d file_workers each)",
            len(tasks), shard_workers, shard_file_workers,
        )
        with ProcessPoolExecutor(max_workers=shard_workers) as pool:
            futures = [pool.submit(_shard_worker_entry, task) for task in tasks]
            for fut in as_completed(futures):
                res = fut.result()
                _commit_shard_result(res)
                if res.get("paused"):
                    paused_mid_run = True
    totals["paused"] = paused_mid_run

    # Issue #223 fixture gap, cross-shard half: intra-shard seeding happens
    # per-shard inside _build_one_shard (above); CROSS-shard edges need
    # visibility across every shard's genes table at once, so that pass
    # runs here, once, after all shards are built and committed. Reopens
    # each shard .db directly (the per-shard Genome instances were already
    # closed inside _build_one_shard) -- skipped entirely on a paused
    # (partial) run since the shard set isn't final yet.
    if not paused_mid_run and _env_flag("CYMATIX_BFM_SEED_EDGES") and totals["shards"]:
        import sqlite3 as _sqlite3
        shard_conns: dict = {}
        try:
            for shard_entry in totals["shards"]:
                shard_conns[shard_entry["name"]] = _sqlite3.connect(
                    shard_entry["path"]
                )
            totals["harmonic_links_cross_shard"] = seed_cross_shard_edges(
                shard_conns
            )
            log.info(
                "seeded %d cross-shard harmonic_links edges across %d shards",
                totals["harmonic_links_cross_shard"], len(shard_conns),
            )
        except Exception:
            log.warning("seed_cross_shard_edges failed", exc_info=True)
        finally:
            for conn in shard_conns.values():
                try:
                    conn.close()
                except Exception:
                    log.debug("shard conn close failed post-seed", exc_info=True)

    elapsed = time.perf_counter() - totals["t0"]
    totals["elapsed_s"] = round(elapsed, 1)
    totals["finished_at"] = datetime.now(timezone.utc).isoformat()

    # Checkpoint + close before sizing so WAL contents land in the main file.
    try:
        main_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception:
        log.debug("wal_checkpoint on main.db failed", exc_info=True)
    main_conn.close()

    try:
        totals["main_db_bytes"] = os.path.getsize(main_path)
    except OSError:
        totals["main_db_bytes"] = -1

    total_shard_bytes = sum(s["bytes"] for s in totals["shards"])
    totals["total_bytes"] = total_shard_bytes + max(totals["main_db_bytes"], 0)
    totals["total_genes"] = sum(s["genes"] for s in totals["shards"])
    totals["shard_count"] = len(totals["shards"])

    # Tier-0 PR-2: profile-level dense coverage = populated genes across all
    # per-shard ``.db`` files / total genes across all shards. The cross-shard
    # ``main.genome.db`` carries no ``genes`` rows and is excluded by
    # construction (it is never passed to ``_backfill_dense``).
    dense_populated = sum(
        s.get("dense_genes_populated", 0) for s in totals["shards"]
    )
    totals["dense_genes_populated"] = dense_populated
    totals["dense_coverage"] = (
        dense_populated / totals["total_genes"]
        if totals["total_genes"] else 0.0
    )

    log.info("=" * 60)
    log.info("DONE %s-sharded in %.1fs", name, elapsed)
    log.info(
        "  shards=%d genes=%d bytes=%d (main_db=%d) dense_coverage=%.1f%%",
        totals["shard_count"], totals["total_genes"],
        totals["total_bytes"], totals["main_db_bytes"],
        100.0 * totals["dense_coverage"],
    )
    if totals["missing_roots"]:
        log.warning("  missing roots: %s", totals["missing_roots"])

    totals.pop("t0", None)
    return totals


# ── Manifest IO ───────────────────────────────────────────────────────────


def update_manifest(out_dir: str, profile_stats: dict, mode: str) -> None:
    """Merge ``profile_stats`` into ``<out_dir>/manifest.json`` under ``mode``."""
    manifest_path = os.path.join(out_dir, "manifest.json")

    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    else:
        manifest = {
            "bench": "fixture_matrix",
            "spec": "docs/benchmarks/GENOME_FIXTURE_MATRIX.md",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "targets": {},
        }

    # Preserve legacy flat layout (mode="blob" historically) while letting
    # sharded entries live under <profile>-sharded keys for clarity.
    key = profile_stats["profile"] if mode == "blob" else f"{profile_stats['profile']}-sharded"
    # Tagger output version is part of bed identity (tags are in the
    # bed-content digest): cross-bed comparisons require matching values.
    # Beds whose manifests predate this field are tagger_version=1.
    from cymatix_context.tagger import TAGGER_VERSION
    manifest["targets"][key] = {
        "mode": mode, "tagger_version": TAGGER_VERSION, **profile_stats,
    }
    manifest["updated_at"] = datetime.now(timezone.utc).isoformat()

    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    log.info("manifest updated: %s (key=%s)", manifest_path, key)


# ── CLI ───────────────────────────────────────────────────────────────────


# LongMemEval-S (xiaowu0162/longmemeval-cleaned, MIT; user-approved 2026-12-04,
# standard protocol): every question has its own haystack, so each question
# is its own bed. scripts/build_longmemeval_corpus.py emits question <qid>'s
# sessions under <LONGMEMEVAL_S_BASE>/<qid>/corpus; the profile
# ``longmemeval_s_<qid>`` is registered on demand for an emitted question.
LONGMEMEVAL_S_BASE = Path(r"F:\Projects\longmemeval\s")
_LONGMEMEVAL_S_RE = re.compile(r"^longmemeval_s_([A-Za-z0-9_]+)$")


def _register_longmemeval_profile(name: str) -> bool:
    m = _LONGMEMEVAL_S_RE.match(name)
    if not m:
        return False
    root = LONGMEMEVAL_S_BASE / m.group(1) / "corpus"
    if not root.is_dir():
        return False
    PROFILES[name] = {
        "label": f"LongMemEval-S haystack for question {m.group(1)}",
        "active_roots": 1,
        "roots": [str(root)],
        "extra_skip_dirs": set(),
        "skip_dirs_override": set(),
        "extra_filename_filters": [],
        "min_file_bytes": 1,
    }
    return True


def parse_profile_arg(value: str) -> list[str]:
    if value == "all":
        return ["small", "medium", "large", "xl"]
    parts = [p.strip() for p in value.split(",") if p.strip()]
    for p in parts:
        if p not in PROFILES:
            _register_longmemeval_profile(p)
    unknown = [p for p in parts if p not in PROFILES]
    if unknown:
        raise SystemExit(f"unknown profile(s): {unknown}; choose from {list(PROFILES)} or 'all'")
    return parts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile", default="all",
        help="Comma-separated subset of {small,medium,large,xl} or 'all'",
    )
    parser.add_argument(
        "--mode", choices=["blob", "sharded"], default="blob",
        help="Build target: monolithic blob (default) or sharded layout",
    )
    parser.add_argument(
        "--out-dir",
        default=r"F:\Projects\cymatix-context\genomes\bench\matrix",
        help="Base output dir. Blob writes <out-dir>/<profile>.db; "
             "sharded writes <out-dir>-sharded/<profile>/.",
    )
    parser.add_argument(
        "--shard-category", default="reference",
        choices=["participant", "agent", "reference", "org", "cold"],
        help="Shard category recorded in main.db (sharded mode only)",
    )
    parser.add_argument(
        "--parallel", action="store_true",
        help="Use mp.Pool + batched-SPLADE ingest (blob mode only). "
             "Default: sequential.",
    )
    parser.add_argument(
        "--workers", type=int, default=0,
        help="Worker count for --parallel (0 = auto via "
             "cymatix_context.parallel.auto_workers).",
    )
    parser.add_argument(
        "--batch-size", type=int, default=64,
        help="SPLADE batch size in the writer (default: 64).",
    )
    parser.add_argument(
        "--chunksize", type=int, default=4,
        help="mp.Pool chunksize for --parallel (default: 4).",
    )
    parser.add_argument(
        "--shard-workers", type=int, default=0,
        help="Number of parallel shard-builders (sharded mode only). "
             "0 = auto via cymatix_context.parallel.auto_shard_workers; "
             "1 = serial.",
    )
    parser.add_argument(
        "--shard-file-workers", type=int, default=0,
        help="CPU-only file workers inside each shard-builder "
             "(sharded mode only). 0 = auto via "
             "cymatix_context.parallel.auto_shard_file_workers; 1 = serial.",
    )
    parser.add_argument(
        "--no-shard-sort", action="store_true",
        help="Disable largest-first shard ordering (sharded mode only). "
             "Default: shards are pre-scanned for eligible bytes and "
             "submitted to the worker pool from largest to smallest so "
             "the long pole gets the longest head start. Disable for "
             "deterministic ordering (e.g., parity benches against "
             "original declared order).",
    )
    parser.add_argument(
        "--no-entity-autolink", action="store_true",
        help="Skip per-insert entity COVER-edge formation "
             "(auto_link_by_entity) during the build. entity_graph rows "
             "and all documents+content digests are unchanged; only "
             "gene_relations relation=5 edges (default-inert at query "
             "time, order-nondeterministic under --parallel) are absent. "
             "Fixes the O(N^2) ingest decay on hub-entity corpora "
             "(2026-08-30 enronqa_padded receipt: 89.5%% of writer wall "
             "time). Equivalent to CYMATIX_BFM_ENTITY_AUTOLINK=0.",
    )
    parser.add_argument(
        "--rebuild", action="store_true",
        help="Unconditionally unlink the existing ``.db`` before building "
             "(per-shard files plus the routing ``main.genome.db`` in "
             "sharded mode; the profile ``.db`` in blob mode). Default: "
             "file-level resume — complete shards are skipped via "
             "``_try_salvage_complete_shard`` and already-ingested files are "
             "dropped via ``_filter_to_unseen`` (issue #150). Blob mode "
             "honours this as of 2026-08-24, but only under --parallel: "
             "there is no resume for the sequential blob path, so "
             "``--mode blob`` without --parallel always deletes and rebuilds "
             "(unchanged historical behaviour). Use --rebuild for the "
             "'nuke and start fresh' case (schema migration, corrupt bed).",
    )
    parser.add_argument(
        "--auto-subshard-threshold-bytes",
        type=int,
        default=DEFAULT_AUTO_SUBSHARD_THRESHOLD_BYTES,
        help=(
            "Auto-subshard threshold by raw input bytes (sharded mode "
            "only). When a profile root's eligible-bytes exceeds this, "
            "the root is decomposed along its top-level subdirectories "
            "into sub-shards (issue #147). Default ~5 GB. Set to a "
            "very large number to disable size-based decomposition."
        ),
    )
    parser.add_argument(
        "--auto-subshard-threshold-files",
        type=int,
        default=DEFAULT_AUTO_SUBSHARD_THRESHOLD_FILES,
        help=(
            "Auto-subshard threshold by eligible file count (sharded "
            "mode only). Same semantics as --auto-subshard-threshold-"
            "bytes; whichever fires first triggers decomposition. "
            "Default 100K files."
        ),
    )
    args = parser.parse_args()

    # Install SIGINT pause handler so an operator can Ctrl+C the build
    # cleanly at the next batch boundary instead of losing the in-flight
    # batch. A second SIGINT short-circuits to ``os._exit(130)``. (Issue
    # #151.) Only relevant for the parent process; shard-worker subprocesses
    # inherit Python's default SIGINT and are reaped by the executor.
    _install_sigint_handler()

    if args.no_entity_autolink:
        # Env (not module attribute) so mp spawn children inherit it —
        # same idiom as CYMATIX_BFM_SPLADE.
        os.environ["CYMATIX_BFM_ENTITY_AUTOLINK"] = "0"

    profiles = parse_profile_arg(args.profile)

    if args.mode == "blob":
        out_dir = args.out_dir
        os.makedirs(out_dir, exist_ok=True)
        log.info("BUILD START mode=blob profiles=%s out_dir=%s", profiles, out_dir)

        results = {}
        for name in profiles:
            db_path = os.path.join(out_dir, f"{name}.db")
            log.info(
                "### Profile: %s (blob, %s) ###",
                name, "parallel" if args.parallel else "sequential",
            )
            stats = build_profile(
                name, db_path,
                parallel=args.parallel,
                n_workers=args.workers,
                batch_size=args.batch_size,
                chunksize=args.chunksize,
                rebuild=args.rebuild,
            )
            update_manifest(out_dir, stats, mode="blob")
            results[name] = stats

        log.info("=" * 60)
        log.info("SUMMARY (blob)")
        for name, s in results.items():
            log.info(
                "  %-7s genes=%d bytes=%d elapsed=%.1fs (files=%d errors=%d missing=%d)",
                name, s["total_genes"], s["bytes"], s["elapsed_s"],
                s["files"], s["errors"], len(s["missing_roots"]),
            )
        return 0

    # mode == "sharded"
    base = args.out_dir.rstrip("/\\")
    out_dir = f"{base}-sharded" if not base.endswith("-sharded") else base
    os.makedirs(out_dir, exist_ok=True)
    log.info("BUILD START mode=sharded profiles=%s out_dir=%s", profiles, out_dir)

    from cymatix_context.parallel import auto_shard_file_workers
    if args.shard_workers <= 0:
        from cymatix_context.parallel import auto_shard_workers
        shard_workers = auto_shard_workers()
    else:
        shard_workers = args.shard_workers
    if args.shard_file_workers <= 0:
        shard_file_workers = auto_shard_file_workers(shard_workers)
    else:
        shard_file_workers = max(1, args.shard_file_workers)

    global _PAUSE_CHECKPOINT_DIR
    results = {}
    for name in profiles:
        profile_dir = os.path.join(out_dir, name)
        # Point the SIGINT checkpoint at this profile's output dir so
        # ``_write_pause_checkpoint`` lands the marker alongside the
        # partial shard ``.db`` files.
        _PAUSE_CHECKPOINT_DIR = profile_dir
        log.info(
            "### Profile: %s (sharded, %d shard workers x %d file workers) ###",
            name, shard_workers, shard_file_workers,
        )
        stats = build_profile_sharded(
            name=name,
            profile_out_dir=profile_dir,
            shard_category=args.shard_category,
            shard_workers=shard_workers,
            shard_file_workers=shard_file_workers,
            batch_size=args.batch_size,
            sort_largest_first=not args.no_shard_sort,
            rebuild=args.rebuild,
            auto_subshard_threshold_bytes=args.auto_subshard_threshold_bytes,
            auto_subshard_threshold_files=args.auto_subshard_threshold_files,
        )
        update_manifest(out_dir, stats, mode="sharded")
        results[name] = stats
        if stats.get("paused") or _PAUSE_REQUESTED:
            log.warning(
                "build paused mid-profile %s -- exiting cleanly without "
                "starting remaining profiles", name,
            )
            break

    log.info("=" * 60)
    log.info("SUMMARY (sharded)")
    for name, s in results.items():
        log.info(
            "  %-7s shards=%d genes=%d total_bytes=%d elapsed=%.1fs",
            name, s["shard_count"], s["total_genes"], s["total_bytes"],
            s["elapsed_s"],
        )

    return 0


if __name__ == "__main__":
    import multiprocessing as mp
    mp.freeze_support()  # required on Windows for --parallel / --shard-workers
    sys.exit(main())
