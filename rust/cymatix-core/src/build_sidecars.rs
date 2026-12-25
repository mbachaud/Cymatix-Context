//! Building the search indexes beside a store (`storage/sidecars.py`,
//! `storage/tagidx.py`): `<store>.tagidx` for tags, `<store>.tantivy` for full
//! text. [`crate::sidecars`] reads them.

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime};

use serde_json::{json, Value};

use crate::config::Config;
use crate::kernels::{bm25, tagidx};
use crate::pytext::round_to;
use crate::store::StoreError;
use crate::writer::Writer;

/// Threads and megabytes the full-text build may use.
const THREADS: usize = 4;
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

/// Builds both indexes for the store as it is now. The store works without
/// them, so a failure is only reported.
pub fn build_sidecars(writer: &Writer, store: &Path, config: &Config) -> SidecarReport {
    let mut report = SidecarReport::default();
    let store = std::path::absolute(store).unwrap_or_else(|_| store.to_path_buf());
    remove_leftovers(&store);
    // One number for both, so that a write between them is noticed.
    let gen = match writer.write(next_gen) {
        Ok(gen) => gen,
        Err(e) => {
            report.errors.push(("tagidx", e.to_string()));
            return report;
        }
    };
    match build_tags(&store, gen) {
        Ok(built) => report.tagidx = Some(built),
        Err(e) => report.errors.push(("tagidx", e)),
    }
    match build_text(&store, gen, &config.retrieval.tantivy_schema) {
        Ok(built) => {
            report.tantivy = Some(built);
            forget_changes(writer, gen);
        }
        Err(e) => report.errors.push(("tantivy", e)),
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

fn build_text(store: &Path, gen: i64, schema: &str) -> Result<Value, String> {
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
        bm25::build_from_sqlite(text(store)?, text(&new.0)?, THREADS, HEAP_MB, version)?;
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
