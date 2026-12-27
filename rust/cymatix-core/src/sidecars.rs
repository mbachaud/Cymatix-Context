//! The search indexes beside a store: `<store>.tagidx` for tags and
//! `<store>.tantivy` for full text. Python builds them; here they are only
//! read, and only when they are known to match the store.
//!
//! The store's own triggers keep the evidence: `tagidx_state` says which build
//! is current and whether tags changed since, `sidecar_delta` lists documents
//! whose text changed. Everything is read in the request's transaction, so it
//! describes exactly the state the request sees.

use std::collections::HashSet;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, PoisonError, Weak};
use std::time::Duration;

use rusqlite::{Connection, OpenFlags, OptionalExtension};

use crate::config::Config;
use crate::kernels::bm25::{self, Boosts, Overlay, OverlayDoc};
use crate::kernels::tagidx::{self, TagIdx};
use crate::store::{placeholders, Reader, StoreError};

/// More compacted documents than this are not worth excluding one by one.
const MAX_EXCLUDED: usize = 10_000;
/// More changed documents than this are not worth indexing again in memory.
const MAX_OVERLAY_DOCS: usize = 5_000;
const BATCH: usize = 500;

/// These keep `tag_clean_gen` honest (`ddl.TAG_CLEAN_GEN_TRIGGERS`).
const TAG_COUNTER_TRIGGERS: [&str; 6] = [
    "trg_tag_gen_genes_ins",
    "trg_tag_gen_genes_del",
    "trg_tag_gen_genes_upd",
    "trg_tag_gen_promoter_ins",
    "trg_tag_gen_promoter_del",
    "trg_tag_gen_promoter_upd",
];
/// These mark the tag index as out of date (`ddl.TAGIDX_TRIGGERS`).
const TAGIDX_TRIGGERS: [&str; 6] = [
    "trg_tagidx_genes_ins",
    "trg_tagidx_genes_del",
    "trg_tagidx_genes_upd",
    "trg_tagidx_promoter_ins",
    "trg_tagidx_promoter_del",
    "trg_tagidx_promoter_upd",
];

/// What one store remembers between requests.
#[derive(Default)]
pub struct SidecarState {
    tags: Mutex<Option<TagSnapshot>>,
    /// A new snapshot is being taken.
    is_looking: AtomicBool,
    text: Mutex<TextState>,
    /// A thread looks out for a new full-text index.
    is_watching: AtomicBool,
    /// It found one being built: no file of the old one may stay open.
    must_give_way: AtomicBool,
}

#[derive(Default)]
struct TextState {
    /// The build whose files are open.
    open_gen: Option<i64>,
    overlay: Option<CachedOverlay>,
}

#[derive(Clone)]
struct CachedOverlay {
    gen: i64,
    /// The last `sidecar_delta` row it holds.
    seq: i64,
    overlay: Arc<Overlay>,
}

// -- Letting Python replace the full-text index -----------------------------

/// A build folder nobody wrote to for this long was left by a crash.
const BUILD_IS_ALIVE: Duration = Duration::from_secs(3600);

/// How soon a build is noticed. Python tries for two seconds to move the
/// finished index into place.
const WATCH_EVERY: Duration = Duration::from_millis(250);

/// Closes the index while a new one is being built. Windows does not let a
/// folder with open files be replaced, so without this a running engine would
/// stop the Python server from ever renewing its index. Ends with the store.
fn watch(state: &Arc<SidecarState>, index: String) {
    if state.is_watching.swap(true, Ordering::AcqRel) {
        return;
    }
    let weak: Weak<SidecarState> = Arc::downgrade(state);
    let look = move || {
        while let Some(state) = weak.upgrade() {
            let must = is_being_replaced(&index, BUILD_IS_ALIVE);
            state.must_give_way.store(must, Ordering::Release);
            if must {
                bm25::clear_pool(Some(&index));
            }
            drop(state);
            std::thread::sleep(WATCH_EVERY);
        }
    };
    let name = "cymatix-index-watch".to_string();
    if let Err(e) = std::thread::Builder::new().name(name).spawn(look) {
        log::warn!("the full-text index cannot be replaced while this runs: {e}");
        state.is_watching.store(false, Ordering::Release);
    }
}

/// Whether another process is building a new index at `<index>.tmp-<pid>`,
/// which it will move to `index`.
pub fn is_being_replaced(index: &str, alive: Duration) -> bool {
    let index = Path::new(index);
    let (Some(folder), Some(name)) = (index.parent(), index.file_name()) else {
        return false;
    };
    let prefix = format!("{}.tmp-", name.to_string_lossy());
    let Ok(files) = std::fs::read_dir(folder) else {
        return false;
    };
    files
        .flatten()
        .filter(|file| file.file_name().to_string_lossy().starts_with(&prefix))
        .any(|file| {
            let changed = file.metadata().and_then(|m| m.modified());
            // A time in the future counts as just now.
            changed.is_ok_and(|at| at.elapsed().unwrap_or_default() < alive)
        })
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

fn beside(store: &Path, suffix: &str) -> String {
    format!("{}{suffix}", store.display())
}

/// Looks at the tags once when the store opens, so no request waits for it.
pub(crate) fn prepare(reader: &Reader<'_>) -> Result<(), StoreError> {
    if let Some(key) = tag_key(reader)? {
        let snapshot = TagSnapshot::take(reader.connection(), key)?;
        *lock(&reader.sidecar_state().tags) = Some(snapshot);
    }
    Ok(())
}

/// Whether this request would read the tag index and the full-text index.
pub fn status(reader: &Reader<'_>, config: &Config) -> Result<(bool, bool), StoreError> {
    Ok((
        tag_index(reader, config)?.is_some(),
        text_index(reader, config)?.is_some(),
    ))
}

// -- Tags -------------------------------------------------------------------

/// Facts about the tags that are slow to establish, kept until `key` moves.
#[derive(Clone)]
struct TagSnapshot {
    /// `PRAGMA schema_version`, `tag_clean_gen.n`
    key: (i64, i64),
    /// Compacted documents, which have tags but which no search may return.
    /// `None`: every match has to be checked.
    excluded: Option<Arc<Vec<String>>>,
    /// Changes to tags are noticed, so the index can be trusted.
    is_tracked: bool,
}

impl TagSnapshot {
    fn take(conn: &Connection, key: (i64, i64)) -> rusqlite::Result<Self> {
        let triggers: HashSet<String> = conn
            .prepare("SELECT name FROM sqlite_master WHERE type = 'trigger'")?
            .query_map([], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?;
        let has = |names: &[&str]| names.iter().all(|name| triggers.contains(*name));
        let excluded = match has(&TAG_COUNTER_TRIGGERS) {
            true => excluded_documents(conn)?.map(Arc::new),
            false => None,
        };
        Ok(Self {
            key,
            excluded,
            is_tracked: has(&TAGIDX_TRIGGERS),
        })
    }
}

/// Moves with every write that could change a snapshot. `None` for a store
/// that does not count them.
fn tag_key(reader: &Reader<'_>) -> Result<Option<(i64, i64)>, StoreError> {
    if !reader.features().has_table("tag_clean_gen") {
        return Ok(None);
    }
    Ok(read_tag_key(reader.connection())?)
}

fn read_tag_key(conn: &Connection) -> rusqlite::Result<Option<(i64, i64)>> {
    let counter = conn
        .prepare_cached("SELECT n FROM tag_clean_gen WHERE id = 0")?
        .query_row([], |r| r.get(0))
        .optional()?;
    let schema = conn
        .prepare_cached("PRAGMA schema_version")?
        .query_row([], |r| r.get(0))?;
    Ok(counter.map(|counter| (schema, counter)))
}

/// The snapshot, if it describes the state this request sees. If not, a new
/// one is taken in the background: that can take seconds.
fn tag_snapshot(reader: &Reader<'_>) -> Result<Option<TagSnapshot>, StoreError> {
    let Some(key) = tag_key(reader)? else {
        return Ok(None);
    };
    let state = reader.sidecar_state();
    let known = lock(&state.tags).clone();
    if let Some(snapshot) = known.filter(|snapshot| snapshot.key == key) {
        return Ok(Some(snapshot));
    }
    if !state.is_looking.swap(true, Ordering::AcqRel) {
        let path = reader.store_path().to_path_buf();
        // Dropped with the thread, or right here if there can be none.
        let looking = Looking(state.clone());
        let look = move || {
            if let Err(e) = look_again(&path, &looking.0) {
                log::warn!("could not look at the tags again: {e}");
            }
        };
        let name = "cymatix-tag-look".to_string();
        if let Err(e) = std::thread::Builder::new().name(name).spawn(look) {
            log::warn!("could not look at the tags again: {e}");
        }
    }
    Ok(None)
}

/// Says that nobody is looking any more, however the look ended.
struct Looking(Arc<SidecarState>);

impl Drop for Looking {
    fn drop(&mut self) {
        self.0.is_looking.store(false, Ordering::Release);
    }
}

fn look_again(path: &Path, state: &SidecarState) -> rusqlite::Result<()> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(path, flags)?;
    conn.busy_timeout(std::time::Duration::from_secs(10))?;
    conn.execute_batch("BEGIN")?;
    if let Some(key) = read_tag_key(&conn)? {
        let snapshot = TagSnapshot::take(&conn, key)?;
        *lock(&state.tags) = Some(snapshot);
    }
    Ok(())
}

/// The compacted documents, when leaving them out is the only check a tag
/// match needs.
pub(crate) fn unchecked(reader: &Reader<'_>) -> Result<Option<Arc<Vec<String>>>, StoreError> {
    Ok(tag_snapshot(reader)?.and_then(|snapshot| snapshot.excluded))
}

/// Whether tag matches need no check right now.
pub fn is_unchanged(reader: &Reader<'_>) -> Result<bool, StoreError> {
    Ok(unchecked(reader)?.is_some())
}

pub struct TagIndex {
    pub index: Arc<TagIdx>,
    pub excluded: Arc<Vec<String>>,
}

/// The tag index, if it gives the same result as SQL would right now.
pub fn tag_index(reader: &Reader<'_>, config: &Config) -> Result<Option<TagIndex>, StoreError> {
    let path = beside(reader.store_path(), ".tagidx");
    if !config.sidecars.tagidx || !Path::new(&path).is_file() {
        return Ok(None);
    }
    let (gen, dirty) = tagidx_state(reader)?;
    if gen <= 0 || dirty {
        return Ok(None);
    }
    let snapshot = tag_snapshot(reader)?.filter(|snapshot| snapshot.is_tracked);
    let Some(excluded) = snapshot.and_then(|snapshot| snapshot.excluded) else {
        return Ok(None);
    };
    match tagidx::get(&path, gen) {
        Ok(index) => Ok(Some(TagIndex { index, excluded })),
        Err(e) => {
            log::warn!("tag index not used, searching with SQL: {e}");
            Ok(None)
        }
    }
}

/// The compacted documents, or `None` when there are too many, or a tag
/// belongs to a document that is not there.
fn excluded_documents(conn: &Connection) -> rusqlite::Result<Option<Vec<String>>> {
    let excluded: Vec<String> = conn
        .prepare(
            "SELECT gene_id FROM genes WHERE chromatin IS NULL OR chromatin >= 2 \
             ORDER BY gene_id LIMIT ?",
        )?
        .query_map([MAX_EXCLUDED as i64 + 1], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    if excluded.len() > MAX_EXCLUDED {
        return Ok(None);
    }
    let orphan: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM (SELECT DISTINCT gene_id FROM promoter_index) p \
         WHERE NOT EXISTS (SELECT 1 FROM genes g WHERE g.gene_id = p.gene_id))",
        [],
        |r| r.get(0),
    )?;
    Ok((!orphan).then_some(excluded))
}

/// The current build, and whether tags changed since. `(0, true)`: never built.
fn tagidx_state(reader: &Reader<'_>) -> Result<(i64, bool), StoreError> {
    if !reader.features().has_table("tagidx_state") {
        return Ok((0, true));
    }
    let row = reader
        .connection()
        .prepare_cached("SELECT gen, dirty FROM tagidx_state WHERE id = 0")?
        .query_row([], |r| Ok((r.get(0)?, r.get::<_, i64>(1)? != 0)))
        .optional()?;
    Ok(row.unwrap_or((0, true)))
}

// -- Full text --------------------------------------------------------------

/// The BM25 index, with an overlay of the documents written since its build.
pub struct TextIndex {
    dir: String,
    overlay: Option<Arc<Overlay>>,
    state: Arc<SidecarState>,
}

impl TextIndex {
    /// The best `limit` documents as `(id, -score)`, best first.
    pub fn search(
        &self,
        terms: &[String],
        limit: usize,
        config: &Config,
    ) -> Result<Vec<(String, f64)>, String> {
        let boosts = Boosts {
            exact: config.retrieval.tantivy_exact_boost as f32,
            stem: config.retrieval.tantivy_stem_boost as f32,
            meta: config.retrieval.tantivy_meta_boost as f32,
        };
        let found = match &self.overlay {
            None => bm25::search(&self.dir, terms, limit, boosts),
            Some(overlay) => overlay.search(terms, limit, boosts),
        };
        if self.state.must_give_way.load(Ordering::Acquire) {
            bm25::clear_pool(Some(&self.dir));
        }
        found
    }
}

impl TextIndex {
    /// How many documents have each of these stems, and how many there are,
    /// as of the last build. `None` for an index without stems.
    pub fn doc_freqs(&self, stems: &[String]) -> Result<Option<(Vec<u64>, u64)>, String> {
        let found = bm25::doc_freqs(&self.dir, stems);
        if self.state.must_give_way.load(Ordering::Acquire) {
            bm25::clear_pool(Some(&self.dir));
        }
        found
    }
}

/// `_tantivy_source`: `None` means SQLite has to answer.
pub fn text_index(reader: &Reader<'_>, config: &Config) -> Result<Option<TextIndex>, StoreError> {
    let dir = beside(reader.store_path(), ".tantivy");
    if !config.sidecars.tantivy || !Path::new(&dir).is_dir() {
        return Ok(None);
    }
    let shared = reader.sidecar_state();
    watch(shared, dir.clone());
    let index = |dir, overlay| {
        let state = shared.clone();
        Ok(Some(TextIndex {
            dir,
            overlay,
            state,
        }))
    };
    let whole = |dir| index(dir, None);
    let stamp = Path::new(&dir).join(".cymatix_gen");
    if !stamp.is_file() {
        // Built before builds were numbered: used as it is, as in Python.
        return whole(dir);
    }
    let built = std::fs::read_to_string(&stamp)
        .ok()
        .and_then(|text| text.trim().parse::<i64>().ok())
        .filter(|gen| *gen > 0);
    let Some(built) = built else {
        return Ok(None);
    };

    let (tracked_from, seq) = last_change(reader, built)?;
    let (current, tags_changed) = tagidx_state(reader)?;
    let untouched = current == built && !tags_changed && seq == 0;
    if !untouched && tracked_from.is_none_or(|from| from > built) {
        return Ok(None); // changes from before the log began are unknown
    }

    let mut state = lock(&reader.sidecar_state().text);
    if state.open_gen != Some(built) {
        // Another process may have replaced the files.
        bm25::clear_pool(Some(&dir));
        *state = TextState {
            open_gen: Some(built),
            overlay: None,
        };
    }
    if seq == 0 {
        return whole(dir);
    }
    match overlay_at(reader, &mut state, &dir, built, seq) {
        Ok(None) => Ok(None),
        Ok(overlay) => index(dir, overlay),
        Err(e) => {
            log::warn!("full-text overlay failed, searching with SQLite: {e}");
            state.overlay = None;
            Ok(None)
        }
    }
}

/// Since which build changes are logged, and the last one after build `gen`
/// (0: none).
fn last_change(reader: &Reader<'_>, gen: i64) -> Result<(Option<i64>, i64), StoreError> {
    let features = reader.features();
    if !features.has_table("sidecar_delta") || !features.has_table("sidecar_delta_state") {
        return Ok((None, 0));
    }
    let conn = reader.connection();
    let tracked_from = conn
        .prepare_cached("SELECT tracked_from FROM sidecar_delta_state WHERE id = 0")?
        .query_row([], |r| r.get(0))
        .optional()?;
    // The log only grows and `gen` never falls, so the last row decides.
    let last: Option<(i64, i64)> = conn
        .prepare_cached("SELECT gen, seq FROM sidecar_delta ORDER BY seq DESC LIMIT 1")?
        .query_row([], |r| Ok((r.get(0)?, r.get(1)?)))
        .optional()?;
    let seq = last.map_or(0, |(at, seq)| if at >= gen { seq } else { 0 });
    // Without a starting point Python ignores the log as a whole.
    Ok((tracked_from, if tracked_from.is_some() { seq } else { 0 }))
}

/// The changed documents, indexed in memory up to log row `seq`. `None` when
/// there are too many.
fn overlay_at(
    reader: &Reader<'_>,
    state: &mut TextState,
    dir: &str,
    gen: i64,
    seq: i64,
) -> Result<Option<Arc<Overlay>>, StoreError> {
    let cached = state.overlay.clone().filter(|o| o.gen == gen);
    let done = cached.as_ref().map_or(0, |o| o.seq);
    if let Some(cached) = cached.as_ref().filter(|_| done >= seq) {
        return Ok(Some(cached.overlay.clone()));
    }
    let conn = reader.connection();
    let changed: Vec<String> = conn
        .prepare_cached(
            "SELECT DISTINCT gene_id FROM sidecar_delta \
             WHERE gen >= ? AND seq > ? AND seq <= ? LIMIT ?",
        )?
        .query_map((gen, done, seq, MAX_OVERLAY_DOCS as i64 + 1), |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let held = cached.as_ref().map_or(0, |o| o.overlay.len());
    if changed.len() > MAX_OVERLAY_DOCS || held + changed.len() > MAX_OVERLAY_DOCS {
        let all: i64 = conn.query_row(
            "SELECT COUNT(DISTINCT gene_id) FROM sidecar_delta WHERE gen >= ?",
            [gen],
            |r| r.get(0),
        )?;
        if all > MAX_OVERLAY_DOCS as i64 {
            return Ok(None);
        }
    }

    let mut documents = Vec::new();
    for batch in changed.chunks(BATCH) {
        let sql = format!(
            "SELECT gene_id, COALESCE(content, ''), COALESCE(complement, ''), \
             COALESCE(source_id, '') FROM genes WHERE gene_id IN ({})",
            placeholders(batch.len())
        );
        let mut statement = conn.prepare(&sql)?;
        let rows = statement.query_map(rusqlite::params_from_iter(batch), |r| {
            Ok(OverlayDoc {
                gene_id: r.get(0)?,
                content: r.get(1)?,
                complement: r.get(2)?,
                source_id: r.get(3)?,
            })
        })?;
        for document in rows {
            documents.push(document?);
        }
    }
    let overlay = match cached {
        Some(cached) => cached.overlay,
        None => Arc::new(Overlay::new(dir)?),
    };
    overlay.apply(&changed, &documents)?;
    state.overlay = Some(CachedOverlay {
        gen,
        seq,
        overlay: overlay.clone(),
    });
    Ok(Some(overlay))
}
