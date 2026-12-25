//! Keeping the store in step with folders (`sync/worker.py`,
//! `sync/tracker.py`).
//!
//! A pass walks each folder. A file whose size and time are as they were is
//! not read. A changed file is ingested again, and the documents it no longer
//! holds are *released*; so are those of a file that is gone. A released
//! document that no other file holds is hidden from searches. One that another
//! file holds stays, and that file is ingested again, because a document names
//! only one source.
//!
//! Hiding keeps the text and everything that points at it.
//!
//! Nothing is touched under a folder that is missing, or when more files than
//! `max_delete_fraction` are gone at once: a drive that is not there looks
//! like that.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fs::Metadata;
use std::io::Read;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Instant, SystemTime};

use rusqlite::{params, params_from_iter, OptionalExtension, Transaction};
use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::chunk::{decode, Kind, Newlines};
use crate::config::SyncSettings;
use crate::ingest::{self, Ingestor, Item};
use crate::ownership;
use crate::store::{placeholders, StoreError};
use crate::upkeep::{live_documents, tombstone};
use crate::writer::Writer;

/// Python's tables, so that both engines can take over from each other.
const TABLES: &str = "
    CREATE TABLE IF NOT EXISTS sync_tracked (
        path TEXT PRIMARY KEY, root TEXT NOT NULL, sha256 TEXT NOT NULL, mtime REAL NOT NULL,
        size INTEGER NOT NULL, synced_at REAL NOT NULL, owned INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS idx_sync_tracked_root ON sync_tracked(root);
    CREATE TABLE IF NOT EXISTS sync_gene_owner (
        path TEXT NOT NULL, gene_id TEXT NOT NULL, PRIMARY KEY (path, gene_id));
    CREATE INDEX IF NOT EXISTS idx_sync_gene_owner_gene ON sync_gene_owner(gene_id);
    CREATE TABLE IF NOT EXISTS sync_lock (
        id INTEGER PRIMARY KEY CHECK (id = 1), holder TEXT NOT NULL, heartbeat_at REAL NOT NULL);
";

/// What one pass did.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct PassReport {
    pub started_at: f64,
    pub duration_s: f64,
    pub ingested: usize,
    pub unchanged: usize,
    pub tombstoned: usize,
    pub deleted: usize,
    /// Files ingested again because they hold a text another one gave up.
    pub restored: usize,
    /// Too big.
    pub skipped: usize,
    pub errors: usize,
    /// Left for the next pass.
    pub pending: usize,
    /// Too many files were gone to believe it.
    pub guard_tripped: bool,
    /// The program that keeps this store in step instead.
    pub lock_held_by: Option<String>,
}

/// What `GET /sync/status` tells.
#[derive(Debug, Clone, Serialize)]
pub struct Status {
    pub enabled: bool,
    pub roots: Vec<String>,
    pub missing_roots: Vec<String>,
    pub tracked: i64,
    pub guard_trips: usize,
    pub interval_s: f64,
    pub holder: String,
    pub last_pass: Option<PassReport>,
}

#[derive(Default)]
struct Past {
    last: Option<PassReport>,
    guard_trips: usize,
    missing: Vec<String>,
}

pub struct Sync {
    settings: SyncSettings,
    roots: Vec<PathBuf>,
    include: HashSet<String>,
    exclude: HashSet<String>,
    /// Who this is among the programs that share a store.
    holder: String,
    /// One pass at a time.
    running: Mutex<()>,
    past: Mutex<Past>,
    is_stopping: AtomicBool,
}

struct Tracked {
    sha256: String,
    mtime: f64,
    size: i64,
    /// What it holds is recorded.
    is_owned: bool,
}

/// One file as a pass found it.
struct Found {
    path: PathBuf,
    name: String,
    size: i64,
    mtime: f64,
}

/// What a pass remembers while it runs.
struct Pass<'a> {
    sync: &'a Sync,
    writer: &'a Writer,
    ingestor: &'a Ingestor,
    clock: &'a dyn Fn() -> f64,
    report: PassReport,
    /// Files it may still ingest.
    budget: i64,
    /// Gone from the folder that is walked right now.
    gone: Arc<HashSet<String>>,
    /// Ingested, or left for the next pass, in this folder.
    done: BTreeSet<String>,
    /// Files in `done` that could not be ingested after all.
    unrestored: HashSet<String>,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Sync {
    pub fn new(settings: &SyncSettings, writer: &Writer) -> Result<Self, StoreError> {
        writer.write(|tx| {
            tx.execute_batch(TABLES)?;
            // From before it was recorded which file holds what: such files
            // are ingested once more.
            let sql = "SELECT 1 FROM pragma_table_info('sync_tracked') WHERE name = 'owned'";
            if !tx.prepare(sql)?.exists([])? {
                tx.execute_batch(
                    "ALTER TABLE sync_tracked ADD COLUMN owned INTEGER NOT NULL DEFAULT 0",
                )?;
            }
            Ok(())
        })?;
        let host = gethostname::gethostname();
        Ok(Self {
            roots: settings.roots.iter().map(|root| resolved(root)).collect(),
            include: settings.include.iter().map(|e| e.to_lowercase()).collect(),
            exclude: settings.exclude.iter().cloned().collect(),
            holder: format!("{}:{}", host.to_string_lossy(), std::process::id()),
            settings: settings.clone(),
            running: Mutex::default(),
            past: Mutex::default(),
            is_stopping: AtomicBool::new(false),
        })
    }

    pub fn status(&self, tracked: i64) -> Status {
        let past = lock(&self.past);
        Status {
            enabled: true,
            roots: self.roots.iter().map(|root| name_of(root)).collect(),
            missing_roots: past.missing.clone(),
            tracked,
            guard_trips: past.guard_trips,
            interval_s: self.settings.interval_s,
            holder: self.holder.clone(),
            last_pass: past.last.clone(),
        }
    }

    /// One pass; another caller waits until a running one is over.
    /// `allow_mass_delete` says that the missing files are really gone.
    pub fn run_pass(
        &self,
        writer: &Writer,
        ingestor: &Ingestor,
        clock: &dyn Fn() -> f64,
        allow_mass_delete: bool,
    ) -> Result<PassReport, StoreError> {
        let _running = lock(&self.running);
        let since_1970 = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH);
        let mut pass = Pass {
            sync: self,
            writer,
            ingestor,
            clock,
            report: PassReport {
                started_at: since_1970.map_or(0.0, |d| d.as_secs_f64()),
                ..PassReport::default()
            },
            budget: self.settings.max_files_per_pass,
            gone: Arc::default(),
            done: BTreeSet::new(),
            unrestored: HashSet::new(),
        };
        pass.run(allow_mass_delete)?;
        let report = pass.report;
        lock(&self.past).last = Some(report.clone());
        Ok(report)
    }

    /// Ends a running pass after its current file, and lets others take over.
    pub fn stop(&self, writer: &Writer) {
        self.is_stopping.store(true, Ordering::Release);
        let holder = self.holder.clone();
        let sql = "DELETE FROM sync_lock WHERE id = 1 AND holder = ?";
        writer.submit(move |tx| {
            tx.execute(sql, [holder])?;
            Ok(())
        });
    }

    pub fn interval_s(&self) -> f64 {
        self.settings.interval_s
    }

    fn is_included(&self, name: &str) -> bool {
        let ending = Path::new(name).extension().and_then(|e| e.to_str());
        ending.is_some_and(|e| self.include.contains(&format!(".{}", e.to_lowercase())))
    }

    /// The files under `root`, folder by folder, by name.
    fn walk(&self, root: &Path) -> Vec<PathBuf> {
        let mut found = Vec::new();
        let mut folders = vec![root.to_path_buf()];
        while let Some(folder) = folders.pop() {
            let (mut files, mut inner) = (Vec::new(), Vec::new());
            for entry in std::fs::read_dir(&folder).into_iter().flatten().flatten() {
                let Ok(kind) = entry.file_type() else {
                    continue;
                };
                let name = entry.file_name().to_string_lossy().into_owned();
                // Links to folders are not followed: they can lead in a circle.
                if kind.is_dir() {
                    if !self.exclude.contains(&name) {
                        inner.push((name, entry.path()));
                    }
                } else if self.is_included(&name) && !(kind.is_symlink() && entry.path().is_dir()) {
                    files.push((name, entry.path()));
                }
            }
            files.sort();
            inner.sort();
            found.extend(files.into_iter().map(|(_, path)| path));
            folders.extend(inner.into_iter().rev().map(|(_, path)| path));
        }
        found
    }

    /// Whether a walk would come across the file. What is tracked outlives a
    /// change of the settings.
    fn is_in_scope(&self, path: &Path, root: Option<&str>) -> bool {
        let Some(root) = root.map(Path::new) else {
            return false;
        };
        let Ok(inside) = path.strip_prefix(root) else {
            return false;
        };
        let folders = inside.parent().into_iter().flat_map(Path::components);
        let is_excluded = |part: Component| {
            let name = part.as_os_str().to_string_lossy();
            self.exclude.contains(name.as_ref())
        };
        self.roots.iter().any(|known| known == root)
            && self.is_included(&name_of(path))
            && !folders.into_iter().any(is_excluded)
    }
}

impl Pass<'_> {
    fn run(&mut self, allow_mass_delete: bool) -> Result<(), StoreError> {
        let started = Instant::now();
        if let Some(holder) = self.claim()? {
            log::info!("no folder sync: the store is kept in step by {holder}");
            self.report.lock_held_by = Some(holder);
            return Ok(());
        }
        let mut missing = Vec::new();
        for root in &self.sync.roots {
            if root.is_dir() {
                self.sync_root(root, allow_mass_delete)?;
            } else {
                log::warn!(
                    "the folder {} is missing; nothing of it is touched",
                    root.display()
                );
                missing.push(name_of(root));
            }
        }
        lock(&self.sync.past).missing = missing;
        self.report.duration_s = started.elapsed().as_secs_f64();
        let report = &self.report;
        if report.ingested + report.tombstoned + report.errors > 0 {
            log::info!("folder sync: {report:?}");
        }
        Ok(())
    }

    /// Takes or renews the place of the one program that syncs this store.
    /// Returns who has it instead. One that is silent for three intervals has
    /// lost it.
    fn claim(&self) -> Result<Option<String>, StoreError> {
        let stale = (3.0 * self.sync.settings.interval_s).max(60.0);
        let (me, now) = (self.sync.holder.clone(), (self.clock)());
        self.writer.write(move |tx| {
            let held: Option<(String, f64)> = tx
                .query_row(
                    "SELECT holder, heartbeat_at FROM sync_lock WHERE id = 1",
                    [],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .optional()?;
            if let Some((holder, at)) = held {
                if holder != me && now - at < stale {
                    return Ok(Some(holder));
                }
            }
            tx.execute(
                "INSERT INTO sync_lock (id, holder, heartbeat_at) VALUES (1, ?1, ?2) \
                 ON CONFLICT(id) DO UPDATE SET holder = ?1, heartbeat_at = ?2",
                params![me, now],
            )?;
            Ok(None)
        })
    }

    fn sync_root(&mut self, root: &Path, allow_mass_delete: bool) -> Result<(), StoreError> {
        let settings = &self.sync.settings;
        let key = name_of(root);
        let mut tracked = self.tracked(&key)?;
        let known = tracked.len();
        let mut work = Vec::new();
        for path in self.sync.walk(root) {
            // Gone since the walk; the next pass sees it.
            let Ok(found) = Found::at(path) else { continue };
            let row = tracked.remove(&found.name);
            if found.size > settings.max_file_bytes {
                self.report.skipped += 1;
            } else if row.as_ref().is_some_and(|row| {
                row.is_owned && row.mtime == found.mtime && row.size == found.size
            }) {
                self.report.unchanged += 1;
            } else {
                work.push((found, row));
            }
        }
        // What was not found.
        let vanished: Vec<String> = tracked.into_keys().collect();
        let share = vanished.len() as f64 / known.max(1) as f64;
        if !allow_mass_delete && vanished.len() >= 2 && share > settings.max_delete_fraction {
            self.report.guard_tripped = true;
            lock(&self.sync.past).guard_trips += 1;
            log::warn!(
                "{} of {known} files under {key} are gone, more than {:.0} %; nothing of this \
                 folder is touched. If they are meant to be gone, POST /sync/rescan with \
                 {{\"allow_mass_delete\": true}}",
                vanished.len(),
                settings.max_delete_fraction * 100.0
            );
            return Ok(());
        }

        self.gone = Arc::new(vanished.iter().cloned().collect());
        self.done.clear();
        for (found, row) in work {
            if self.sync.is_stopping.load(Ordering::Acquire) {
                return Ok(());
            }
            if self.done.contains(&found.name) {
                continue; // ingested already, for a text it shares
            }
            if self.budget <= 0 {
                self.report.pending += 1;
                continue;
            }
            let bytes = match found.read(settings.max_file_bytes) {
                Ok(bytes) => bytes,
                Err(e) => {
                    log::warn!("cannot read {}: {e}", found.name);
                    self.report.errors += 1;
                    continue;
                }
            };
            let sha256 = sha256(&bytes);
            if row.is_some_and(|row| row.is_owned && row.sha256 == sha256) {
                let (root, now) = (key.clone(), (self.clock)());
                self.writer
                    .write(move |tx| track(tx, &found, &root, &sha256, now))?;
                self.report.unchanged += 1;
                continue;
            }
            self.budget -= 1;
            let name = found.name.clone();
            match self.ingest_file(found, &key, &bytes, sha256) {
                Ok(()) => self.report.ingested += 1,
                Err(e) => {
                    log::warn!("could not ingest {name}; the next pass tries again: {e}");
                    self.report.errors += 1;
                }
            }
        }

        // First forget what every one of them held: what only files held that
        // are gone is hidden, and what another one holds goes back to it.
        self.report.deleted += vanished.len();
        let dropped = self.writer.write(move |tx| {
            let mut dropped = BTreeSet::new();
            for file in &vanished {
                dropped.extend(held_by(tx, file)?);
                dropped.extend(live_documents(tx, file)?);
                tx.prepare_cached("DELETE FROM sync_tracked WHERE path = ?")?
                    .execute([file])?;
                tx.prepare_cached("DELETE FROM sync_gene_owner WHERE path = ?")?
                    .execute([file])?;
            }
            Ok(dropped)
        })?;
        let gone = self.gone.clone();
        let (hidden, held) = self.writer.write(move |tx| release(tx, dropped, &gone))?;
        self.report.tombstoned += hidden;
        self.hand_back(held)
    }

    fn tracked(&self, root: &str) -> Result<HashMap<String, Tracked>, StoreError> {
        let root = root.to_string();
        self.writer.write(move |tx| {
            let sql = "SELECT path, sha256, mtime, size, owned FROM sync_tracked WHERE root = ?";
            let rows = tx
                .prepare(sql)?
                .query_map([root], |row| {
                    let tracked = Tracked {
                        sha256: row.get(1)?,
                        mtime: row.get(2)?,
                        size: row.get(3)?,
                        is_owned: row.get(4)?,
                    };
                    Ok((row.get(0)?, tracked))
                })?
                .collect::<Result<_, _>>()?;
            Ok(rows)
        })
    }

    /// Stores the file, records what it holds now, and releases what it no
    /// longer holds.
    fn ingest_file(
        &mut self,
        found: Found,
        root: &str,
        bytes: &[u8],
        sha256: String,
    ) -> Result<(), String> {
        self.done.insert(found.name.clone());
        let text = decode(bytes, Newlines::Keep);
        let mut metadata = serde_json::Map::new();
        metadata.insert("path".into(), found.name.clone().into());
        let tagged = self.ingestor.prepare(&Item {
            text: &text,
            content_type: match Kind::of_file(&found.path) {
                Kind::Code => "code",
                Kind::Text => "text",
            },
            metadata: Some(&metadata),
        })?;
        let (rules, config) = (self.ingestor.rules.clone(), self.ingestor.config.clone());
        let (root, gone, now) = (root.to_string(), self.gone.clone(), (self.clock)());
        let stored = self.writer.write(move |tx| {
            let mut before: BTreeSet<String> = held_by(tx, &found.name)?.into_iter().collect();
            before.extend(live_documents(tx, &found.name)?);
            let ids = ingest::store(tx, tagged, None, &rules, &config, now)?;
            let mut keep: BTreeSet<String> = ids.iter().cloned().collect();
            if ids.len() >= 2 {
                keep.insert(ownership::unowned_parent_id(tx, &found.name)?);
            }
            track(tx, &found, &root, &sha256, now)?;
            record_held(tx, &found.name, &keep)?;
            let old = before.difference(&keep).cloned().collect();
            let old = without_texts_it_holds(tx, old, &keep)?;
            release(tx, old, &gone)
        });
        let (hidden, held) = stored.map_err(|e| e.to_string())?;
        self.report.tombstoned += hidden;
        self.hand_back(held).map_err(|e| e.to_string())
    }

    /// Documents that were released, and the files that still hold them: one
    /// of those files is ingested again, so that the document names it.
    fn hand_back(&mut self, held: BTreeMap<String, BTreeSet<String>>) -> Result<(), StoreError> {
        for files in held.into_values() {
            let is_settled = |file| self.done.contains(file) && !self.unrestored.contains(file);
            if files.iter().any(is_settled) {
                continue;
            }
            let others: Vec<String> = files.difference(&self.done).cloned().collect();
            for file in others {
                if self.restore(&file)? {
                    break;
                }
            }
        }
        Ok(())
    }

    /// Ingests a tracked file again, or leaves it for the next pass when this
    /// one has done enough. `false` when that is not possible, so that another
    /// file is tried.
    fn restore(&mut self, file: &str) -> Result<bool, StoreError> {
        let path = PathBuf::from(file);
        let asked = file.to_string();
        let root: Option<String> = self.writer.write(move |tx| {
            let sql = "SELECT root FROM sync_tracked WHERE path = ?";
            Ok(tx.query_row(sql, [asked], |row| row.get(0)).optional()?)
        })?;
        if !self.sync.is_in_scope(&path, root.as_deref()) {
            self.unrestored.insert(file.into());
            return Ok(false);
        }
        let ingested = (|| {
            let found = Found::at(path).map_err(|e| e.to_string())?;
            if found.size > self.sync.settings.max_file_bytes {
                self.unrestored.insert(file.into());
                return Ok(false);
            }
            if self.budget <= 0 {
                self.done.insert(file.into());
                self.invalidate(file).map_err(|e| e.to_string())?;
                self.report.pending += 1;
                return Ok(true);
            }
            self.budget -= 1;
            let limit = self.sync.settings.max_file_bytes;
            let bytes = found.read(limit).map_err(|e| e.to_string())?;
            let sha256 = sha256(&bytes);
            self.ingest_file(found, root.as_deref().unwrap_or_default(), &bytes, sha256)?;
            self.report.restored += 1;
            Ok::<_, String>(true)
        })();
        match ingested {
            Ok(is_restored) => Ok(is_restored),
            Err(e) => {
                // What it shares stays, because it holds it. The next pass
                // reads it again.
                log::warn!("could not ingest {file} again for the text it shares: {e}");
                self.done.insert(file.into());
                self.unrestored.insert(file.into());
                self.invalidate(file)?;
                self.report.errors += 1;
                Ok(false)
            }
        }
    }

    /// Makes the next pass read the file again.
    fn invalidate(&self, file: &str) -> Result<(), StoreError> {
        let file = file.to_string();
        let sql = "UPDATE sync_tracked SET sha256 = '', mtime = -1, owned = 0 WHERE path = ?";
        self.writer.write(move |tx| Ok(tx.execute(sql, [file])?))?;
        Ok(())
    }
}

// -- What is tracked ---------------------------------------------------------

fn track(
    tx: &Transaction<'_>,
    found: &Found,
    root: &str,
    sha256: &str,
    now: f64,
) -> Result<(), StoreError> {
    tx.prepare_cached(
        "INSERT INTO sync_tracked (path, root, sha256, mtime, size, synced_at) \
         VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET root = excluded.root, \
         sha256 = excluded.sha256, mtime = excluded.mtime, size = excluded.size, \
         synced_at = excluded.synced_at",
    )?
    .execute(params![
        found.name,
        root,
        sha256,
        found.mtime,
        found.size,
        now
    ])?;
    Ok(())
}

fn held_by(tx: &Transaction<'_>, file: &str) -> Result<Vec<String>, StoreError> {
    let found = tx
        .prepare_cached("SELECT gene_id FROM sync_gene_owner WHERE path = ?")?
        .query_map([file], |row| row.get(0))?
        .collect::<Result<_, _>>()?;
    Ok(found)
}

fn record_held(tx: &Transaction<'_>, file: &str, ids: &BTreeSet<String>) -> Result<(), StoreError> {
    tx.prepare_cached("DELETE FROM sync_gene_owner WHERE path = ?")?
        .execute([file])?;
    let mut add = tx.prepare_cached("INSERT INTO sync_gene_owner (path, gene_id) VALUES (?, ?)")?;
    for id in ids {
        add.execute([file, id])?;
    }
    tx.prepare_cached("UPDATE sync_tracked SET owned = 1 WHERE path = ?")?
        .execute([file])?;
    Ok(())
}

/// Leaves out documents whose text the file still holds: a party's own copy of
/// one of its blocks, ingested under the same path.
fn without_texts_it_holds(
    tx: &Transaction<'_>,
    ids: BTreeSet<String>,
    keep: &BTreeSet<String>,
) -> Result<BTreeSet<String>, StoreError> {
    if ids.is_empty() {
        return Ok(ids);
    }
    let mut find = tx.prepare_cached("SELECT content_hash FROM genes WHERE gene_id = ?")?;
    let mut hash = |id: &String| -> rusqlite::Result<Option<String>> {
        let hash: Option<Option<String>> = find.query_row([id], |row| row.get(0)).optional()?;
        Ok(hash.flatten().filter(|hash| !hash.is_empty()))
    };
    let current = keep.iter().map(&mut hash);
    let current: HashSet<String> = current
        .collect::<Result<Vec<_>, _>>()?
        .into_iter()
        .flatten()
        .collect();
    let mut left = BTreeSet::new();
    for id in ids {
        if !hash(&id)?.is_some_and(|hash| current.contains(&hash)) {
            left.insert(id);
        }
    }
    Ok(left)
}

type Held = BTreeMap<String, BTreeSet<String>>;

/// Hides the documents no tracked file holds. Returns how many, and for the
/// others which files do. Files that are gone hold nothing.
fn release(
    tx: &Transaction<'_>,
    ids: BTreeSet<String>,
    gone: &HashSet<String>,
) -> Result<(usize, Held), StoreError> {
    let mut held = Held::new();
    let ids: Vec<String> = ids.into_iter().collect();
    for batch in ids.chunks(500) {
        let sql = format!(
            "SELECT gene_id, path FROM sync_gene_owner WHERE gene_id IN ({})",
            placeholders(batch.len())
        );
        let mut find = tx.prepare(&sql)?;
        let rows = find.query_map(params_from_iter(batch), |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?;
        for row in rows {
            let (id, file) = row?;
            if !gone.contains(&file) {
                held.entry(id).or_default().insert(file);
            }
        }
    }
    let free: Vec<String> = ids
        .into_iter()
        .filter(|id| !held.contains_key(id))
        .collect();
    Ok((tombstone(tx, &free)?.len(), held))
}

// -- Files --------------------------------------------------------------------

impl Found {
    fn at(path: PathBuf) -> std::io::Result<Self> {
        let metadata = std::fs::metadata(&path)?;
        if !metadata.is_file() {
            // Reading a pipe would never end.
            return Err(std::io::ErrorKind::InvalidInput.into());
        }
        Ok(Self {
            name: name_of(&path),
            size: i64::try_from(metadata.len()).unwrap_or(i64::MAX),
            mtime: mtime(&metadata),
            path,
        })
    }

    /// Fails for a file that has grown past the limit since it was found.
    fn read(&self, limit: i64) -> std::io::Result<Vec<u8>> {
        let limit = u64::try_from(limit).unwrap_or(0);
        let mut bytes = Vec::new();
        let file = std::fs::File::open(&self.path)?;
        file.take(limit.saturating_add(1)).read_to_end(&mut bytes)?;
        match bytes.len() as u64 > limit {
            true => Err(std::io::ErrorKind::FileTooLarge.into()),
            false => Ok(bytes),
        }
    }
}

/// `os.stat(path).st_mtime`: the same number to the last bit, so that a store
/// goes from one engine to the other without reading every file again.
fn mtime(metadata: &Metadata) -> f64 {
    let Ok(modified) = metadata.modified() else {
        return 0.0;
    };
    match modified.duration_since(SystemTime::UNIX_EPOCH) {
        Ok(d) => d.as_secs() as f64 + 1e-9 * f64::from(d.subsec_nanos()),
        // Python counts whole seconds down and the rest up.
        Err(e) => {
            let before = e.duration();
            match before.subsec_nanos() {
                0 => -(before.as_secs() as f64),
                rest => -(before.as_secs() as f64 + 1.0) + 1e-9 * f64::from(1_000_000_000 - rest),
            }
        }
    }
}

fn sha256(bytes: &[u8]) -> String {
    let hash = Sha256::digest(bytes);
    hash.iter().map(|b| format!("{b:02x}")).collect()
}

fn name_of(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// `Path(root).expanduser().resolve()`: absolute, without links, and spelled
/// as the disk spells it. Works for a folder that is not there.
fn resolved(root: &str) -> PathBuf {
    let home = || {
        let variable = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
        std::env::var_os(variable).map(PathBuf::from)
    };
    let root = match root.strip_prefix('~') {
        Some(rest) if rest.is_empty() || rest.starts_with(['/', '\\']) => match home() {
            Some(home) => home.join(rest.trim_start_matches(['/', '\\'])),
            None => root.into(),
        },
        _ => PathBuf::from(root),
    };
    let root = std::path::absolute(&root).unwrap_or(root);
    let mut missing = Vec::new();
    let mut there = root.as_path();
    loop {
        if let Ok(real) = std::fs::canonicalize(there) {
            let real = plain(&real);
            return missing
                .into_iter()
                .rev()
                .fold(real, |path, part| path.join(part));
        }
        match (there.parent(), there.file_name()) {
            (Some(parent), Some(name)) => {
                missing.push(name.to_os_string());
                there = parent;
            }
            _ => return root,
        }
    }
}

/// Without the `\\?\` Windows puts before a resolved path.
fn plain(path: &Path) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(share) = text.strip_prefix(r"\\?\UNC\") {
        return format!(r"\\{share}").into();
    }
    match text.strip_prefix(r"\\?\") {
        Some(rest) => rest.into(),
        None => path.to_path_buf(),
    }
}
