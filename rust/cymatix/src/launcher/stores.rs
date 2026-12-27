//! The knowledge stores on this computer: which there are, which one is used,
//! and their settings (`launcher/genome_registry.py`).

use std::collections::HashMap;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant, UNIX_EPOCH};

use cymatix_core::config::{Config, SyncSettings};
use cymatix_core::pytext::{fmt_fixed, round_to};
use cymatix_core::store_settings::{endings, file_bytes, interval, names, StoreSettings};
use indexmap::IndexMap;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

use super::lanes::resolved;
use crate::output::Style;

/// Where stores are looked for, in the folder of the launcher.
const PLACES: [&str; 2] = ["genomes", "benchmarks"];
const DEPTH: usize = 3;
/// Enough sources to know the folders of a store.
const SOURCES: i64 = 2000;
const FOLDERS: usize = 12;

const CHOICE: &str = "selected_genome.json";

/// How long the numbers of the graph are used. Counting them takes seconds
/// in a large store.
const GRAPH_FOR: Duration = Duration::from_secs(30);
/// Beyond this many rows the distinct links are not counted.
const MOST_COVER_ROWS: i64 = 500_000;
const COVER: i64 = 5;
const CHUNK_OF: i64 = 100;

pub struct Stores {
    /// The folder of the launcher.
    base: PathBuf,
    /// Where the choice is kept: `~/.cymatix/launcher`.
    state: PathBuf,
    chosen: Mutex<Option<PathBuf>>,
    seen: Mutex<HashMap<(PathBuf, String, u64), Info>>,
    graphs: Mutex<HashMap<PathBuf, (Instant, Value)>>,
}

#[derive(Clone)]
struct Info {
    path: PathBuf,
    bytes: u64,
    bytes_beside: u64,
    changed: f64,
    documents: i64,
    folders: Vec<(String, usize)>,
    error: Option<String>,
}

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Paths are compared without regard to case, as Windows does.
fn is_same(a: &Path, b: &Path) -> bool {
    a.to_string_lossy().to_lowercase() == b.to_string_lossy().to_lowercase()
}

impl Stores {
    /// `named` is `CYMATIX_GENOME_PATH`, which wins over an earlier choice.
    pub fn new(base: &Path, state: &Path, named: Option<String>) -> Self {
        let named = named.filter(|path| !path.is_empty());
        let chosen = match named {
            Some(path) => Some(resolved(&path, base)),
            None => earlier_choice(&state.join(CHOICE), base),
        };
        Self {
            base: base.into(),
            state: state.into(),
            chosen: Mutex::new(chosen),
            seen: Mutex::default(),
            graphs: Mutex::default(),
        }
    }

    /// The store the main server serves, now or when it is started.
    pub fn active(&self, config: Option<&Config>) -> PathBuf {
        if let Some(path) = held(&self.chosen).clone() {
            return path;
        }
        let path = config.map_or("genome.db", |config| &config.genome.path);
        resolved(path, &self.base)
    }

    /// Whether somebody chose it, so that the settings do not decide.
    pub fn is_chosen(&self) -> bool {
        held(&self.chosen).is_some()
    }

    /// Takes this store from now on, also after the launcher was started
    /// again. The server has to be started again for it.
    pub fn choose(&self, path: &Path) -> Result<PathBuf, String> {
        let path = resolved(&path.to_string_lossy(), &self.base);
        if !path.is_file() {
            return Err(format!("Genome not found: {}", path.display()));
        }
        if let Err(e) = self.keep(&path) {
            log::warn!("the choice of a store could not be kept: {e}");
        }
        *held(&self.chosen) = Some(path.clone());
        self.look_again();
        log::info!("the store is {} from now on", path.display());
        Ok(path)
    }

    fn keep(&self, path: &Path) -> io::Result<()> {
        std::fs::create_dir_all(&self.state)?;
        let half = self.state.join(format!("{CHOICE}.tmp"));
        let style = Style {
            sorts: false,
            indents: true,
            is_tight: false,
            is_ascii: true,
        };
        let text = style.text(&json!({"genome_path": path.to_string_lossy()}));
        std::fs::write(&half, text)?;
        std::fs::rename(half, self.state.join(CHOICE))
    }

    pub fn look_again(&self) {
        held(&self.seen).clear();
    }

    /// Whether this is one of the stores that are shown.
    pub fn is_known(&self, path: &Path, active: &Path) -> bool {
        let mut paths = self.paths(active).into_iter();
        paths.any(|known| is_same(&known, path))
    }

    fn paths(&self, active: &Path) -> Vec<PathBuf> {
        let mut found = vec![active.to_path_buf(), self.base.join("genome.db")];
        for place in PLACES {
            stores_in(&self.base.join(place), 0, &mut found);
        }
        let mut out: Vec<PathBuf> = Vec::new();
        for path in found {
            let path = resolved(&path.to_string_lossy(), &self.base);
            if path.is_file() && !out.iter().any(|other| is_same(other, &path)) {
                out.push(path);
            }
        }
        out
    }

    /// All stores, the one that is used first, then the newest first.
    fn all(&self, active: &Path) -> Vec<Info> {
        let paths = self.paths(active).into_iter();
        let mut all: Vec<Info> = paths.map(|path| self.look(path)).collect();
        all.sort_by(|a, b| {
            let is_other = |info: &Info| !is_same(&info.path, active);
            let name = |info: &Info| info.path.to_string_lossy().to_lowercase();
            is_other(a)
                .cmp(&is_other(b))
                .then_with(|| b.changed.total_cmp(&a.changed))
                .then_with(|| name(a).cmp(&name(b)))
        });
        all
    }

    fn look(&self, path: PathBuf) -> Info {
        let mut info = Info {
            path,
            bytes: 0,
            bytes_beside: 0,
            changed: 0.0,
            documents: 0,
            folders: Vec::new(),
            error: None,
        };
        let about = match std::fs::metadata(&info.path) {
            Ok(about) => about,
            Err(e) => {
                info.error = Some(format!("stat failed: {e}"));
                return info;
            }
        };
        let changed = about.modified().ok();
        let changed = changed.and_then(|at| at.duration_since(UNIX_EPOCH).ok());
        let changed = changed.unwrap_or_default();
        info.changed = changed.as_secs() as f64 + 1e-9 * f64::from(changed.subsec_nanos());
        info.bytes = about.len();
        let key = (
            info.path.clone(),
            format!("{:.3}", info.changed),
            info.bytes,
        );
        if let Some(seen) = held(&self.seen).get(&key) {
            return seen.clone();
        }
        info.bytes_beside = beside(&info.path).iter().map(|path| size_of(path)).sum();
        match contents(&info.path) {
            Ok((documents, folders)) => {
                info.documents = documents;
                info.folders = folders;
            }
            Err(e) => info.error = Some(format!("sqlite: {}", in_words(&e))),
        }
        held(&self.seen).insert(key, info.clone());
        info
    }

    /// `GET /api/genomes`
    pub fn list(&self, config: Option<&Config>) -> Value {
        let active = self.active(config);
        let all: Vec<Value> = self.all(&active).iter().map(Info::shown).collect();
        json!({"ok": true, "active": active.to_string_lossy(), "genomes": all})
    }

    /// The panel with all stores and their settings.
    pub fn panel(&self, config: Option<&Config>) -> Value {
        let active = self.active(config);
        let usual = config.map(|config| config.sync.clone()).unwrap_or_default();
        let mut volume = None;
        let mut entries = Vec::new();
        for info in self.all(&active) {
            let mut row = info.shown();
            let is_active = is_same(&info.path, &active);
            row["is_active"] = is_active.into();
            if let Some(here) = space(&info.path) {
                row["volume"] = here.clone();
                if is_active {
                    volume.get_or_insert(here);
                }
            }
            let settings = StoreSettings::load(&info.path);
            row["settings"] = json!({
                "frozen": settings.is_frozen,
                "sync_enabled": settings.sync_enabled,
                "sync_roots": settings.sync_roots,
                "sync_interval_s": settings.sync_interval_s,
                "sync_include": settings.sync_include,
                "sync_exclude": settings.sync_exclude,
                "sync_max_file_bytes": settings.sync_max_file_bytes,
            });
            row["sync"] = sync_shown(&settings, &usual);
            entries.push(row);
        }
        let volume = volume.or_else(|| space(&active));
        json!({
            "active_path": active.to_string_lossy(),
            "count": entries.len(),
            "entries": entries,
            "volume": volume,
        })
    }

    /// How much of each kind of link the store holds
    /// (`launcher/graph_summary.py`). `None` when there is no store yet.
    pub fn graph(&self, store: &Path) -> Option<Value> {
        if !store.exists() {
            return None;
        }
        // Held while counting: all pages wait for the same numbers.
        let mut graphs = held(&self.graphs);
        if let Some((at, graph)) = graphs.get(store) {
            if at.elapsed() < GRAPH_FOR {
                return Some(graph.clone());
            }
        }
        let shown = store.to_string_lossy();
        let graph = count_links(store).map(|mut graph| {
            graph["path"] = shown.clone().into();
            graph
        });
        let graph = graph.unwrap_or_else(|e| {
            log::warn!("the links in {shown} were not counted: {}", in_words(&e));
            json!({"available": false, "path": shown, "error": in_words(&e)})
        });
        graphs.retain(|_, (at, _)| at.elapsed() < GRAPH_FOR);
        graphs.insert(store.into(), (Instant::now(), graph.clone()));
        Some(graph)
    }
}

fn earlier_choice(file: &Path, base: &Path) -> Option<PathBuf> {
    let text = match std::fs::read(file) {
        Ok(text) => text,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return None,
        Err(e) => {
            log::warn!("{} was not read: {e}", file.display());
            return None;
        }
    };
    let choice: Value = serde_json::from_slice(&text).unwrap_or_default();
    let path = choice["genome_path"]
        .as_str()
        .filter(|path| !path.is_empty())?;
    let path = resolved(path, base);
    // One that was deleted since then is not made anew.
    path.is_file().then_some(path)
}

fn stores_in(folder: &Path, depth: usize, found: &mut Vec<PathBuf>) {
    for entry in std::fs::read_dir(folder).into_iter().flatten().flatten() {
        let name = entry.file_name();
        let name = name.to_string_lossy();
        let is_folder = entry.path().is_dir();
        if is_folder {
            let is_link = entry.file_type().is_ok_and(|kind| kind.is_symlink());
            if depth < DEPTH && !is_link && !name.starts_with('.') {
                stores_in(&entry.path(), depth + 1, found);
            }
        } else if name.ends_with(".db") {
            found.push(entry.path());
        }
    }
}

// -- One store -----------------------------------------------------------------

impl Info {
    fn shown(&self) -> Value {
        let all = self.bytes + self.bytes_beside;
        let folders = self.folders.iter();
        let folders = folders.map(|(name, n)| json!({"prefix": name, "document_count": n}));
        json!({
            "name": label(&self.path),
            "path": self.path.to_string_lossy(),
            "size_bytes": self.bytes,
            "size_mb": round_to(self.bytes as f64 / (1024.0 * 1024.0), 1),
            "size_human": in_units(self.bytes),
            "sidecar_bytes": self.bytes_beside,
            "sidecar_human": in_units(self.bytes_beside),
            "total_disk_bytes": all,
            "total_disk_human": in_units(all),
            "mtime": self.changed,
            "total_genes": self.documents,
            "folders": folders.collect::<Vec<_>>(),
            "error": self.error,
        })
    }
}

/// Many stores have the same usual name; their folder tells them apart.
fn label(path: &Path) -> String {
    let text = |part: Option<&std::ffi::OsStr>| {
        let part = part.unwrap_or_default();
        part.to_string_lossy().into_owned()
    };
    let name = text(path.file_stem());
    match name.as_str() {
        "genome" | "main.genome" => {
            let folder = path.parent().and_then(Path::file_name);
            format!("{}/{name}", text(folder))
        }
        _ => name,
    }
}

pub fn in_units(bytes: u64) -> String {
    let mut size = bytes as f64;
    let mut units = ["B", "KB", "MB", "GB", "TB"].into_iter().peekable();
    while let Some(unit) = units.next() {
        if size < 1024.0 || units.peek().is_none() {
            return match unit {
                "B" => format!("{bytes} B"),
                _ if size >= 100.0 => format!("{} {unit}", fmt_fixed(size, 1)),
                _ => format!("{} {unit}", fmt_fixed(size, 2)),
            };
        }
        size /= 1024.0;
    }
    unreachable!("the last unit takes any size")
}

/// The files and folders that belong to a store (`store_companions`).
pub fn beside(store: &Path) -> Vec<PathBuf> {
    const ENDINGS: [&str; 9] = [
        "-wal",
        "-shm",
        "-journal",
        ".cymatix.json",
        ".know.json",
        ".tagidx",
        ".tantivy",
        ".tag_index",
        ".tag_index.bin",
    ];
    let name = store.file_name().unwrap_or_default().to_string_lossy();
    let stem = store.file_stem().unwrap_or_default().to_string_lossy();
    let is_ours = |other: &str| {
        let rest = other.strip_prefix(name.as_ref());
        rest.is_some_and(|rest| ENDINGS.contains(&rest) || is_left_over(rest))
            || other
                .strip_prefix(stem.as_ref())
                .is_some_and(|rest| [".tantivy", "_tantivy"].contains(&rest))
    };
    let folder = store.parent().unwrap_or(Path::new("."));
    let entries = std::fs::read_dir(folder).into_iter().flatten().flatten();
    entries
        .filter(|entry| is_ours(&entry.file_name().to_string_lossy()))
        .map(|entry| entry.path())
        .collect()
}

/// `.tantivy.tmp-12-3`: an index whose exchange was cut short.
fn is_left_over(ending: &str) -> bool {
    let kinds = [".tagidx.", ".tantivy."];
    let rest = kinds.iter().find_map(|kind| ending.strip_prefix(kind));
    let rest = rest.and_then(|rest| {
        rest.strip_prefix("tmp-")
            .or_else(|| rest.strip_prefix("old-"))
    });
    rest.is_some_and(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit() || b == b'-'))
}

fn size_of(path: &Path) -> u64 {
    let Ok(about) = std::fs::symlink_metadata(path) else {
        return 0;
    };
    if !about.is_dir() {
        return about.len();
    }
    let entries = std::fs::read_dir(path).into_iter().flatten().flatten();
    entries.map(|entry| size_of(&entry.path())).sum()
}

fn open(store: &Path) -> rusqlite::Result<Connection> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(store, flags)?;
    conn.busy_timeout(Duration::from_secs(1))?;
    Ok(conn)
}

/// What went wrong in SQLite's own words.
fn in_words(e: &rusqlite::Error) -> String {
    match e {
        rusqlite::Error::SqliteFailure(_, Some(why)) => why.clone(),
        rusqlite::Error::SqlInputError { msg, .. } => msg.clone(),
        e => e.to_string(),
    }
}

/// How many documents it holds, and the folders most of them come from.
fn contents(store: &Path) -> rusqlite::Result<(i64, Vec<(String, usize)>)> {
    let conn = open(store)?;
    let documents = conn.query_row("SELECT COUNT(*) FROM genes", [], |row| row.get(0))?;
    let sql = "SELECT DISTINCT source_id FROM genes WHERE source_id IS NOT NULL LIMIT ?";
    let mut sources = conn.prepare(sql)?;
    let sources = sources.query_map([SOURCES], |row| row.get::<_, String>(0))?;
    let mut folders: IndexMap<String, usize> = IndexMap::new();
    for source in sources {
        *folders.entry(folder_of(&source?)).or_default() += 1;
    }
    let mut folders: Vec<(String, usize)> = folders.into_iter().collect();
    folders.sort_by_key(|(_, count)| std::cmp::Reverse(*count));
    folders.truncate(FOLDERS);
    Ok((documents, folders))
}

/// The first two parts of a path.
fn folder_of(source: &str) -> String {
    if source.is_empty() {
        return "(unknown)".into();
    }
    let source = source.replace('\\', "/");
    let parts: Vec<&str> = source.split('/').filter(|part| !part.is_empty()).collect();
    match parts[..] {
        [first, second, ..] => format!("{first}/{second}"),
        _ => "(loose files)".into(),
    }
}

/// The space on the disk that holds this path.
fn space(path: &Path) -> Option<Value> {
    let there = path.ancestors().find(|path| path.exists())?;
    let about = fs4::statvfs(there).ok()?;
    let total = about.total_space();
    let used = total.saturating_sub(about.free_space());
    let free = about.available_space();
    let percent = match total {
        0 => 0.0,
        total => round_to(used as f64 / total as f64 * 100.0, 1),
    };
    Some(json!({
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "total_human": in_units(total),
        "used_human": in_units(used),
        "free_human": in_units(free),
        "used_pct": percent,
    }))
}

fn count_links(store: &Path) -> rusqlite::Result<Value> {
    let conn = open(store)?;
    let count = |sql: &str, relation: Option<i64>| -> rusqlite::Result<i64> {
        let params = rusqlite::params_from_iter(relation);
        conn.query_row(sql, params, |row| row.get(0))
    };
    let of_kind = "SELECT COUNT(*) FROM gene_relations WHERE relation = ?1";
    let documents = count("SELECT COUNT(*) FROM genes", None)?;
    let rows = count(of_kind, Some(COVER))?;
    let connected = count(
        "SELECT COUNT(*) FROM (SELECT gene_id_a AS gene_id FROM gene_relations WHERE relation = ?1
         UNION SELECT gene_id_b FROM gene_relations WHERE relation = ?1)",
        Some(COVER),
    )?;
    // There and back is one link.
    let links = (rows <= MOST_COVER_ROWS).then(|| {
        count(
            "SELECT COUNT(*) FROM (SELECT DISTINCT min(gene_id_a, gene_id_b), \
             max(gene_id_a, gene_id_b) FROM gene_relations WHERE relation = ?1)",
            Some(COVER),
        )
    });
    Ok(json!({
        "available": true,
        "path": null,
        "total_genes": documents,
        "cover_connected_genes": connected,
        "cover_links": links.transpose()?,
        "cover_rows": rows,
        "chunk_of_rows": count(of_kind, Some(CHUNK_OF))?,
        "harmonic_links": count("SELECT COUNT(*) FROM harmonic_links", None)?,
        "entities": count("SELECT COUNT(DISTINCT entity) FROM entity_graph", None)?,
        "entity_memberships": count("SELECT COUNT(*) FROM entity_graph", None)?,
    }))
}

// -- Settings of a store -------------------------------------------------------

/// What a store is synced with: its own settings, else `[sync]`.
fn sync_shown(settings: &StoreSettings, usual: &SyncSettings) -> Value {
    let mut sync = usual.clone();
    settings.apply_to(&mut sync);
    let is_own = settings.sync_enabled.is_some();
    // Those of a frozen store are shown too, though nothing uses them.
    let (is_on, roots) = match settings.sync_enabled {
        Some(is_on) => (is_on, &settings.sync_roots),
        None => (usual.enabled, &usual.roots),
    };
    json!({
        "enabled": is_on && !settings.is_frozen,
        "roots": roots,
        "source": if is_own { "store" } else { "global" },
        "include": sync.include,
        "exclude": sync.exclude,
        "max_file_bytes": sync.max_file_bytes,
        "max_file_human": in_units(u64::try_from(sync.max_file_bytes).unwrap_or_default()),
    })
}

/// Changes the settings the body of a request names, or says what is wrong
/// with it.
pub fn change(
    settings: &mut StoreSettings,
    body: &Value,
    roots: &dyn Fn(&str) -> PathBuf,
) -> Result<(), String> {
    const FIELDS: [&str; 7] = [
        "frozen",
        "sync_enabled",
        "sync_roots",
        "sync_interval_s",
        "sync_include",
        "sync_exclude",
        "sync_max_file_bytes",
    ];
    let given = |name: &str| body.get(name);
    if !FIELDS.iter().any(|name| given(name).is_some()) {
        return Err("nothing to change".into());
    }
    let switch = |name: &str| match given(name) {
        None => Ok(None),
        Some(Value::Bool(is_on)) => Ok(Some(*is_on)),
        Some(_) => Err(format!("'{name}' must be true or false")),
    };
    settings.is_frozen = switch("frozen")?.unwrap_or(settings.is_frozen);
    settings.sync_enabled = switch("sync_enabled")?.or(settings.sync_enabled);
    let texts = |value: &Value| -> Option<Vec<String>> {
        let texts = value.as_array()?.iter();
        texts.map(|text| text.as_str().map(String::from)).collect()
    };
    if let Some(folders) = given("sync_roots") {
        let folders = texts(folders).ok_or("'sync_roots' must be a list of paths")?;
        // One that was there before may be on a disk that is away just now.
        let before: Vec<PathBuf> = settings.sync_roots.iter().map(|root| roots(root)).collect();
        let mut new: Vec<String> = Vec::new();
        for folder in &folders {
            let path = roots(folder);
            if !path.is_dir() && !before.iter().any(|other| is_same(other, &path)) {
                return Err(format!("not a folder: {folder}"));
            }
            let path = path.to_string_lossy().into_owned();
            if !new.contains(&path) {
                new.push(path);
            }
        }
        settings.sync_roots = new;
    }
    if let Some(seconds) = given("sync_interval_s") {
        let seconds = seconds
            .as_f64()
            .ok_or("'sync_interval_s' must be a number")?;
        settings.sync_interval_s = Some(interval(seconds));
    }
    // `null` goes back to `[sync]`.
    let list = |name: &str, what: &str| match given(name) {
        None => Ok(None),
        Some(Value::Null) => Ok(Some(None)),
        Some(value) => {
            let items = texts(value).ok_or_else(|| format!("'{name}' must be a list of {what}"));
            items.map(|items| Some(Some(items)))
        }
    };
    if let Some(include) = list("sync_include", "extensions")? {
        settings.sync_include = include.map(|include| endings(&include));
    }
    if let Some(exclude) = list("sync_exclude", "names")? {
        settings.sync_exclude = exclude.map(|exclude| names(&exclude));
    }
    if let Some(bytes) = given("sync_max_file_bytes") {
        settings.sync_max_file_bytes = match bytes {
            Value::Null => None,
            bytes => {
                let bytes = bytes.as_i64();
                Some(bytes.ok_or("'sync_max_file_bytes' must be an integer")?)
            }
        }
        .map(file_bytes);
    }
    Ok(())
}
