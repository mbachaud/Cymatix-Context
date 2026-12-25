//! Building the search indexes beside a store (`storage/sidecars.py`,
//! `storage/tagidx.py`): `<store>.tagidx` for tags, `<store>.tantivy` for full
//! text. [`crate::sidecars`] reads them.

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime};

use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Value};

use crate::config::Config;
use crate::kernels::{bm25, tagidx};
use crate::pytext::round_to;
use crate::store::StoreError;
use crate::writer::Writer;

/// Megabytes the full-text build may use.
const HEAP_MB: usize = 512;
/// The last thing written into a full-text index: the build it belongs to.
const GEN_FILE: &str = ".cymatix_gen";
/// Output of a build that died is deleted after this long. A younger one may
/// belong to a build that still runs.
const LEFT_OVER: Duration = Duration::from_secs(6 * 3600);

/// What was built, under the names Python's report has.
#[derive(Debug, Clone, Default)]
pub struct SidecarReport {
    pub tagidx: Option<Value>,
    pub tantivy: Option<Value>,
    /// `(sidecar, error)`
    pub errors: Vec<(&'static str, String)>,
}

impl SidecarReport {
    pub fn to_json(&self) -> Value {
        let errors = self.errors.iter();
        let errors: Vec<_> = errors
            .map(|(sidecar, error)| json!({"sidecar": sidecar, "error": error}))
            .collect();
        json!({
            "tagidx": self.tagidx,
            "tantivy": self.tantivy,
            "skipped": null,
            "errors": errors,
        })
    }
}

/// Which indexes to build, and with how many threads.
#[derive(Debug, Clone, Copy)]
pub struct Which {
    pub tags: bool,
    pub text: bool,
    pub threads: usize,
}

impl Which {
    pub const BOTH: Which = Which {
        tags: true,
        text: true,
        threads: 4,
    };
}

/// Builds indexes for the store as it is now. The store works without them, so
/// a failure is only reported.
pub fn build_sidecars(
    writer: &Writer,
    store: &Path,
    config: &Config,
    which: Which,
) -> SidecarReport {
    let mut report = SidecarReport::default();
    let store = std::path::absolute(store).unwrap_or_else(|_| store.to_path_buf());
    remove_leftovers(&store);
    // One number for both, so that a write between them is noticed.
    let gen = match writer.write(if which.tags { next_gen } else { current_gen }) {
        Ok(gen) => gen,
        Err(e) => {
            let sidecar = if which.tags { "tagidx" } else { "tantivy" };
            report.errors.push((sidecar, e.to_string()));
            return report;
        }
    };
    if which.tags {
        match build_tags(&store, gen) {
            Ok(built) => report.tagidx = Some(built),
            Err(e) => report.errors.push(("tagidx", e)),
        }
    }
    if which.text {
        let schema = &config.retrieval.tantivy_schema;
        match build_text(&store, gen, schema, which.threads) {
            Ok(built) => {
                report.tantivy = Some(built);
                forget_changes(writer, gen);
            }
            Err(e) => report.errors.push(("tantivy", e)),
        }
    }
    for (sidecar, error) in &report.errors {
        log::warn!("the index {sidecar} was not built: {error}");
    }
    report
}

/// Counts the builds. From here on the store notes every change.
fn next_gen(tx: &rusqlite::Transaction<'_>) -> Result<i64, StoreError> {
    let sql = "UPDATE tagidx_state SET gen = gen + 1, dirty = 0 WHERE id = 0 RETURNING gen";
    Ok(tx.query_row(sql, [], |row| row.get(0))?)
}

/// The last build's number, when nothing has changed since.
fn current_gen(tx: &rusqlite::Transaction<'_>) -> Result<i64, StoreError> {
    let sql = "SELECT gen FROM tagidx_state WHERE id = 0 AND dirty = 0 AND gen > 0 \
               AND NOT EXISTS (SELECT 1 FROM sidecar_delta WHERE gen >= tagidx_state.gen)";
    match tx.query_row(sql, [], |row| row.get(0)).optional()? {
        Some(gen) => Ok(gen),
        None => next_gen(tx),
    }
}

/// The changes up to build `gen` are in the index now.
fn forget_changes(writer: &Writer, gen: i64) {
    let sql = "DELETE FROM sidecar_delta WHERE gen < ?";
    if let Err(e) = writer.write(move |tx| Ok(tx.execute(sql, [gen])?)) {
        log::warn!("the log of changes keeps old entries, which does no harm: {e}");
    }
}

fn beside(store: &Path, suffix: &str) -> PathBuf {
    let mut name = store.as_os_str().to_owned();
    name.push(suffix);
    name.into()
}

fn text(path: &Path) -> Result<&str, String> {
    path.to_str()
        .ok_or_else(|| format!("{} is not valid Unicode", path.display()))
}

fn seconds(started: Instant) -> f64 {
    round_to(started.elapsed().as_secs_f64(), 2)
}

fn build_tags(store: &Path, gen: i64) -> Result<Value, String> {
    let started = Instant::now();
    let out = beside(store, ".tagidx");
    let new = Scratch(beside(
        store,
        &format!(".tagidx.tmp-{}", std::process::id()),
    ));
    let stats = tagidx::build(text(store)?, text(&new.0)?, gen)?;
    tagidx::release(Some(text(&out)?));
    install(&new.0, &out).map_err(|e| format!("cannot replace {}: {e}", out.display()))?;
    Ok(json!({
        "gen": gen,
        "n_docs": stats.n_docs,
        "n_tags": stats.n_tags,
        "n_postings": stats.n_postings,
        "n_skipped": stats.n_skipped,
        "bytes": stats.bytes,
        "seconds": seconds(started),
        "path": text(&out)?,
    }))
}

/// Windows refuses to replace a file that a question still reads, but lets it
/// be renamed. The old one is deleted when nobody reads it any more, now or
/// by a later build.
fn install(new: &Path, out: &Path) -> std::io::Result<()> {
    match std::fs::rename(new, out) {
        Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => {
            let nanos = SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .map_or(0, |d| d.as_nanos());
            let aside = beside(out, &format!(".old-{}-{nanos}", std::process::id()));
            std::fs::rename(out, &aside)?;
            if let Err(e) = std::fs::rename(new, out) {
                std::fs::rename(&aside, out)?;
                return Err(e);
            }
        }
        done => done?,
    }
    for old in files_like(out, &[".old-"]) {
        let _ = std::fs::remove_file(old);
    }
    Ok(())
}

fn build_text(store: &Path, gen: i64, schema: &str, threads: usize) -> Result<Value, String> {
    let started = Instant::now();
    let out = beside(store, ".tantivy");
    let new = Scratch(beside(
        store,
        &format!(".tantivy.tmp-{}", std::process::id()),
    ));
    let old = Scratch(beside(
        store,
        &format!(".tantivy.old-{}", std::process::id()),
    ));
    remove(&new.0);
    remove(&old.0);
    let version = bm25::SchemaVersion::parse(schema)?;
    let (documents, _) =
        bm25::build_from_sqlite(text(store)?, text(&new.0)?, threads, HEAP_MB, version)?;
    std::fs::write(new.0.join(GEN_FILE), format!("{gen}\n")).map_err(|e| e.to_string())?;
    swap(&new.0, &out, &old.0)?;
    Ok(json!({
        "gen": gen,
        "n_docs": documents,
        "seconds": seconds(started),
        "path": text(&out)?,
        "schema": schema,
    }))
}

/// Windows refuses while anyone has a file of the old index open. A question
/// or a virus scan is over in a moment; an older server is not.
fn swap(new: &Path, out: &Path, old: &Path) -> Result<(), String> {
    let mut tries = 20;
    loop {
        match bm25::swap_dir(text(new)?, text(out)?, text(old)?) {
            Err(_) if tries > 1 && new.is_dir() => {
                tries -= 1;
                std::thread::sleep(Duration::from_millis(100));
            }
            done => return done,
        }
    }
}

/// A file or folder that is gone in the end.
struct Scratch(PathBuf);

impl Drop for Scratch {
    fn drop(&mut self) {
        remove(&self.0);
    }
}

fn remove(path: &Path) {
    let done = match path.is_dir() {
        true => std::fs::remove_dir_all(path),
        false => std::fs::remove_file(path),
    };
    match done {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
            log::debug!("could not remove {}: {e}", path.display());
        }
        _ => {}
    }
}

/// Files and folders next to `path` whose name is its name and one of
/// `endings` and more.
fn files_like(path: &Path, endings: &[&str]) -> Vec<PathBuf> {
    let (Some(folder), Some(name)) = (path.parent(), path.file_name()) else {
        return Vec::new();
    };
    let name = name.to_string_lossy();
    let starts: Vec<String> = endings.iter().map(|e| format!("{name}{e}")).collect();
    let files = std::fs::read_dir(folder).into_iter().flatten().flatten();
    files
        .filter(|file| {
            let name = file.file_name();
            let name = name.to_string_lossy();
            starts.iter().any(|start| name.starts_with(start))
        })
        .map(|file| file.path())
        .collect()
}

fn remove_leftovers(store: &Path) {
    for index in [".tantivy", ".tagidx"] {
        for path in files_like(&beside(store, index), &[".tmp-", ".old-"]) {
            let changed = path.metadata().and_then(|m| m.modified());
            if changed.is_ok_and(|at| at.elapsed().unwrap_or_default() > LEFT_OVER) {
                remove(&path);
            }
        }
    }
}

// -- Building again after changes (`storage/sidecar_refresh.py`) -------------

/// The full-text index is built again once this many documents changed, or
/// this share of the store.
const CHANGED_DOCUMENTS: f64 = 1000.0;
const CHANGED_SHARE: f64 = 0.10;
/// Changes that never pause cannot put off a due full-text build for longer
/// than this many quiet times. (A tag index needs a quiet store, so it waits.)
const MAX_WAITS: f64 = 20.0;
/// Between two builds it rests for this many times as long as the last took,
/// and at least this many seconds; for longer after a failure.
const REST_FACTOR: f64 = 10.0;
const REST: f64 = 30.0;
const REST_AFTER_FAILURE: f64 = 60.0;

/// Builds the indexes that exist again once changes have paused. It never
/// makes the first one: whether a store has them is the operator's choice.
/// Until then answers are right as well: tags are read from the store, and
/// changed documents are searched in memory.
pub struct Refresher {
    /// Seconds without a change.
    quiet: f64,
    seen: Option<Marker>,
    quiet_since: f64,
    due_since: Option<f64>,
    not_before: f64,
}

/// Moves with every change: the newest entry of the log, `gen`, `dirty`.
type Marker = (i64, i64, i64);

struct Need {
    tags: bool,
    text: bool,
    marker: Marker,
}

impl Refresher {
    /// `None` when the settings turn it off.
    pub fn new(config: &Config) -> Option<Self> {
        let ingestion = &config.ingestion;
        let quiet = ingestion.sidecar_refresh_quiet_s;
        (ingestion.build_sidecars_on_ingest && quiet > 0.0).then_some(Self {
            quiet,
            seen: None,
            quiet_since: 0.0,
            due_since: None,
            not_before: f64::NEG_INFINITY,
        })
    }

    /// How long to wait between two looks.
    pub fn pause(&self) -> Duration {
        Duration::from_secs_f64((self.quiet / 3.0).clamp(0.5, 5.0))
    }

    /// One look at the store, at `now` seconds on any clock that only goes
    /// forward. The report, when it built something.
    pub fn tick(
        &mut self,
        writer: &Writer,
        store: &Path,
        config: &Config,
        now: f64,
    ) -> Option<SidecarReport> {
        let need = match need(store) {
            Ok(need) => need.filter(|need| need.tags || need.text),
            Err(e) => {
                log::debug!("cannot see whether the indexes are current: {e}");
                return None;
            }
        };
        let Some(need) = need else {
            (self.seen, self.due_since) = (None, None);
            return None;
        };
        if self.seen != Some(need.marker) {
            (self.seen, self.quiet_since) = (Some(need.marker), now);
        }
        let due_since = *self.due_since.get_or_insert(now);
        let is_quiet = now - self.quiet_since >= self.quiet;
        let is_overdue = need.text && now - due_since >= MAX_WAITS * self.quiet;
        if now < self.not_before || !(is_quiet || is_overdue) {
            return None;
        }
        let started = Instant::now();
        // A new full-text build gets a new number, which the tag index has to
        // have as well.
        let which = Which {
            tags: beside(store, ".tagidx").is_file(),
            text: need.text,
            threads: 2,
        };
        let report = build_sidecars(writer, store, config, which);
        let took = started.elapsed().as_secs_f64();
        let rest = match report.errors.is_empty() {
            true => REST,
            false => REST_AFTER_FAILURE,
        };
        self.not_before = now + took + rest.max(REST_FACTOR * took);
        (self.seen, self.due_since) = (None, None);
        log::info!("built the search indexes again in {took:.1} s");
        Some(report)
    }
}

/// `None` for a store without indexes.
fn need(store: &Path) -> rusqlite::Result<Option<Need>> {
    let tag_gen = tag_gen(&beside(store, ".tagidx"));
    let text_gen = text_gen(&beside(store, ".tantivy"));
    if tag_gen.is_none() && text_gen.is_none() {
        return Ok(None);
    }
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(store, flags)?;
    conn.busy_timeout(Duration::from_secs(5))?;
    let number = |sql: &str| conn.query_row(sql, [], |row| row.get::<_, i64>(0));
    let gen = number("SELECT gen FROM tagidx_state WHERE id = 0")?;
    let dirty = number("SELECT dirty FROM tagidx_state WHERE id = 0")?;
    let newest = number("SELECT COALESCE(MAX(seq), 0) FROM sidecar_delta")?;
    let text = match text_gen {
        None => false,
        Some(built) => {
            let tracked = number("SELECT tracked_from FROM sidecar_delta_state WHERE id = 0")?;
            let documents = number("SELECT COALESCE(MAX(rowid), 0) FROM genes")?;
            let limit = CHANGED_DOCUMENTS.min(documents as f64 * CHANGED_SHARE);
            let limit = (limit as i64).max(1);
            let changed: i64 = conn.query_row(
                "SELECT COUNT(*) FROM (SELECT DISTINCT gene_id FROM sidecar_delta \
                 WHERE gen >= ? LIMIT ?)",
                [built, limit],
                |row| row.get(0),
            )?;
            built < tracked || changed >= limit
        }
    };
    Ok(Some(Need {
        tags: tag_gen.is_some_and(|built| dirty != 0 || built != gen),
        text,
        marker: (newest, gen, dirty),
    }))
}

/// The build a tag index says it is, 0 when it cannot be read; `None` without
/// one.
fn tag_gen(index: &Path) -> Option<i64> {
    use std::io::Read;
    let mut head = [0u8; 24];
    let mut file = std::fs::File::open(index).ok()?;
    let read = file.read_exact(&mut head);
    let gen = i64::from_le_bytes(head[16..].try_into().expect("eight bytes"));
    Some(read.map_or(0, |()| gen))
}

/// The same for a full-text index. One without a number is left alone.
fn text_gen(index: &Path) -> Option<i64> {
    let stamp = index.join(GEN_FILE);
    let gen = stamp.is_file().then(|| std::fs::read_to_string(stamp))?;
    Some(
        gen.ok()
            .and_then(|gen| gen.trim().parse().ok())
            .unwrap_or(0),
    )
}
