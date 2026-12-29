//! An existing store, opened read-only.
//!
//! Every request takes one [`Reader`]. It holds one read transaction, so all
//! its queries see the same state, even while the Python server writes.

use std::cell::Cell;
use std::collections::HashSet;
use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use indexmap::IndexMap;
use rusqlite::{Connection, OpenFlags};

use crate::config::Config;
use crate::document::Document;
use crate::filing_search::Folders;
use crate::scope::Scope;
use crate::sidecars::{self, SidecarState};
use crate::SQLITE_VARIABLE_LIMIT;

/// How long a server that was ended may take to let go of its store.
const LETS_GO: Duration = Duration::from_secs(20);

#[derive(Debug)]
pub enum StoreError {
    /// The file is missing, or is not a Cymatix store.
    Open {
        path: PathBuf,
        reason: String,
    },
    Sqlite(rusqlite::Error),
    /// A search kernel or a sidecar failed.
    Kernel(String),
    /// A row that was asked for by name is damaged.
    Unreadable(String),
    /// Nothing was stored.
    Write(String),
    /// This engine was opened without the right to write.
    ReadOnly,
}

impl fmt::Display for StoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Open { path, reason } => {
                write!(f, "cannot open the store {}: {reason}", path.display())
            }
            Self::Sqlite(e) => {
                write!(f, "store query failed: {e}")?;
                match e.sqlite_error() {
                    Some(code) => write!(f, " (SQLite code {})", code.extended_code),
                    None => Ok(()),
                }
            }
            Self::Kernel(e) => write!(f, "search failed: {e}"),
            Self::Unreadable(e) => write!(f, "cannot read {e}"),
            Self::Write(e) => write!(f, "the write failed: {e}"),
            Self::ReadOnly => f.write_str("this server is read-only"),
        }
    }
}

impl std::error::Error for StoreError {}

impl From<rusqlite::Error> for StoreError {
    fn from(e: rusqlite::Error) -> Self {
        Self::Sqlite(e)
    }
}

/// What this store has. One written by an older version lacks some tables and
/// columns; Python adds them when it opens the store, empty.
#[derive(Debug, Default)]
pub struct Features {
    tables: HashSet<String>,
    gene_columns: HashSet<String>,
}

impl Features {
    pub fn has_table(&self, name: &str) -> bool {
        self.tables.contains(name)
    }

    pub fn has_gene_column(&self, name: &str) -> bool {
        self.gene_columns.contains(name)
    }

    fn read(conn: &Connection) -> rusqlite::Result<Self> {
        let names = |sql: &str| -> rusqlite::Result<HashSet<String>> {
            conn.prepare_cached(sql)?
                .query_map([], |row| row.get(0))?
                .collect()
        };
        Ok(Self {
            tables: names("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")?,
            gene_columns: names("SELECT name FROM pragma_table_info('genes')")?,
        })
    }
}

impl From<String> for StoreError {
    fn from(e: String) -> Self {
        Self::Kernel(e)
    }
}

struct Pooled {
    conn: Connection,
    /// The document count, and the `data_version` it was counted at. That
    /// number changes when another connection commits.
    count: Cell<Option<(i64, i64)>>,
}

pub struct Store {
    path: PathBuf,
    cache_size: i64,
    mmap_size: i64,
    idle: Mutex<Vec<Pooled>>,
    sidecars: Arc<SidecarState>,
    folders: Folders,
}

impl Store {
    pub fn open(path: &Path, config: &Config) -> Result<Self, StoreError> {
        let failed = |reason: String| StoreError::Open {
            path: path.to_path_buf(),
            reason,
        };
        if !path.is_file() {
            return Err(failed("no such file".into()));
        }
        wait_for_the_last_server(path);
        let store = Self {
            path: path.to_path_buf(),
            cache_size: config.sqlite_memory.cache_size,
            mmap_size: config.sqlite_memory.mmap_size,
            idle: Mutex::default(),
            sidecars: Arc::default(),
            folders: Folders::default(),
        };
        let reader = store.reader().map_err(|e| failed(e.to_string()))?;
        if !reader.features.has_table("genes") {
            return Err(failed("it has no genes table".into()));
        }
        sidecars::prepare(&reader)?;
        drop(reader);
        Ok(store)
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Closes every file of the store that no question is using.
    pub fn close_idle(&self) {
        let mut idle = self.idle.lock().unwrap_or_else(PoisonError::into_inner);
        idle.clear();
        drop(idle);
        release(&self.path);
    }

    /// A connection of its own for one request, with its transaction open.
    pub fn reader(&self) -> Result<Reader<'_>, StoreError> {
        self.reader_for(None)
    }

    /// The same for somebody who may not see everything.
    pub fn reader_for(&self, scope: Option<Arc<Scope>>) -> Result<Reader<'_>, StoreError> {
        let idle = self
            .idle
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .pop();
        let pooled = match idle {
            Some(pooled) => pooled,
            None => Pooled {
                conn: self.connect()?,
                count: Cell::new(None),
            },
        };
        pooled.conn.execute_batch("BEGIN")?;
        // The first read fixes the state this transaction sees.
        let features = Features::read(&pooled.conn)?;
        Ok(Reader {
            store: self,
            pooled: Some(pooled),
            features,
            scope: scope.filter(|scope| !scope.is_unrestricted()),
            is_unlearned: Cell::new(false),
        })
    }

    /// As `_open_reader_conn`.
    fn connect(&self) -> rusqlite::Result<Connection> {
        let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let conn = Connection::open_with_flags(&self.path, flags)?;
        conn.busy_timeout(std::time::Duration::from_secs(10))?;
        conn.pragma_update(None, "cache_size", self.cache_size)?;
        conn.pragma_update(None, "mmap_size", self.mmap_size)?;
        conn.pragma_update(None, "temp_store", "MEMORY")?;
        conn.set_prepared_statement_cache_capacity(64);
        Ok(conn)
    }
}

/// The first to open a store shortens the index of its log. Windows refuses that
/// while the server before still has it mapped, and a large one that was ended
/// needs a moment to let go. Other errors are for who opens it next.
pub(crate) fn wait_for_the_last_server(path: &Path) {
    let look = || {
        let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        conn.query_row("SELECT count(*) FROM sqlite_schema", [], |_| Ok(()))
    };
    let is_held = |e: &rusqlite::Error| {
        let code = e.sqlite_error().map(|code| code.extended_code);
        code == Some(rusqlite::ffi::SQLITE_IOERR_TRUNCATE)
    };
    let until = Instant::now() + LETS_GO;
    while path.is_file() && look().is_err_and(|e| is_held(&e)) && Instant::now() < until {
        std::thread::sleep(Duration::from_millis(50));
    }
}

pub struct Reader<'s> {
    store: &'s Store,
    /// Always there until the drop hands it back.
    pooled: Option<Pooled>,
    features: Features,
    /// What may be seen, when that is not everything.
    scope: Option<Arc<Scope>>,
    /// Searches pass over what the store learned from questions.
    is_unlearned: Cell<bool>,
}

/// While it lives, searches pass over what the store learned.
pub(crate) struct WithoutLearning<'r>(&'r Cell<bool>);

impl Drop for WithoutLearning<'_> {
    fn drop(&mut self) {
        self.0.set(false);
    }
}

impl Reader<'_> {
    fn pooled(&self) -> &Pooled {
        self.pooled.as_ref().expect("held until dropped")
    }

    pub fn connection(&self) -> &Connection {
        &self.pooled().conn
    }

    pub fn store_path(&self) -> &Path {
        &self.store.path
    }

    pub(crate) fn sidecar_state(&self) -> &Arc<SidecarState> {
        &self.store.sidecars
    }

    pub(crate) fn folders(&self) -> &Folders {
        &self.store.folders
    }

    pub fn features(&self) -> &Features {
        &self.features
    }

    /// Until the result is dropped, searches find what they would if no
    /// question had taught the store anything: which documents were used, when,
    /// and which together.
    pub(crate) fn without_learning(&self) -> WithoutLearning<'_> {
        self.is_unlearned.set(true);
        WithoutLearning(&self.is_unlearned)
    }

    pub(crate) fn is_unlearned(&self) -> bool {
        self.is_unlearned.get()
    }

    /// A condition for `harmonic_links`: only the seeded ones do not come from
    /// questions.
    pub(crate) fn which_links(&self) -> &'static str {
        match self.is_unlearned() {
            true => "AND source = 'seeded'",
            false => "",
        }
    }

    /// Whether some documents must not be seen.
    pub fn is_limited(&self) -> bool {
        self.scope.is_some()
    }

    /// Those of `ids` that may be seen; `None` for all of them. What is read
    /// by [`Reader::documents`] is limited already.
    pub fn visible(&self, ids: &[String]) -> Result<Option<HashSet<String>>, StoreError> {
        let Some(scope) = &self.scope else {
            return Ok(None);
        };
        let has_owners = self.features.has_table("gene_attribution");
        scope.visible(self.connection(), has_owners, ids).map(Some)
    }

    /// Leaves out of `items` what must not be seen.
    pub fn keep_visible<T>(
        &self,
        items: &mut Vec<T>,
        id: impl Fn(&T) -> &str,
    ) -> Result<(), StoreError> {
        let ids: Vec<String> = match self.is_limited() {
            true => items.iter().map(|item| id(item).to_string()).collect(),
            false => return Ok(()),
        };
        if let Some(visible) = self.visible(&ids)? {
            items.retain(|item| visible.contains(id(item)));
        }
        Ok(())
    }

    /// How many documents the store holds. Counting takes about 25 ms per
    /// million, so an unchanged store is counted once per connection.
    pub fn corpus_size(&self) -> Result<i64, StoreError> {
        let conn = self.connection();
        let version = conn
            .prepare_cached("PRAGMA data_version")?
            .query_row([], |row| row.get(0))?;
        if let Some((at, count)) = self.pooled().count.get() {
            if at == version {
                return Ok(count);
            }
        }
        let count = conn
            .prepare_cached("SELECT COUNT(*) FROM genes")?
            .query_row([], |row| row.get(0))?;
        self.pooled().count.set(Some((version, count)));
        Ok(count)
    }

    /// The documents with these ids, in the order asked. An id that is not
    /// there, or whose row cannot be read, is left out.
    pub fn documents(
        &self,
        ids: &[String],
        now: f64,
    ) -> Result<IndexMap<String, Document>, StoreError> {
        let visible = self.visible(ids)?;
        let ids: Vec<&String> = ids
            .iter()
            .filter(|id| visible.as_ref().is_none_or(|v| v.contains(*id)))
            .collect();
        let mut found: IndexMap<String, Option<Document>> =
            ids.iter().map(|id| (id.to_string(), None)).collect();
        for part in ids.chunks(SQLITE_VARIABLE_LIMIT) {
            let sql = format!(
                "SELECT * FROM genes WHERE gene_id IN ({})",
                placeholders(part.len())
            );
            let mut statement = self.connection().prepare(&sql)?;
            let mut rows = statement.query(rusqlite::params_from_iter(part))?;
            while let Some(row) = rows.next()? {
                if let Ok(mut document) = Document::from_row(row, now) {
                    if self.is_unlearned() {
                        document.co_activated_with.clear();
                    }
                    found.insert(document.gene_id.clone(), Some(document));
                }
            }
        }
        Ok(found
            .into_iter()
            .filter_map(|(id, document)| Some((id, document?)))
            .collect())
    }
}

impl Drop for Reader<'_> {
    fn drop(&mut self) {
        if let Some(pooled) = self.pooled.take() {
            // A connection that cannot end its transaction is closed instead.
            if pooled.conn.execute_batch("ROLLBACK").is_ok() {
                self.store
                    .idle
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner)
                    .push(pooled);
            }
        }
    }
}

/// Those of `ids` that belong to somebody other than `party`
/// (`_party_visible_ids`, the other way round).
pub(crate) fn hidden_from(
    reader: &Reader<'_>,
    party: &str,
    ids: &[String],
) -> Result<HashSet<String>, StoreError> {
    let mut hidden = HashSet::new();
    if !reader.features().has_table("gene_attribution") {
        return Ok(hidden);
    }
    for batch in ids.chunks(500) {
        let sql = format!(
            "SELECT gene_id FROM gene_attribution WHERE gene_id IN ({}) AND party_id != ?",
            placeholders(batch.len())
        );
        let mut find = reader.connection().prepare_cached(&sql)?;
        let given = batch.iter().map(String::as_str).chain([party]);
        for id in find.query_map(rusqlite::params_from_iter(given), |row| row.get(0))? {
            hidden.insert(id?);
        }
    }
    Ok(hidden)
}

/// `?,?,?` for an `IN (...)` list.
pub(crate) fn placeholders(n: usize) -> String {
    let mut marks = "?,".repeat(n);
    marks.pop();
    marks
}

/// Closes the files of a store that the search kernels keep open between
/// questions.
pub fn release(store: &Path) {
    let beside = |suffix: &str| format!("{}{suffix}", store.display());
    crate::kernels::scan::clear_pool_path(&beside(""));
    crate::kernels::bm25::clear_pool(Some(&beside(".tantivy")));
    crate::kernels::tagidx::release(Some(&beside(".tagidx")));
}

#[cfg(test)]
mod tests {
    use rusqlite::ffi;

    use super::StoreError;

    /// "disk I/O error" alone stands for some thirty different failures.
    #[test]
    fn a_failed_query_names_the_exact_code() {
        let error = ffi::Error::new(ffi::SQLITE_IOERR_SHMOPEN);
        let error = StoreError::from(rusqlite::Error::SqliteFailure(error, None));
        let text = error.to_string();
        assert!(text.ends_with("(SQLite code 4618)"), "{text}");
    }
}
