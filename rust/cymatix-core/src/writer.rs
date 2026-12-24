//! The one thread that writes to the store.
//!
//! It owns the only writable connection. Everyone else hands it a job, which
//! runs in a transaction of its own: all of it is stored, or nothing.

use std::collections::HashSet;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::Path;
use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::sync::{Mutex, PoisonError};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use rusqlite::{Connection, OpenFlags, Transaction, TransactionBehavior};

use crate::config::Config;
use crate::store::StoreError;

/// `helpers._CHECKPOINT_INTERVAL`
const CHECKPOINT_EVERY: Duration = Duration::from_secs(60);
/// The size (64 MB) from which the log is started over, and that SQLite cuts
/// it to by itself.
const LOG_LIMIT: i64 = 67_108_864;
/// How long starting it over waits for open questions. Those that learn wait
/// for the writer meanwhile.
const LOG_WAIT: Duration = Duration::from_secs(2);
/// Part of the ten seconds in which the server stops. The launcher does not
/// wait that long: it kills after three, on Windows at once. What was
/// committed survives that.
const CLOSE_WITHIN: Duration = Duration::from_secs(5);

/// What a store must have before anything is written to it. Python adds all of
/// it to an older store when it opens one.
const TABLES: [(&str, &str); 18] = [
    (
        "genes",
        "gene_id content complement codons promoter epigenetics chromatin is_fragment embedding \
         source_id repo_root source_kind observed_at mtime content_hash volatility_class \
         authority_class support_span last_verified_at version supersedes key_values \
         embedding_dense embedding_dense_v2 compression_tier last_seen live_truth_score",
    ),
    ("genes_fts", "gene_id content complement"),
    ("promoter_index", "gene_id tag_type tag_value"),
    ("entity_graph", "entity gene_id"),
    ("filename_index", "filename_stem gene_id"),
    (
        "gene_relations",
        "gene_id_a gene_id_b relation confidence updated_at",
    ),
    (
        "harmonic_links",
        "gene_id_a gene_id_b weight updated_at source co_count miss_count created_at",
    ),
    (
        "health_log",
        "timestamp query ellipticity coverage density freshness genes_expressed genes_available \
         status",
    ),
    (
        "cwola_log",
        "retrieval_id ts session_id party_id query tier_features top_gene_id bucket \
         bucket_assigned_at requery_delta_s query_sema top_candidate_sema",
    ),
    (
        "session_delivery_log",
        "delivery_id session_id gene_id retrieval_id delivered_at content_hash mode",
    ),
    (
        "orgs",
        "org_id display_name trust_domain created_at metadata",
    ),
    (
        "parties",
        "party_id display_name trust_domain created_at metadata org_id timezone",
    ),
    (
        "participants",
        "participant_id party_id handle workspace pid started_at last_heartbeat status \
         capabilities metadata agent_kind mcp_host ide_detected ide_detection_via model_id",
    ),
    (
        "gene_attribution",
        "gene_id party_id participant_id authored_at org_id agent_id authored_tz",
    ),
    (
        "hitl_events",
        "event_id party_id participant_id ts pause_type task_context resolved_without_operator \
         operator_tone_uncertainty operator_risk_keywords time_since_last_risk_event \
         recoverability_signal genome_total_genes genome_hetero_count cold_cache_size metadata",
    ),
    ("tagidx_state", "id gen dirty"),
    ("tag_clean_gen", "id n"),
    ("sidecar_delta", "seq gen gene_id"),
];

/// Without these a write would leave the search indexes wrong and unnoticed.
const TRIGGERS: [&str; 15] = [
    "trg_sidecar_delta_del",
    "trg_sidecar_delta_ins",
    "trg_sidecar_delta_upd",
    "trg_tag_gen_genes_del",
    "trg_tag_gen_genes_ins",
    "trg_tag_gen_genes_upd",
    "trg_tag_gen_promoter_del",
    "trg_tag_gen_promoter_ins",
    "trg_tag_gen_promoter_upd",
    "trg_tagidx_genes_del",
    "trg_tagidx_genes_ins",
    "trg_tagidx_genes_upd",
    "trg_tagidx_promoter_del",
    "trg_tagidx_promoter_ins",
    "trg_tagidx_promoter_upd",
];

#[derive(Clone, Copy, Debug)]
pub enum Checkpoint {
    /// Moves what it can without waiting for anyone.
    Passive,
    /// The one made every minute: as `Passive`, and starts a long log over.
    Routine,
    /// Moves everything and empties the log.
    Truncate,
}

type Job = Box<dyn FnOnce(&mut Connection) + Send>;

pub struct Writer {
    /// `None` once closed.
    jobs: Mutex<Option<Sender<Job>>>,
    thread: Mutex<Option<JoinHandle<()>>>,
}

/// What the writer does once a minute, besides a checkpoint.
type Upkeep = Box<dyn Fn(&Transaction<'_>) -> Result<(), StoreError> + Send>;

impl Writer {
    pub fn open(path: &Path, config: &Config) -> Result<Self, StoreError> {
        Self::with_upkeep(path, config, Box::new(|_| Ok(())))
    }

    pub fn with_upkeep(path: &Path, config: &Config, upkeep: Upkeep) -> Result<Self, StoreError> {
        let failed = |reason: String| StoreError::Open {
            path: path.to_path_buf(),
            reason,
        };
        let conn = connect(path, config).map_err(|e| failed(e.to_string()))?;
        let missing = missing(&conn).map_err(|e| failed(e.to_string()))?;
        if let Some(missing) = missing {
            return Err(failed(format!(
                "it was made by an older version and has no {missing}. Open it once with Python \
                 (cymatix-server) to bring it up to date, or serve it with --read-only"
            )));
        }
        settings(&conn, config).map_err(|e| failed(e.to_string()))?;
        let (jobs, waiting) = mpsc::channel();
        let thread = std::thread::Builder::new()
            .name("cymatix-writer".into())
            .spawn(move || work(conn, &waiting, &upkeep))
            .map_err(|e| failed(format!("no thread to write with: {e}")))?;
        Ok(Self {
            jobs: Mutex::new(Some(jobs)),
            thread: Mutex::new(Some(thread)),
        })
    }

    /// Runs `job` in one transaction on the writer thread and waits for the
    /// commit.
    pub fn write<T: Send + 'static>(
        &self,
        job: impl FnOnce(&Transaction<'_>) -> Result<T, StoreError> + Send + 'static,
    ) -> Result<T, StoreError> {
        self.ask(move |conn| in_transaction(conn, job))
    }

    /// Like [`Writer::write`], without waiting. A failure is only logged.
    pub fn submit(
        &self,
        job: impl FnOnce(&Transaction<'_>) -> Result<(), StoreError> + Send + 'static,
    ) {
        let sent = self.send(Box::new(move |conn| {
            if let Err(e) = in_transaction(conn, job) {
                log::warn!("a write in the background failed: {e}");
            }
        }));
        if let Err(e) = sent {
            log::warn!("a write in the background was dropped: {e}");
        }
    }

    pub fn checkpoint(&self, mode: Checkpoint) -> Result<(), StoreError> {
        self.ask(move |conn| checkpoint(conn, mode))
    }

    /// Finishes the queued jobs, moves everything into the store and stops,
    /// or gives up after a few seconds.
    pub fn close(&self) {
        self.close_within(CLOSE_WITHIN);
    }

    /// `false` when that took too long. The thread then goes on for as long
    /// as the program does; a job that is cut off leaves nothing behind.
    pub fn close_within(&self, limit: Duration) -> bool {
        drop(lock(&self.jobs).take());
        let Some(thread) = lock(&self.thread).take() else {
            return true;
        };
        let started = Instant::now();
        while !thread.is_finished() {
            if started.elapsed() >= limit {
                log::warn!("closing the store took too long; waiting writes may be lost");
                return false;
            }
            std::thread::sleep(Duration::from_millis(2));
        }
        let _ = thread.join();
        true
    }

    fn ask<T: Send + 'static>(
        &self,
        job: impl FnOnce(&mut Connection) -> Result<T, StoreError> + Send + 'static,
    ) -> Result<T, StoreError> {
        let (reply, answer) = mpsc::sync_channel(1);
        self.send(Box::new(move |conn| {
            let _ = reply.send(job(conn));
        }))?;
        // The reply is dropped unsent only when the job panicked.
        answer
            .recv()
            .unwrap_or_else(|_| Err(StoreError::Write("it crashed".into())))
    }

    fn send(&self, job: Job) -> Result<(), StoreError> {
        let closed = || StoreError::Write("the store is closed".into());
        let jobs = lock(&self.jobs);
        let jobs = jobs.as_ref().ok_or_else(closed)?;
        jobs.send(job).map_err(|_| closed())
    }
}

impl Drop for Writer {
    fn drop(&mut self) {
        self.close();
    }
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The writer thread.
fn work(mut conn: Connection, jobs: &mpsc::Receiver<Job>, upkeep: &Upkeep) {
    let mut last = Instant::now();
    loop {
        let wait = CHECKPOINT_EVERY.saturating_sub(last.elapsed());
        match jobs.recv_timeout(wait) {
            Ok(job) => {
                // A transaction that is open when its job panics is rolled
                // back as it is dropped.
                if catch_unwind(AssertUnwindSafe(|| job(&mut conn))).is_err() {
                    log::error!("a write crashed; nothing of it was stored");
                }
            }
            Err(RecvTimeoutError::Timeout) => {}
            Err(RecvTimeoutError::Disconnected) => break,
        }
        if last.elapsed() >= CHECKPOINT_EVERY {
            if let Err(e) = in_transaction(&mut conn, |tx| upkeep(tx)) {
                log::warn!("the upkeep of the store failed: {e}");
            }
            if let Err(e) = checkpoint(&mut conn, Checkpoint::Routine) {
                log::warn!("a checkpoint failed: {e}");
            }
            last = Instant::now();
        }
    }
    if let Err(e) = checkpoint(&mut conn, Checkpoint::Truncate) {
        log::warn!("the last checkpoint failed; the next start repeats it: {e}");
    }
}

fn in_transaction<T>(
    conn: &mut Connection,
    job: impl FnOnce(&Transaction<'_>) -> Result<T, StoreError>,
) -> Result<T, StoreError> {
    // Taking the write lock at once means no other program can change what
    // this job has read before it writes.
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let done = job(&tx)?;
    tx.commit()?;
    Ok(done)
}

fn checkpoint(conn: &mut Connection, mode: Checkpoint) -> Result<(), StoreError> {
    match mode {
        Checkpoint::Passive => run_checkpoint(conn, "PASSIVE").map(drop),
        Checkpoint::Truncate => run_checkpoint(conn, "TRUNCATE").map(drop),
        Checkpoint::Routine => {
            let pages = run_checkpoint(conn, "PASSIVE")?;
            let page_size: i64 = conn.query_row("PRAGMA page_size", [], |row| row.get(0))?;
            if pages * page_size < LOG_LIMIT {
                return Ok(());
            }
            // SQLite starts the log over only while nobody reads it. Under
            // steady questions that never happens by itself, and the log
            // would grow for as long as they last.
            // A read of more than two seconds, or another program's, still
            // prevents it; the next minute tries again.
            let usual: i64 = conn.query_row("PRAGMA busy_timeout", [], |row| row.get(0))?;
            conn.busy_timeout(LOG_WAIT)?;
            let done = run_checkpoint(conn, "TRUNCATE");
            conn.pragma_update(None, "busy_timeout", usual)?;
            done.map(drop)
        }
    }
}

/// Returns how many pages the log holds.
fn run_checkpoint(conn: &Connection, mode: &str) -> Result<i64, StoreError> {
    let sql = format!("PRAGMA wal_checkpoint({mode})");
    let (is_blocked, pages): (bool, i64) =
        conn.query_row(&sql, [], |row| Ok((row.get(0)?, row.get(1)?)))?;
    if is_blocked {
        log::warn!("a checkpoint ({mode}) was cut short by someone reading the store");
    }
    Ok(pages)
}

fn connect(path: &Path, config: &Config) -> rusqlite::Result<Connection> {
    // Without the flag that creates a missing file.
    let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(path, flags)?;
    conn.busy_timeout(config.sqlite_memory.writer_wait)?;
    Ok(conn)
}

/// As `_open_writer_conn`.
fn settings(conn: &Connection, config: &Config) -> rusqlite::Result<()> {
    let synchronous = config.genome.synchronous.to_uppercase();
    let synchronous = match synchronous.as_str() {
        level @ ("OFF" | "NORMAL" | "FULL" | "EXTRA") => level,
        other => {
            log::warn!("[genome] synchronous = {other:?} is not a level SQLite has; using NORMAL");
            "NORMAL"
        }
    };
    conn.query_row("PRAGMA journal_mode = WAL", [], |_| Ok(()))?;
    conn.pragma_update(None, "synchronous", synchronous)?;
    conn.query_row(
        &format!("PRAGMA journal_size_limit = {LOG_LIMIT}"),
        [],
        |_| Ok(()),
    )?;
    conn.pragma_update(None, "cache_size", config.sqlite_memory.cache_size)?;
    conn.pragma_update(None, "mmap_size", config.sqlite_memory.mmap_size)?;
    // This build of SQLite enforces them unless told otherwise. Python's does
    // not, and replacing a document would delete who owns it.
    conn.pragma_update(None, "foreign_keys", "OFF")?;
    conn.set_prepared_statement_cache_capacity(64);
    Ok(())
}

/// The first table, column or trigger this store lacks.
fn missing(conn: &Connection) -> rusqlite::Result<Option<String>> {
    let names = |sql: &str, of: &[&str]| -> rusqlite::Result<HashSet<String>> {
        conn.prepare(sql)?
            .query_map(rusqlite::params_from_iter(of), |row| row.get(0))?
            .collect()
    };
    for (table, wanted) in TABLES {
        let columns = names("SELECT name FROM pragma_table_info(?)", &[table])?;
        if columns.is_empty() {
            return Ok(Some(format!("table {table}")));
        }
        if let Some(column) = wanted.split_whitespace().find(|c| !columns.contains(*c)) {
            return Ok(Some(format!("column {table}.{column}")));
        }
    }
    let triggers = names("SELECT name FROM sqlite_master WHERE type = 'trigger'", &[])?;
    let trigger = TRIGGERS.iter().find(|t| !triggers.contains(**t));
    Ok(trigger.map(|t| format!("trigger {t}")))
}
