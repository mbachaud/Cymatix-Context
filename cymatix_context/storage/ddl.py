"""DDL — schema creation, migrations, indexes, and auto-repair.

Extracted from knowledge_store.py (approach C: standalone functions).
Every function takes a ``sqlite3.Connection`` and returns results via
return values, never via ``self``.  The KnowledgeStore.__init__ method
calls ``init_db()`` and reads back the ``fts_available`` flag.

SQL table and column names (``genes``, ``gene_id``, ``promoter``,
``epigenetics``, ``chromatin``, ``codons``, ``harmonic_links``, etc.)
are the on-disk contract and remain untouched.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from typing import Optional

from .. import clock
from ..schemas import ChromatinState
from . import provenance

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

#: How long a writable open keeps retrying the bootstrap while another
#: connection holds the write lock (#573). Rebuilding a missing secondary index
#: on a multi-million-row store takes minutes; the writer busy timeout (30 s)
#: is far shorter, so concurrent openers used to crash with "database is
#: locked" instead of waiting for the first opener's build.
#: Override with env ``CYMATIX_INIT_DB_LOCK_WAIT_S`` (seconds; ``0`` = do not
#: retry, the pre-#573 fail-fast behaviour). Read-only opens are unaffected:
#: their bootstrap writes fail with "readonly database", which is not retried.
INIT_DB_LOCK_WAIT_S = 3600.0
INIT_DB_LOCK_WAIT_ENV = "CYMATIX_INIT_DB_LOCK_WAIT_S"
_INIT_DB_RETRY_FIRST_S = 0.5
_INIT_DB_RETRY_MAX_S = 5.0


def _init_db_lock_wait_s() -> float:
    raw = os.environ.get(INIT_DB_LOCK_WAIT_ENV, "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            log.warning("%s=%r is not a number; using %.0fs",
                        INIT_DB_LOCK_WAIT_ENV, raw, INIT_DB_LOCK_WAIT_S)
    return INIT_DB_LOCK_WAIT_S


def _is_lock_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def init_db(conn: sqlite3.Connection) -> bool:
    """Create / migrate all schema objects.  Returns ``fts_available``.

    Every step is idempotent (``IF NOT EXISTS`` / guarded migrations), so on a
    lock error the whole bootstrap is rolled back and retried with backoff
    until ``INIT_DB_LOCK_WAIT_S`` passes (#573). The rollback also ends this
    connection's stale read snapshot, which in WAL mode makes a later write
    fail with SQLITE_BUSY at once, without the busy handler ever waiting.
    Other errors propagate unchanged.
    """
    wait_s = _init_db_lock_wait_s()
    deadline = time.monotonic() + wait_s
    delay = _INIT_DB_RETRY_FIRST_S
    warned = False
    while True:
        try:
            return _init_db_once(conn)
        except sqlite3.OperationalError as exc:
            if not _is_lock_error(exc):
                raise
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            if not warned:
                log.warning(
                    "store open is waiting: another connection holds the write "
                    "lock (likely building a missing index on this store); "
                    "retrying for up to %.0fs (#573; %s overrides): %s",
                    wait_s, INIT_DB_LOCK_WAIT_ENV, exc)
                warned = True
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _INIT_DB_RETRY_MAX_S)


def _init_db_once(conn: sqlite3.Connection) -> bool:
    cur = conn.cursor()
    _create_genes_table(cur)
    _migrate_genes_columns(cur, conn)
    _create_genes_indexes(cur)
    _create_promoter_index(cur)
    _create_tag_clean_gen(cur)
    _create_health_log(cur)
    _create_gene_relations(cur)
    _create_entity_graph(cur)
    _create_symbol_defs(cur)
    _create_path_key_index(cur)
    _create_filename_index(cur)
    _create_okf_links(cur)
    provenance.create_table(cur)
    _auto_repair(cur, conn)
    fts_available = _create_fts5(cur, conn)

    try:
        ensure_registry_schema(cur, conn)
    except Exception:
        log.warning("Session registry schema init failed", exc_info=True)

    from ..identity.ownership import file_parents_with_their_chunks
    try:
        filed = file_parents_with_their_chunks(cur)
        if filed:
            log.info("gave %d parent documents the owner of their chunks", filed)
    except Exception as exc:
        if isinstance(exc, sqlite3.OperationalError) and _is_lock_error(exc):
            raise  # init_db retries
        log.warning("parent documents were not given their owners", exc_info=True)

    conn.commit()
    return fts_available


# ---------------------------------------------------------------------------
# genes table
# ---------------------------------------------------------------------------

def _create_genes_table(cur: sqlite3.Cursor) -> None:
    cur.execute("""
    CREATE TABLE IF NOT EXISTS genes (
        gene_id      TEXT PRIMARY KEY,
        content      TEXT,
        complement   TEXT,
        codons       TEXT,     -- JSON list[str]
        promoter     TEXT,     -- JSON PromoterTags
        epigenetics  TEXT,     -- JSON EpigeneticMarkers
        chromatin    INTEGER,
        is_fragment  INTEGER,
        embedding    TEXT,     -- JSON list[float] | NULL
        source_id    TEXT,
        repo_root    TEXT,
        source_kind  TEXT,
        observed_at  REAL,
        mtime        REAL,
        content_hash TEXT,
        volatility_class TEXT,
        authority_class  TEXT,
        support_span     TEXT,
        last_verified_at REAL,
        version      INTEGER,
        supersedes   TEXT,
        key_values   TEXT,    -- JSON list[str] | NULL
        embedding_dense TEXT  -- JSON list[float] | NULL (BGE-M3, Step 4)
    )
    """)


def _migrate_genes_columns(cur: sqlite3.Cursor, conn: sqlite3.Connection) -> None:
    existing_columns = {
        row["name"]
        for row in cur.execute("PRAGMA table_info(genes)").fetchall()
    }

    # Auto-add key_values column if upgrading from older schema
    if "key_values" not in existing_columns:
        cur.execute("ALTER TABLE genes ADD COLUMN key_values TEXT")
        log.info("Added key_values column to genes table")
        existing_columns.add("key_values")

    for column_name, column_def in (
        ("repo_root", "TEXT"),
        ("source_kind", "TEXT"),
        ("observed_at", "REAL"),
        ("mtime", "REAL"),
        ("content_hash", "TEXT"),
        ("volatility_class", "TEXT"),
        ("authority_class", "TEXT"),
        ("support_span", "TEXT"),
        ("last_verified_at", "REAL"),
        ("embedding_dense", "TEXT"),  # BGE-M3 dense vector (Step 4, 2026-05-08)
        # Stage 2 (2026-05-08): BLOB column for raw little-endian fp32
        # BGE-M3 vectors at full 1024-dim. 18.9k * 1024 * 4 = 77.6 MiB raw,
        # vs ~600 MiB for JSON-encoded text. np.frombuffer is zero-copy.
        ("embedding_dense_v2", "BLOB"),
    ):
        if column_name not in existing_columns:
            cur.execute(f"ALTER TABLE genes ADD COLUMN {column_name} {column_def}")
            log.info("Added %s column to genes table", column_name)
            existing_columns.add(column_name)

    # Auto-add compression_tier column (0=OPEN, 1=EUCHROMATIN, 2=HETEROCHROMATIN)
    if "compression_tier" not in existing_columns:
        cur.execute("ALTER TABLE genes ADD COLUMN compression_tier INTEGER DEFAULT 0")
        log.info("Added compression_tier column to genes table")
        existing_columns.add("compression_tier")

    # Auto-add last_seen column -- Unix epoch of the most recent retrieval;
    # used by the vault incremental export (Task 9) for efficient range scan.
    if "last_seen" not in existing_columns:
        cur.execute("ALTER TABLE genes ADD COLUMN last_seen REAL")
        log.info("Added last_seen column to genes table")
        existing_columns.add("last_seen")

    # Auto-add live_truth_score column -- freshness score [0.0, 1.0];
    # 1.0 = fully fresh (default). Used by _stale/ view in the vault pruner.
    if "live_truth_score" not in existing_columns:
        cur.execute("ALTER TABLE genes ADD COLUMN live_truth_score REAL DEFAULT 1.0")
        log.info("Added live_truth_score column to genes table")
        existing_columns.add("live_truth_score")


#: perf/tier-sql: the tag tiers probe genes once per matched gene only to test
#: ``chromatin < 2``. This covering index answers it from a small hot b-tree
#: (4.5x on a cache-constrained synthetic store; no result change). Opt-in.
GENES_COVER_INDEX = "idx_genes_id_chromatin"
GENES_COVER_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_genes_id_chromatin "
    "ON genes(gene_id, chromatin)"
)

#: #552 follow-up: the authority signal reads ``source_id``, the top-3 tag
#: domains and ``created_at`` for every candidate (172k rows at the 947k p50
#: pool). Reading them from ``genes`` pulls ~183 MB of promoter/epigenetics
#: JSON per query, almost all of it unused. This expression index holds only
#: the short heads the fast paths read; the fetch names it with INDEXED BY
#: (the planner otherwise prefers the primary key) and SQLite 3.50 answers it
#: from the index alone. An older SQLite that cannot use indexed expressions
#: as covering still returns the same rows, just without the saving.
#:
#: The heads are exact by construction (see ``_authority_head_boost``):
#: * promoter: the text up to and including the first ``]`` when it starts
#:   with the compact ``{"domains":[`` prefix, else its first 12 characters,
#:   which the fast path can never settle, so that row is re-read in full;
#: * epigenetics: the first 48 characters; a ``created_at`` token that does
#:   not end inside them is likewise re-read in full;
#: * source_id: the full value, wrapped so that a query naming the plain
#:   ``source_id`` column is never covered by this index (which would change
#:   the row order of unordered scans elsewhere); a non-text value becomes a
#:   placeholder blob, which also forces the full re-read.
#:
#: The SELECT in ``_apply_authority_boosts`` must use these exact expressions
#: or SQLite will not match them to the index. Results are identical with or
#: without the index; only the time changes.
AUTHORITY_SOURCE_SQL = (
    "CASE WHEN typeof(source_id) IN ('text','null') THEN source_id "
    "ELSE x'00' END"
)
AUTHORITY_PROMOTER_HEAD_SQL = (
    "CASE WHEN typeof(promoter)='text' "
    "AND substr(promoter,1,12)='{\"domains\":[' AND instr(promoter,']')>0 "
    "THEN substr(promoter,1,instr(promoter,']')) "
    "ELSE substr(promoter,1,12) END"
)
AUTHORITY_EPI_HEAD_SQL = "substr(epigenetics,1,48)"
#: The access-rate tiebreaker skips every candidate whose epigenetics
#: contains ``"recent_accesses":[]`` (its filter is ``NOT LIKE`` that text).
#: An exact occurrence (this instr > 0) implies the LIKE matches, so such a
#: row is dropped from the index alone; any other row is read in full and
#: filtered exactly as before. Position, not a boolean, so the value stays
#: an ordinary integer for NULL / blob / number epigenetics alike.
AUTHORITY_EMPTY_ACCESSES_SQL = "instr(epigenetics,'\"recent_accesses\":[]')"
GENES_AUTHORITY_INDEX = "idx_genes_authority"
GENES_AUTHORITY_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {GENES_AUTHORITY_INDEX} ON genes("
    f"gene_id, {AUTHORITY_SOURCE_SQL}, {AUTHORITY_PROMOTER_HEAD_SQL}, "
    f"{AUTHORITY_EPI_HEAD_SQL}, {AUTHORITY_EMPTY_ACCESSES_SQL})"
)

#: Every opt-in covering index on ``genes``, built in this order by the
#: background autobuild and by ``scripts/migrate_genes_cover_index.py``.
GENES_COVER_INDEXES = (
    (GENES_COVER_INDEX, GENES_COVER_INDEX_SQL),
    (GENES_AUTHORITY_INDEX, GENES_AUTHORITY_INDEX_SQL),
)
#: Stores at least this large (by MAX(rowid)) get the background build. Smaller
#: stores skip it: the index only pays off once ``genes`` outgrows the page
#: cache, and skipping keeps small/test stores byte-identical on disk.
COVER_INDEX_HINT_MIN_ROWS = 50_000
#: Env kill switch (``0``/``false``/``off``/``no`` disables the autobuild).
COVER_INDEX_AUTOBUILD_ENV = "CYMATIX_COVER_INDEX_AUTOBUILD"
#: Give up retrying a locked database after this long (a rival build or a very
#: long foreground write); the next open retries.
_COVER_BUILD_MAX_WAIT_S = 900.0

#: While a build runs in this process the store's writer connection waits this
#: long on the write lock (> worst observed build, 38 s at 947k cold; 10 min
#: leaves >15x headroom). Restored to the prior value when the build ends.
#: Writers in OTHER processes keep their own 30 s timeout.
_WRITER_BUILD_BUSY_MS = 600_000

_cover_lock = threading.Lock()
_cover_builders: "dict[str, CoverIndexBuilder]" = {}


def _index_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
        (name,),
    ).fetchone() is not None


def _cover_index_exists(conn: sqlite3.Connection) -> bool:
    """True iff every index in ``GENES_COVER_INDEXES`` exists."""
    return all(_index_exists(conn, name) for name, _ in GENES_COVER_INDEXES)


def _execute_cover_index_sql(conn: sqlite3.Connection) -> None:
    """Create the missing cover indexes, one statement (transaction) each."""
    for name, sql in GENES_COVER_INDEXES:
        if not _index_exists(conn, name):
            conn.execute(sql)


def _run_cover_index_build(
    path: str,
    stop: threading.Event,
    on_conn=None,
) -> bool:
    """Build the cover index on a private connection. True iff it now exists.

    Idempotent and cross-process safe: ``IF NOT EXISTS`` makes a second
    builder that waited on the write lock a no-op, and the existence check
    before each attempt skips the lock entirely. SQLITE_BUSY is retried with
    backoff. ``stop`` aborts via a progress handler (an interrupted CREATE
    INDEX rolls back; nothing partial is left behind).
    """
    if stop.is_set():
        return False
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False,
                           isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.set_progress_handler(lambda: 1 if stop.is_set() else 0, 1000)
        if on_conn is not None:
            on_conn(conn)
        deadline = time.monotonic() + _COVER_BUILD_MAX_WAIT_S
        delay = 0.25
        while not stop.is_set():
            try:
                if _cover_index_exists(conn):
                    return True
                _execute_cover_index_sql(conn)
                return _cover_index_exists(conn)
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "interrupt" in msg or stop.is_set():
                    return False
                if "locked" not in msg and "busy" not in msg:
                    log.warning("cover index build failed: %s", exc)
                    return False
                if time.monotonic() > deadline:
                    log.warning("cover index build gave up waiting for lock")
                    return False
                stop.wait(delay)
                delay = min(delay * 2, 5.0)
        return False
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


class CoverIndexBuilder:
    """One daemon thread building the cover index for one store path."""

    def __init__(self, key: str, path: str, rows: int,
                 writer_conn: Optional[sqlite3.Connection] = None):
        self.key = key
        self.path = path
        self.rows = rows
        self._writer_conn = writer_conn
        self._prior_busy_ms: Optional[int] = None
        self._finished = threading.Event()
        self._restore_lock = threading.Lock()
        self._stop = threading.Event()
        self._conn: Optional[sqlite3.Connection] = None
        self.thread = threading.Thread(
            target=self._main, name="cover-index-build", daemon=True)

    def raise_writer_timeout(self) -> None:
        """Make the store's writer outwait the build (called before start)."""
        c = self._writer_conn
        if c is None:
            return
        try:
            self._prior_busy_ms = c.execute("PRAGMA busy_timeout").fetchone()[0]
            c.execute(f"PRAGMA busy_timeout={int(_WRITER_BUILD_BUSY_MS)}")
        except sqlite3.Error:
            self._prior_busy_ms = None

    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    def restore_writer_timeout_if_finished(self) -> bool:
        """Restore the writer's busy timeout once the build has ended.

        Must be called on the thread that owns the writer connection (the
        store calls it at its next write unit). The builder thread never
        touches that connection (#563): the connection's trace callback runs
        inside SQLite's connection mutex and needs the GIL, so a second thread
        executing on it while the owner is mid-statement deadlocks both.
        Returns True only on the call that restored it.
        """
        if not self._finished.is_set():
            return False
        with self._restore_lock:
            c, prior = self._writer_conn, self._prior_busy_ms
            if c is None or prior is None:
                return False
            self._prior_busy_ms = None
        try:
            c.execute(f"PRAGMA busy_timeout={int(prior)}")
        except sqlite3.Error:  # store closed meanwhile
            return False
        return True

    def _main(self) -> None:
        t0 = time.monotonic()
        log.info(
            "cover index build started (background): ~%d genes rows, %s on %s; "
            "writers wait on the lock while it runs (minutes at 947k); "
            "disable with [genome] cover_index_autobuild = false",
            self.rows, ", ".join(n for n, _ in GENES_COVER_INDEXES), self.path,
        )
        ok = False
        try:
            ok = _run_cover_index_build(
                self.path, self._stop, on_conn=self._set_conn)
        except Exception:
            log.warning("cover index build crashed", exc_info=True)
        finally:
            # Never execute on the writer's connection from this thread
            # (#563); the owner restores its busy timeout on its next write.
            self._finished.set()
            with _cover_lock:
                if _cover_builders.get(self.key) is self:
                    del _cover_builders[self.key]
        if ok:
            log.info("cover index build finished in %.1fs (%s)",
                     time.monotonic() - t0,
                     ", ".join(n for n, _ in GENES_COVER_INDEXES))
        else:
            log.info("cover index build did not complete (%.1fs); "
                     "will retry on next open", time.monotonic() - t0)

    def _set_conn(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        conn = self._conn
        if conn is not None:
            try:
                conn.interrupt()
            except sqlite3.Error:
                pass
        if self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(timeout)


def autobuild_enabled(flag: bool = True) -> bool:
    env = os.environ.get(COVER_INDEX_AUTOBUILD_ENV, "").strip().lower()
    if env in ("0", "false", "off", "no"):
        return False
    return bool(flag)


def maybe_start_cover_index_build(
    conn: sqlite3.Connection, path: str, enabled: bool = True,
) -> "Optional[CoverIndexBuilder]":
    """Start the background cover-index build for a large writable store.

    Caller guarantees the store is writable. Returns the started builder, or
    None (disabled, in-memory, small, index present, or a build for this path
    is already running in this process).
    """
    if not autobuild_enabled(enabled):
        return None
    if path in ("", ":memory:") or path.startswith("file:"):
        return None
    try:
        if _cover_index_exists(conn):
            return None
        rows = conn.execute("SELECT MAX(rowid) FROM genes").fetchone()[0] or 0
    except sqlite3.Error:
        return None
    if rows < COVER_INDEX_HINT_MIN_ROWS:
        return None
    key = os.path.normcase(os.path.realpath(path))
    with _cover_lock:
        if key in _cover_builders:
            return None
        builder = CoverIndexBuilder(key, path, rows, writer_conn=conn)
        _cover_builders[key] = builder
    builder.raise_writer_timeout()
    builder.thread.start()
    return builder


def _create_genes_indexes(cur: sqlite3.Cursor) -> None:
    cur.execute("CREATE INDEX IF NOT EXISTS idx_genes_source ON genes(source_id)")
    # NOTE: idx_genes_id_chromatin (GENES_COVER_INDEX_SQL) is deliberately NOT
    # created here (~38 s at 947k would block open). It is built in the
    # background after open (``maybe_start_cover_index_build``) or explicitly
    # via ``scripts/migrate_genes_cover_index.py``. Query code works
    # identically without it.
    # Stage 2: partial index over hot-tier rows with v2 vectors.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_genes_dense_v2_hot "
        "ON genes(gene_id) "
        "WHERE embedding_dense_v2 IS NOT NULL AND chromatin < 2"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_genes_last_seen ON genes(last_seen)"
    )
    # Stage 7 -- partial index over the reverse-supersedes column.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_genes_supersedes "
        "ON genes(supersedes) WHERE supersedes IS NOT NULL"
    )


# ---------------------------------------------------------------------------
# promoter_index
# ---------------------------------------------------------------------------

def _lean_indexes() -> bool:
    """``CYMATIX_LEAN_INDEXES=1``: skip indexes that are a left prefix of
    another index on the same table (every lookup stays index-served).
    Read at schema-init time; existing indexes are never dropped."""
    return os.environ.get("CYMATIX_LEAN_INDEXES", "").strip().lower() in ("1", "true", "yes", "on")


def _create_promoter_index(cur: sqlite3.Cursor) -> None:
    cur.execute("""
    CREATE TABLE IF NOT EXISTS promoter_index (
        gene_id   TEXT,
        tag_type  TEXT,   -- 'domain' | 'entity'
        tag_value TEXT
    )
    """)
    if not _lean_indexes():
        # Left prefix of idx_promoter_cover: redundant, kept for legacy beds.
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_promoter_value "
            "ON promoter_index(tag_value)"
        )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_promoter_gene "
        "ON promoter_index(gene_id)"
    )
    # 2026-08-03 ERB step-test fix: the tag_prefix tier drives prefix range
    # scans on tag_value and needs gene_id in the same index to stay
    # index-only — idx_promoter_value alone forced a table hop per matched
    # tag (35-44s/query at 829k genes; see
    # docs/benchmarks/2026-08-03-erb-step-curve.md).
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_promoter_cover "
        "ON promoter_index(tag_value, gene_id)"
    )


# ---------------------------------------------------------------------------
# tag_clean_gen: generation counter for the tag clean fast path
# ---------------------------------------------------------------------------

# The tag tiers may skip their per-gene validity check while the store has no
# cold genes and no orphan promoter_index postings. That fact is snapshotted
# and keyed on this counter, which the triggers below bump on every write that
# could change it (and on nothing else: health_log, epigenetics-only and
# same-chromatin updates leave it alone). The schema_version is part of the key
# too, so a dropped trigger invalidates the snapshot; the snapshot rebuild then
# finds the trigger missing and reports not-clean.
#
# A posting changes the fact only if its gene row is missing (an orphan), so
# the promoter_index triggers fire only then: a PK probe per posting instead
# of a counter write. Ingest writes the gene row before its postings, so they
# never fire there (bare bulk inserts: 12.8 us/row without triggers, 22.1
# unguarded). Gene inserts and deletes always bump (a delete can orphan
# postings; an insert can adopt them).
_ORPHAN_NEW = "NOT EXISTS (SELECT 1 FROM genes WHERE gene_id = NEW.gene_id)"
_ORPHAN_OLD = "NOT EXISTS (SELECT 1 FROM genes WHERE gene_id = OLD.gene_id)"
TAG_CLEAN_GEN_TRIGGERS = {
    "trg_tag_gen_genes_ins": "AFTER INSERT ON genes",
    "trg_tag_gen_genes_del": "AFTER DELETE ON genes",
    "trg_tag_gen_genes_upd": (
        "AFTER UPDATE OF chromatin, gene_id ON genes "
        "WHEN OLD.chromatin IS NOT NEW.chromatin OR OLD.gene_id IS NOT NEW.gene_id"
    ),
    "trg_tag_gen_promoter_ins": f"AFTER INSERT ON promoter_index WHEN {_ORPHAN_NEW}",
    "trg_tag_gen_promoter_del": f"AFTER DELETE ON promoter_index WHEN {_ORPHAN_OLD}",
    "trg_tag_gen_promoter_upd": (
        f"AFTER UPDATE OF gene_id ON promoter_index WHEN {_ORPHAN_NEW} OR {_ORPHAN_OLD}"
    ),
}


# tagidx_state: freshness of the tag index sidecar (`<db>.tagidx`, built by
# storage/tagidx.py). (gen, dirty): a build stamps a new gen with dirty = 0 and
# writes that gen into the file; the first postings or genes write afterwards
# sets dirty = 1, and queries read SQL again until the next build. The WHEN
# check makes every later write a one-row read, not a write. Starts dirty
# (never built).
_TAGIDX_CLEAN = "(SELECT dirty FROM tagidx_state WHERE id = 0) = 0"
TAGIDX_TRIGGERS = {
    "trg_tagidx_genes_ins": f"AFTER INSERT ON genes WHEN {_TAGIDX_CLEAN}",
    "trg_tagidx_genes_del": f"AFTER DELETE ON genes WHEN {_TAGIDX_CLEAN}",
    "trg_tagidx_genes_upd": f"AFTER UPDATE OF gene_id ON genes WHEN {_TAGIDX_CLEAN}",
    "trg_tagidx_promoter_ins": f"AFTER INSERT ON promoter_index WHEN {_TAGIDX_CLEAN}",
    "trg_tagidx_promoter_del": f"AFTER DELETE ON promoter_index WHEN {_TAGIDX_CLEAN}",
    "trg_tagidx_promoter_upd": (
        f"AFTER UPDATE OF gene_id, tag_value ON promoter_index WHEN {_TAGIDX_CLEAN}"
    ),
}


# sidecar_delta: every document whose indexed text changed since a sidecar
# build, one appended row per write, tagged with the tagidx_state.gen current at
# the write. An index stamped with gen S is brought up to date by the rows with
# gen >= S (knowledge_store._tantivy_source). seq only grows (AUTOINCREMENT), so
# it also says "nothing new since I last looked". Nothing is logged before the
# first build (gen 0). sidecar_delta_state.tracked_from is the oldest gen whose
# changes are completely logged: an index older than it must not be used.
_DELTA_LOG = (
    "INSERT INTO sidecar_delta(gen, gene_id) "
    "SELECT gen, {ref}.gene_id FROM tagidx_state WHERE id = 0;"
)
_DELTA_BUILT = "(SELECT gen FROM tagidx_state WHERE id = 0) > 0"
SIDECAR_DELTA_TRIGGERS = {
    "trg_sidecar_delta_ins": (
        f"AFTER INSERT ON genes WHEN {_DELTA_BUILT}", _DELTA_LOG.format(ref="NEW")),
    "trg_sidecar_delta_del": (
        f"AFTER DELETE ON genes WHEN {_DELTA_BUILT}", _DELTA_LOG.format(ref="OLD")),
    "trg_sidecar_delta_upd": (
        "AFTER UPDATE OF gene_id, content, complement, source_id ON genes "
        "WHEN (OLD.gene_id IS NOT NEW.gene_id OR OLD.content IS NOT NEW.content "
        "OR OLD.complement IS NOT NEW.complement OR OLD.source_id IS NOT NEW.source_id) "
        f"AND {_DELTA_BUILT}",
        _DELTA_LOG.format(ref="OLD") + " " + _DELTA_LOG.format(ref="NEW")),
}


def _create_sidecar_delta(cur: sqlite3.Cursor) -> None:
    """Install the change log. Needs ``tagidx_state``; reads before it writes,
    like ``_create_tag_clean_gen``."""
    have = {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger') "
        "AND (name IN ('sidecar_delta', 'sidecar_delta_state') "
        "OR name LIKE 'trg_sidecar_delta_%')"
    ).fetchall()}
    if ({"sidecar_delta", "sidecar_delta_state"} <= have
            and set(SIDECAR_DELTA_TRIGGERS) <= have
            and cur.execute("SELECT 1 FROM sidecar_delta_state WHERE id = 0").fetchone()):
        return
    cur.execute(
        "CREATE TABLE IF NOT EXISTS sidecar_delta ("
        "seq INTEGER PRIMARY KEY AUTOINCREMENT, gen INTEGER NOT NULL, gene_id TEXT NOT NULL)"
    )
    cur.execute(
        "CREATE TABLE IF NOT EXISTS sidecar_delta_state ("
        "id INTEGER PRIMARY KEY CHECK (id = 0), tracked_from INTEGER NOT NULL)"
    )
    for name, (when, body) in SIDECAR_DELTA_TRIGGERS.items():
        cur.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {when} BEGIN {body} END")
    # Clean now: nothing has changed since build `gen`. Dirty: what changed is
    # unknown, so only the next build (gen + 1) can be followed.
    cur.execute(
        "INSERT OR REPLACE INTO sidecar_delta_state(id, tracked_from) "
        "SELECT 0, CASE WHEN dirty = 0 THEN gen ELSE gen + 1 END "
        "FROM tagidx_state WHERE id = 0"
    )


def _create_tag_clean_gen(cur: sqlite3.Cursor) -> None:
    _create_tag_clean_tables(cur)
    _create_sidecar_delta(cur)


def _create_tag_clean_tables(cur: sqlite3.Cursor) -> None:
    # Read first: once installed, opening a store must not take the write lock
    # (INSERT OR IGNORE does, even as a no-op; concurrent opens then failed with
    # "database is locked").
    have = {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger') "
        "AND (name IN ('tag_clean_gen', 'tagidx_state') "
        "OR name LIKE 'trg_tag_gen_%' OR name LIKE 'trg_tagidx_%')"
    ).fetchall()}
    if ({"tag_clean_gen", "tagidx_state"} <= have
            and set(TAG_CLEAN_GEN_TRIGGERS) <= have and set(TAGIDX_TRIGGERS) <= have):
        if (cur.execute("SELECT 1 FROM tag_clean_gen WHERE id = 0").fetchone()
                and cur.execute("SELECT 1 FROM tagidx_state WHERE id = 0").fetchone()):
            return
    cur.execute(
        "CREATE TABLE IF NOT EXISTS tagidx_state ("
        "id INTEGER PRIMARY KEY CHECK (id = 0), gen INTEGER NOT NULL, dirty INTEGER NOT NULL)"
    )
    cur.execute("INSERT OR IGNORE INTO tagidx_state(id, gen, dirty) VALUES (0, 0, 1)")
    for name, when in TAGIDX_TRIGGERS.items():
        cur.execute(
            f"CREATE TRIGGER IF NOT EXISTS {name} {when} BEGIN "
            f"UPDATE tagidx_state SET dirty = 1 WHERE id = 0; END"
        )
    cur.execute(
        "CREATE TABLE IF NOT EXISTS tag_clean_gen ("
        "id INTEGER PRIMARY KEY CHECK (id = 0), n INTEGER NOT NULL)"
    )
    cur.execute("INSERT OR IGNORE INTO tag_clean_gen(id, n) VALUES (0, 0)")
    for name, when in TAG_CLEAN_GEN_TRIGGERS.items():
        cur.execute(
            f"CREATE TRIGGER IF NOT EXISTS {name} {when} BEGIN "
            f"UPDATE tag_clean_gen SET n = n + 1 WHERE id = 0; END"
        )


# ---------------------------------------------------------------------------
# health_log
# ---------------------------------------------------------------------------

def _create_health_log(cur: sqlite3.Cursor) -> None:
    cur.execute("""
    CREATE TABLE IF NOT EXISTS health_log (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp  REAL,
        query      TEXT,
        ellipticity REAL,
        coverage   REAL,
        density    REAL,
        freshness  REAL,
        genes_expressed INTEGER,
        genes_available INTEGER,
        status     TEXT
    )
    """)


# ---------------------------------------------------------------------------
# gene_relations
# ---------------------------------------------------------------------------

def _create_gene_relations(cur: sqlite3.Cursor) -> None:
    cur.execute("""
    CREATE TABLE IF NOT EXISTS gene_relations (
        gene_id_a  TEXT,
        gene_id_b  TEXT,
        relation   INTEGER,
        confidence REAL,
        updated_at REAL,
        PRIMARY KEY (gene_id_a, gene_id_b)
    )
    """)
    # WS2/WS3 query-time SYMBOL_REF edge fetch filters `WHERE relation = ? AND
    # gene_id_a IN (...)`. The PK only covers gene_id_a as a prefix and leaves
    # `relation` a post-filter; this index makes the typed-edge lookup
    # index-covered on large genomes.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_gene_relations_rel_a "
        "ON gene_relations(relation, gene_id_a)"
    )
    # W2.1 (2026-08-28): reverse adjacency, built for the COVER walk
    # (removed in #593 PR E; kept so new stores keep the same schema).
    # In-edge lookups (gene_id_b -> a) are full-table scans without it
    # on 8.5M-row beds. Existing beds:
    # scripts/add_gene_relations_reverse_index.py (idempotent).
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_gene_relations_rel_b "
        "ON gene_relations(relation, gene_id_b)"
    )


# ---------------------------------------------------------------------------
# entity_graph
# ---------------------------------------------------------------------------

def _create_entity_graph(cur: sqlite3.Cursor) -> None:
    cur.execute("""
    CREATE TABLE IF NOT EXISTS entity_graph (
        entity   TEXT NOT NULL,
        gene_id  TEXT NOT NULL,
        PRIMARY KEY (entity, gene_id)
    )
    """)
    if not _lean_indexes():
        # Left prefix of the (entity, gene_id) primary key: redundant.
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_entity_graph_entity "
            "ON entity_graph(entity)"
        )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_entity_graph_gene "
        "ON entity_graph(gene_id)"
    )


# ---------------------------------------------------------------------------
# symbol_defs (WS2 — symbol graph)
# ---------------------------------------------------------------------------

def _create_symbol_defs(cur: sqlite3.Cursor) -> None:
    """Symbol-definition index: which gene (code chunk) defines a symbol.

    Mirrors entity_graph's shape. Resolves "who defines `foo`" at ingest (to
    emit SYMBOL_REF edges) and at query time (symbol-aware expansion). ``kind``
    distinguishes definition flavours (function/class/method) for future use.
    """
    cur.execute("""
    CREATE TABLE IF NOT EXISTS symbol_defs (
        symbol   TEXT NOT NULL,
        gene_id  TEXT NOT NULL,
        kind     TEXT,
        PRIMARY KEY (symbol, gene_id)
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_symbol_defs_symbol "
        "ON symbol_defs(symbol)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_symbol_defs_gene "
        "ON symbol_defs(gene_id)"
    )


# ---------------------------------------------------------------------------
# path_key_index
# ---------------------------------------------------------------------------

def _create_path_key_index(cur: sqlite3.Cursor) -> None:
    # Issue #165: WITHOUT ROWID — a rowid table with a 3-col PK stores
    # every row twice (table + sqlite_autoindex); the WITHOUT ROWID form
    # stores it once in PK order and serves the same covering Tier-0
    # lookup plan. Existing rowid-table DBs keep working unchanged
    # (CREATE IF NOT EXISTS no-ops); convert them with
    # ``storage.indexes.compact_path_key_index`` (/admin/compact-pki).
    #
    # idx_pki_lookup is gone: EXPLAIN QUERY PLAN proved the live lookup
    # never chose it (strict prefix of the PK). idx_pki_gene stays — it
    # serves the upsert DELETE path.
    cur.execute("""
    CREATE TABLE IF NOT EXISTS path_key_index (
        path_token TEXT NOT NULL,
        kv_key     TEXT NOT NULL,
        gene_id    TEXT NOT NULL,
        PRIMARY KEY (path_token, kv_key, gene_id)
    ) WITHOUT ROWID
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_pki_gene "
        "ON path_key_index(gene_id)"
    )


# ---------------------------------------------------------------------------
# filename_index
# ---------------------------------------------------------------------------

def _create_filename_index(cur: sqlite3.Cursor) -> None:
    try:
        from .. import filename_anchor as _fa
        _fa.ensure_schema(cur.connection)
    except Exception:
        log.warning(
            "filename_index schema init failed -- filename-anchor tier disabled",
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# okf_links (OKF Phase 1 — inert by design)
# ---------------------------------------------------------------------------

def _create_okf_links(cur: sqlite3.Cursor) -> None:
    # OKF bundle cross-link capture (docs/research/2026-07-08-okf-council.md,
    # Amendment 1). This table is INERT: it has zero readers in any retrieval
    # tier, on purpose. harmonic_links carries a flat Tier-5 per-edge boost
    # and gene_relations feeds tie-breaking, so writing OKF links to either
    # would ship an ungated scoring change. Graduation into live edges only
    # happens via the Phase-2 reviewed design ('asserted' provenance class).
    # resolved_target_gene_id is NULL for dangling links (spec §5.3: broken
    # links are not malformed — they may be not-yet-written knowledge).
    cur.execute("""
    CREATE TABLE IF NOT EXISTS okf_links (
        bundle_id               TEXT NOT NULL,
        source_concept_id       TEXT NOT NULL,
        target_concept_id       TEXT NOT NULL,
        resolved_source_gene_id TEXT NOT NULL,
        resolved_target_gene_id TEXT,
        link_text               TEXT
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_okf_links_bundle "
        "ON okf_links(bundle_id)"
    )


# ---------------------------------------------------------------------------
# Auto-repair corrupt data on startup
# ---------------------------------------------------------------------------

def _auto_repair(cur: sqlite3.Cursor, conn: sqlite3.Connection) -> None:
    repaired = 0
    bad = cur.execute(
        "SELECT COUNT(*) FROM genes WHERE typeof(chromatin) != 'integer' "
        "OR chromatin IS NULL OR chromatin NOT IN (0, 1, 2)"
    ).fetchone()[0]
    if bad:
        cur.execute(
            "UPDATE genes SET chromatin = 0 "
            "WHERE typeof(chromatin) != 'integer' "
            "OR chromatin IS NULL OR chromatin NOT IN (0, 1, 2)"
        )
        repaired += bad
        log.warning("Auto-repaired %d genes with corrupt chromatin", bad)

    null_epi = cur.execute(
        "SELECT COUNT(*) FROM genes WHERE epigenetics IS NULL"
    ).fetchone()[0]
    if null_epi:
        default_epi = '{"created_at":0,"last_accessed":0,"access_count":0,"co_activated_with":[],"typed_co_activated":[],"decay_score":1.0}'
        cur.execute(
            "UPDATE genes SET epigenetics = ? WHERE epigenetics IS NULL",
            (default_epi,),
        )
        repaired += null_epi
        log.warning("Auto-repaired %d genes with NULL epigenetics", null_epi)

    if repaired:
        conn.commit()


# ---------------------------------------------------------------------------
# FTS5
# ---------------------------------------------------------------------------

# Issue #338: `genes_fts` used to be a PLAIN contentful FTS5 table, which
# stores its own full copy of every document in the `genes_fts_content`
# shadow (8.67 GB / 18.5% of the 829K-gene blob bed — pure duplication of
# `genes.content`). New stores are created as EXTERNAL-CONTENT tables
# backed by this view instead: the view reproduces the EXACT composite
# text the contentful table indexed (source_id + promoter tags + content,
# complement), so tokenizer, BM25 stats, and column reads are identical —
# only the redundant shadow copy is gone. Legacy contentful stores keep
# working untouched; scripts/migrate_fts5_external_content.py converts
# them offline.
FTS_SOURCE_VIEW = "genes_fts_source"

# The GROUP_CONCAT input is ordered by promoter_index rowid so the tag
# token order is deterministic and stable between the insert that indexed
# a row and the later external-content 'delete' that must reproduce the
# SAME token stream (see storage.indexes.sync_fts5). Insertion order is
# domains-then-entities — identical to the Python tag_text in sync_fts5.
FTS_SOURCE_VIEW_SQL = f"""
CREATE VIEW IF NOT EXISTS {FTS_SOURCE_VIEW} AS
SELECT
    g.rowid AS rowid,
    g.gene_id AS gene_id,
    COALESCE(g.source_id,'') || ' ' ||
    COALESCE((SELECT GROUP_CONCAT(t.tag_value, ' ') FROM (
        SELECT pi.tag_value FROM promoter_index pi
        WHERE pi.gene_id = g.gene_id ORDER BY pi.rowid) t), '')
    || ' ' || g.content AS content,
    COALESCE(g.complement, '') AS complement
FROM genes g
"""

FTS_EXTERNAL_CREATE_SQL = f"""
CREATE VIRTUAL TABLE genes_fts USING fts5(
    gene_id,
    content,
    complement,
    content='{FTS_SOURCE_VIEW}',
    content_rowid='rowid'
)
"""


def fts5_is_external_content(cur: sqlite3.Cursor) -> bool:
    """True if ``genes_fts`` exists in the external-content form."""
    try:
        row = cur.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'genes_fts'"
        ).fetchone()
    except Exception:
        log.warning("could not read genes_fts form", exc_info=True)
        return False
    if not row or not row[0]:
        return False
    return "content=" in row[0].replace('"', "'").replace(" ", "")


def fts5_index_row_count(cur: sqlite3.Cursor) -> Optional[int]:
    """Rows actually present in the FTS *index* (external form only).

    On an external-content table ``SELECT COUNT(*) FROM genes_fts`` is a
    full scan of the backing VIEW — it always equals the genes count and
    says nothing about index membership. The ``genes_fts_docsize`` shadow
    (present at the default columnsize=1) has exactly one row per indexed
    document, so it is the index-side count. Returns None when the shadow
    is unreadable (drift heal is skipped rather than guessed at).
    """
    try:
        return int(
            cur.execute("SELECT COUNT(*) FROM genes_fts_docsize").fetchone()[0]
        )
    except Exception:
        log.warning("genes_fts_docsize unreadable — skipping drift check",
                    exc_info=True)
        return None


def _create_fts5_external(cur: sqlite3.Cursor, conn: sqlite3.Connection) -> None:
    """Create the external-content form (new stores)."""
    cur.execute(FTS_SOURCE_VIEW_SQL)
    cur.execute(FTS_EXTERNAL_CREATE_SQL)
    # A brand-new DB has zero genes; a DB whose FTS table went missing
    # (crash, manual drop) may have many — 'rebuild' repopulates the
    # index from the backing view in one pass.
    gene_count = cur.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
    if gene_count:
        cur.execute("INSERT INTO genes_fts(genes_fts) VALUES ('rebuild')")
        log.info("FTS5 external-content index built: %d genes", gene_count)
    conn.commit()


def _sync_fts5_external(cur: sqlite3.Cursor, conn: sqlite3.Connection) -> None:
    """Incremental open-time sync for an existing external-content store."""
    cur.execute(FTS_SOURCE_VIEW_SQL)  # heal a manually dropped view
    gene_count = cur.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
    fts_count = fts5_index_row_count(cur)
    if fts_count is None:
        return
    delta = gene_count - fts_count
    if delta > 0:
        # Back-fill rows the index is missing (e.g. a soft-failed FTS
        # insert whose gene row still committed). rowid keys both sides.
        cur.execute(
            f"INSERT INTO genes_fts(rowid, gene_id, content, complement) "
            f"SELECT v.rowid, v.gene_id, v.content, v.complement "
            f"FROM {FTS_SOURCE_VIEW} v "
            f"WHERE NOT EXISTS ("
            f"  SELECT 1 FROM genes_fts_docsize d WHERE d.id = v.rowid)"
        )
        conn.commit()
        log.info(
            "FTS5 incremental sync (external): +%d genes (total: %d)",
            delta, gene_count,
        )
    elif delta < 0:
        # Orphaned index entries (genes deleted without the index delete).
        # A plain DELETE is NOT legal on an external-content table and the
        # original token streams are gone with the genes rows, so the only
        # sound repair is a full 'rebuild'. Small orphan counts are
        # harmless at query time (gene_id resolves to NULL through the
        # view and is filtered downstream) — same policy as the legacy
        # form below.
        orphan_ratio = -delta / max(gene_count, 1)
        if orphan_ratio < 0.05:
            log.info(
                "FTS5 (external) has %d orphan index entries (%.2f%% of %d "
                "genes); leaving as-is (harmless at query time)",
                -delta, orphan_ratio * 100, gene_count,
            )
        else:
            from .indexes import rebuild_external_fts
            rebuild_external_fts(cur)
            conn.commit()
            log.info("FTS5 (external) rebuild: removed %d orphan entries", -delta)


def _create_fts5(cur: sqlite3.Cursor, conn: sqlite3.Connection) -> bool:
    """Create and incrementally sync the FTS5 index.  Returns fts_available.

    Three shapes (issue #338):
      - no ``genes_fts`` yet        -> create the external-content form
      - existing external-content   -> incremental sync, external discipline
      - existing legacy contentful  -> incremental sync, legacy discipline
        (NEVER force-migrated at open; that is the offline migration
        script's job)
    """
    try:
        exists = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'genes_fts'"
        ).fetchone() is not None

        if not exists:
            try:
                _create_fts5_external(cur, conn)
            except Exception:
                # External-content over a VIEW needs SQLite >= 3.34; fall
                # back to the legacy contentful form on older builds.
                log.warning(
                    "external-content FTS5 create failed — falling back to "
                    "the legacy contentful form",
                    exc_info=True,
                )
                cur.execute("DROP TABLE IF EXISTS genes_fts")
                cur.execute(f"DROP VIEW IF EXISTS {FTS_SOURCE_VIEW}")
                cur.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS genes_fts "
                    "USING fts5(gene_id, content, complement)"
                )

        # fts5vocab "instance" shadow over genes_fts — one row per
        # (term, doc, col, offset) occurrence. Built for the cross-shard
        # global-IDF BM25 re-score (#182), which was removed in #593 PR F;
        # kept so new stores keep the same schema. Zero storage (a view
        # over the FTS index). Idempotent.
        try:
            cur.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS genes_fts_vocab "
                "USING fts5vocab(genes_fts, instance)"
            )
        except Exception:
            # fts5vocab unavailable on this SQLite build — the rescore
            # soft-fails to the scalar path, so this is non-fatal.
            log.warning(
                "fts5vocab unavailable — global-IDF rescore will fall back",
                exc_info=True,
            )

        if fts5_is_external_content(cur):
            _sync_fts5_external(cur, conn)
            return True

        # ── Legacy contentful form below (pre-#338 behaviour, unchanged) ──
        # Incremental FTS5 sync -- only add missing documents, don't rebuild
        gene_count = cur.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
        fts_count = cur.execute("SELECT COUNT(*) FROM genes_fts").fetchone()[0]
        delta = gene_count - fts_count
        if delta > 0:
            cur.execute(
                "INSERT INTO genes_fts(gene_id, content, complement) "
                "SELECT g.gene_id, "
                "  COALESCE(g.source_id,'') || ' ' || "
                "  COALESCE((SELECT GROUP_CONCAT(pi.tag_value, ' ') "
                "    FROM promoter_index pi WHERE pi.gene_id = g.gene_id), '') "
                "  || ' ' || g.content, "
                "  COALESCE(g.complement, '') "
                "FROM genes g "
                "WHERE g.gene_id NOT IN (SELECT gene_id FROM genes_fts)"
            )
            conn.commit()
            log.info("FTS5 incremental sync: +%d genes (total: %d)", delta, gene_count)
        elif delta < 0:
            # Orphan FTS5 entries are HARMLESS at query time: downstream
            # ``gene_id`` joins return NULL for missing rows and the orphan
            # is filtered out before delivery. The previous cleanup used
            # ``WHERE gene_id NOT IN (SELECT gene_id FROM genes)`` which is
            # an O(N*M) correlated subquery — on a 850K-gene sharded fixture
            # (105 shards averaged ~8K genes each, ~40 orphans per shard) it
            # pegged a single core for 5-10 minutes PER SHARD on cold-cache,
            # blocking the daemon's first /fingerprint response for hours.
            # Skip cleanup entirely when orphans are <5% of gene_count
            # (statistical noise); use an indexed NOT EXISTS for the rare
            # significant-drift case.
            orphan_ratio = -delta / max(gene_count, 1)
            if orphan_ratio < 0.05:
                log.info(
                    "FTS5 has %d orphan entries (%.2f%% of %d genes); "
                    "leaving as-is (harmless at query time)",
                    -delta, orphan_ratio * 100, gene_count,
                )
            else:
                cur.execute(
                    "DELETE FROM genes_fts "
                    "WHERE NOT EXISTS ("
                    "  SELECT 1 FROM genes "
                    "  WHERE genes.gene_id = genes_fts.gene_id"
                    ")"
                )
                conn.commit()
                log.info("FTS5 cleanup: removed %d orphan entries", -delta)
        return True
    except Exception:
        log.warning(
            "FTS5 not available -- content search disabled",
            exc_info=True,
        )
        return False


# ---------------------------------------------------------------------------
# Session registry schema (federation layers)
# ---------------------------------------------------------------------------

def ensure_registry_schema(
    cur: sqlite3.Cursor,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """Create session registry tables + indexes. Idempotent.

    Implements the 4-layer federated identity model (see
    docs/FEDERATION_LOCAL.md):
        - orgs:              top-level tenant (org/team)
        - parties:           devices (PCs) belonging to an org
        - participants:      humans (users) on a device
        - agents:            AI personas working on a user's behalf
        - gene_attribution:  4-axis attribution row per document

    Each layer is independently queryable so we can answer
    "what did Laude on gandalf, on max's behalf, in SwiftWing21, do?"
    with a single composite filter.

    Schema is additive: pre-2026-04-12 databases auto-upgrade via
    IF NOT EXISTS table creates and ALTER ADD COLUMN for new fields
    on existing tables.
    """
    # -- Layer 1: orgs (top-level tenant) --------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS orgs (
        org_id         TEXT PRIMARY KEY,
        display_name   TEXT NOT NULL,
        trust_domain   TEXT NOT NULL DEFAULT 'local',
        created_at     REAL NOT NULL,
        metadata       TEXT
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_orgs_trust_domain "
        "ON orgs(trust_domain)"
    )
    cur.execute(
        "INSERT OR IGNORE INTO orgs "
        "(org_id, display_name, trust_domain, created_at) "
        "VALUES ('local', 'Local Org (default)', 'local', ?)",
        (clock.now(),),
    )

    cur.execute("""
    CREATE TABLE IF NOT EXISTS parties (
        party_id      TEXT PRIMARY KEY,
        display_name  TEXT NOT NULL,
        trust_domain  TEXT NOT NULL DEFAULT 'local',
        created_at    REAL NOT NULL,
        metadata      TEXT
    )
    """)
    for col in ("org_id", "timezone"):
        try:
            if col == "org_id":
                cur.execute(
                    "ALTER TABLE parties ADD COLUMN org_id TEXT "
                    "REFERENCES orgs(org_id)"
                )
            else:
                cur.execute(f"ALTER TABLE parties ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_parties_trust_domain "
        "ON parties(trust_domain)"
    )

    cur.execute("""
    CREATE TABLE IF NOT EXISTS participants (
        participant_id   TEXT PRIMARY KEY,
        party_id         TEXT NOT NULL REFERENCES parties(party_id),
        handle           TEXT NOT NULL,
        workspace        TEXT,
        pid              INTEGER,
        started_at       REAL NOT NULL,
        last_heartbeat   REAL NOT NULL,
        status           TEXT NOT NULL DEFAULT 'active',
        capabilities     TEXT,
        metadata         TEXT
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_participants_party "
        "ON participants(party_id)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_participants_heartbeat "
        "ON participants(last_heartbeat)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_participants_handle "
        "ON participants(handle)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_participants_status "
        "ON participants(status)"
    )

    # Vendor + host axes for dashboard badges (added 2026-05-05).
    for col in ("agent_kind", "mcp_host"):
        try:
            cur.execute(f"ALTER TABLE participants ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass

    # Announce columns (added 2026-05-06).
    for col in ("ide_detected", "ide_detection_via", "model_id"):
        try:
            cur.execute(f"ALTER TABLE participants ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass

    # -- Layer 4: agents (AI personas under a participant) ---------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS agents (
        agent_id        TEXT PRIMARY KEY,
        participant_id  TEXT NOT NULL
                        REFERENCES participants(participant_id) ON DELETE CASCADE,
        handle          TEXT NOT NULL,
        kind            TEXT,
        created_at      REAL NOT NULL,
        last_seen_at    REAL,
        metadata        TEXT,
        UNIQUE (participant_id, handle)
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agents_participant "
        "ON agents(participant_id)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agents_handle "
        "ON agents(handle)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agents_kind "
        "ON agents(kind)"
    )

    cur.execute("""
    CREATE TABLE IF NOT EXISTS gene_attribution (
        gene_id         TEXT PRIMARY KEY
                        REFERENCES genes(gene_id) ON DELETE CASCADE,
        party_id        TEXT NOT NULL
                        REFERENCES parties(party_id),
        participant_id  TEXT
                        REFERENCES participants(participant_id) ON DELETE SET NULL,
        authored_at     REAL NOT NULL
    )
    """)
    for alter_sql in (
        "ALTER TABLE gene_attribution ADD COLUMN org_id TEXT "
        "REFERENCES orgs(org_id)",
        "ALTER TABLE gene_attribution ADD COLUMN agent_id TEXT "
        "REFERENCES agents(agent_id) ON DELETE SET NULL",
        "ALTER TABLE gene_attribution ADD COLUMN authored_tz TEXT",
    ):
        try:
            cur.execute(alter_sql)
        except sqlite3.OperationalError:
            pass

    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_attribution_party_time "
        "ON gene_attribution(party_id, authored_at DESC)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_attribution_participant_time "
        "ON gene_attribution(participant_id, authored_at DESC)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_attribution_org_time "
        "ON gene_attribution(org_id, authored_at DESC)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_attribution_agent_time "
        "ON gene_attribution(agent_id, authored_at DESC)"
    )

    # hitl_events
    cur.execute("""
    CREATE TABLE IF NOT EXISTS hitl_events (
        event_id                   TEXT PRIMARY KEY,
        party_id                   TEXT NOT NULL
                                   REFERENCES parties(party_id),
        participant_id             TEXT
                                   REFERENCES participants(participant_id) ON DELETE SET NULL,
        ts                         REAL NOT NULL,

        pause_type                 TEXT NOT NULL,
        task_context               TEXT,
        resolved_without_operator  INTEGER NOT NULL DEFAULT 0,

        operator_tone_uncertainty  REAL,
        operator_risk_keywords     TEXT,
        time_since_last_risk_event REAL,
        recoverability_signal      TEXT,

        genome_total_genes         INTEGER,
        genome_hetero_count        INTEGER,
        cold_cache_size            INTEGER,

        metadata                   TEXT
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_hitl_party_time "
        "ON hitl_events(party_id, ts DESC)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_hitl_participant_time "
        "ON hitl_events(participant_id, ts DESC)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_hitl_pause_type "
        "ON hitl_events(pause_type)"
    )

    # CWoLa label log
    cur.execute("""
    CREATE TABLE IF NOT EXISTS cwola_log (
        retrieval_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ts                 REAL    NOT NULL,
        session_id         TEXT,
        party_id           TEXT,
        query              TEXT,
        tier_features      TEXT,
        top_gene_id        TEXT,
        bucket             TEXT,
        bucket_assigned_at REAL,
        requery_delta_s    REAL,
        query_sema         TEXT,
        top_candidate_sema TEXT
    )
    """)
    for _alter in (
        "ALTER TABLE cwola_log ADD COLUMN query_sema TEXT",
        "ALTER TABLE cwola_log ADD COLUMN top_candidate_sema TEXT",
    ):
        try:
            cur.execute(_alter)
        except sqlite3.OperationalError:
            pass
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_cwola_session_time "
        "ON cwola_log(session_id, ts)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_cwola_bucket "
        "ON cwola_log(bucket)"
    )

    # session_delivery_log
    cur.execute("""
    CREATE TABLE IF NOT EXISTS session_delivery_log (
        delivery_id     INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id      TEXT NOT NULL,
        gene_id         TEXT NOT NULL,
        retrieval_id    INTEGER,
        delivered_at    REAL NOT NULL,
        content_hash    TEXT,
        mode            TEXT
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_sdl_session_gene "
        "ON session_delivery_log(session_id, gene_id)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_sdl_session_time "
        "ON session_delivery_log(session_id, delivered_at)"
    )

    # harmonic_links (Sprint 4)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS harmonic_links (
        gene_id_a  TEXT NOT NULL,
        gene_id_b  TEXT NOT NULL,
        weight     REAL NOT NULL,
        updated_at REAL NOT NULL,
        source     TEXT NOT NULL DEFAULT 'co_retrieved',
        co_count   INTEGER NOT NULL DEFAULT 0,
        miss_count REAL NOT NULL DEFAULT 0.0,
        created_at REAL,
        PRIMARY KEY (gene_id_a, gene_id_b)
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_harmonic_source "
        "ON harmonic_links(source)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_harmonic_b "
        "ON harmonic_links(gene_id_b)"
    )

    # Stage 4: persisted threshold calibration
    cur.execute("""
    CREATE TABLE IF NOT EXISTS genome_calibration (
        key          TEXT PRIMARY KEY,
        value_json   TEXT NOT NULL,
        computed_at  REAL NOT NULL
    )
    """)
