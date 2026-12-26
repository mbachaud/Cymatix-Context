//! The tables of a store: creating them, and adding what a store of an older
//! version lacks (`storage/ddl.py`).
//!
//! Python also searches for damage at every start, which reads the whole
//! store: documents without signals or with an unknown tier, and documents
//! missing from the text index. This engine stores a document completely or
//! not at all, and does not search.

use std::collections::HashSet;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use rusqlite::{params, Connection, ErrorCode, OptionalExtension, Transaction};
use serde::Deserialize;

use crate::ownership;
use crate::store::StoreError;

/// What Python creates, in its order (`scripts/parity/schema_vectors.py`).
#[derive(Deserialize)]
struct Schema {
    objects: Vec<Object>,
    /// Indexes that `CYMATIX_LEAN_INDEXES` leaves out.
    not_when_lean: HashSet<String>,
}

#[derive(Deserialize)]
struct Object {
    name: String,
    sql: String,
}

impl Object {
    fn is_index(&self) -> bool {
        self.sql.starts_with("CREATE INDEX")
    }
}

static SCHEMA: LazyLock<Schema> =
    LazyLock::new(|| serde_json::from_str(include_str!("schema.json")).expect("valid schema.json"));

/// Tables and columns of a store as it is created now.
static COLUMNS: LazyLock<Vec<(String, HashSet<String>)>> = LazyLock::new(|| {
    let conn = Connection::open_in_memory().expect("a store in memory");
    for object in &SCHEMA.objects {
        conn.execute_batch(&object.sql).expect("valid schema.json");
    }
    let is_table = |object: &&Object| {
        object.sql.starts_with("CREATE TABLE") || object.sql.starts_with("CREATE VIRTUAL TABLE")
    };
    let tables = SCHEMA.objects.iter().filter(is_table);
    tables
        .map(|t| (t.name.clone(), columns(&conn, &t.name).expect("a table")))
        .collect()
});

/// The log of changes since an index was built. Stores have it since 0.14.1;
/// everything else a 0.14.0 store has too.
const CHANGE_LOG: [&str; 5] = [
    "sidecar_delta",
    "sidecar_delta_state",
    "trg_sidecar_delta_ins",
    "trg_sidecar_delta_del",
    "trg_sidecar_delta_upd",
];
const TEXT_VIEW: &str = "genes_fts_source";

fn is_change_log(name: &str) -> bool {
    CHANGE_LOG.contains(&name)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Prepared {
    Created,
    /// The names of what was added.
    Upgraded(Vec<String>),
    /// Had everything; nothing was written.
    Current,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Options {
    /// Leave out the indexes that another one covers.
    pub lean: bool,
    /// How long to wait while another program holds the store, which may be
    /// building an index for minutes.
    pub wait: Duration,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            lean: false,
            wait: Duration::from_secs(3600),
        }
    }
}

/// Repeats `open` while another program has the store locked.
pub fn when_unlocked<T>(
    wait: Duration,
    mut open: impl FnMut() -> Result<T, StoreError>,
) -> Result<T, StoreError> {
    let started = Instant::now();
    let mut pause = Duration::from_millis(500);
    let mut is_told = false;
    loop {
        let error = match open() {
            Err(error) if is_locked(&error) => error,
            done => return done,
        };
        let left = wait.saturating_sub(started.elapsed());
        if left.is_zero() {
            return Err(error);
        }
        if !is_told {
            log::warn!(
                "another program has the store locked, maybe to build an index; trying for up to \
                 {} s (CYMATIX_INIT_DB_LOCK_WAIT_S)",
                wait.as_secs()
            );
            is_told = true;
        }
        std::thread::sleep(pause.min(left));
        pause = (pause * 2).min(Duration::from_secs(5));
    }
}

fn is_locked(error: &StoreError) -> bool {
    let StoreError::Sqlite(rusqlite::Error::SqliteFailure(error, _)) = error else {
        return false;
    };
    matches!(
        error.code,
        ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked
    )
}

/// Refuses a file that is no store, or one too old to be brought up to date.
pub fn check(conn: &Connection) -> Result<(), StoreError> {
    match state(conn, false)? {
        State::Foreign(reason) => Err(StoreError::Write(reason)),
        _ => Ok(()),
    }
}

/// What a store lacks, by the names this program gives them.
#[derive(Debug, Default)]
pub struct Missing {
    pub tables: Vec<&'static str>,
    pub others: Vec<&'static str>,
}

pub fn missing(conn: &Connection) -> Result<Missing, StoreError> {
    let have: HashSet<String> = conn
        .prepare("SELECT name FROM sqlite_master")?
        .query_map([], |row| row.get(0))?
        .collect::<Result<_, _>>()?;
    let mut missing = Missing::default();
    for object in SCHEMA.objects.iter().filter(|o| !have.contains(&o.name)) {
        match COLUMNS.iter().any(|(table, _)| *table == object.name) {
            true => missing.tables.push(&object.name),
            false => missing.others.push(&object.name),
        }
    }
    Ok(missing)
}

/// Makes the store in `conn` ready to be written to, in one transaction.
pub fn prepare(conn: &mut Connection, options: Options, now: f64) -> Result<Prepared, StoreError> {
    // Look before taking the write lock: a current store must open while
    // another program writes to it.
    if let State::Current = state(conn, options.lean)? {
        return Ok(Prepared::Current);
    }
    let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    let (prepared, missing) = match state(&tx, options.lean)? {
        State::Current => return Ok(Prepared::Current),
        State::Foreign(reason) => return Err(StoreError::Write(reason)),
        State::New(missing) => (Prepared::Created, missing),
        State::Older(missing) => {
            let names = missing.iter().map(|object| object.name.clone()).collect();
            (Prepared::Upgraded(names), missing)
        }
    };
    for object in &missing {
        tx.execute_batch(&object.sql)?;
    }
    if missing.iter().any(|object| is_change_log(&object.name)) {
        // Changes may have gone unseen.
        tx.execute("DELETE FROM sidecar_delta_state", [])?;
    }
    first_rows(&tx, now)?;
    if missing.iter().any(|object| object.name == CHANGE_LOG[0]) {
        ownership::file_parents(&tx, now)?;
    }
    tx.commit()?;
    Ok(prepared)
}

enum State {
    New(Vec<&'static Object>),
    Older(Vec<&'static Object>),
    Current,
    /// Too old, or not a store. Says why.
    Foreign(String),
}

fn state(conn: &Connection, lean: bool) -> Result<State, StoreError> {
    let have: HashSet<String> = conn
        .prepare("SELECT name FROM sqlite_master")?
        .query_map([], |row| row.get(0))?
        .collect::<Result<_, _>>()?;
    let wanted = SCHEMA
        .objects
        .iter()
        .filter(|object| !(lean && SCHEMA.not_when_lean.contains(&object.name)));
    let mut missing: Vec<&Object> = wanted.filter(|o| !have.contains(&o.name)).collect();
    if have.is_empty() {
        return Ok(State::New(missing));
    }
    if !have.contains("genes") {
        let reason = "it is a database of another program: it has no genes table";
        return Ok(State::Foreign(reason.into()));
    }
    if missing.iter().any(|object| object.name == TEXT_VIEW) && has_own_text(conn)? {
        missing.retain(|object| object.name != TEXT_VIEW);
    }
    let too_old = |what: String| {
        State::Foreign(format!(
            "it was made by a version before 0.14 and has no {what}. Open it once with version \
             0.15.0 (pip install cymatix-context==0.15.0, then cymatix-server) to bring it up to \
             date, or serve it with --read-only"
        ))
    };
    let is_expected = |object: &Object| {
        object.is_index() || object.name == TEXT_VIEW || is_change_log(&object.name)
    };
    if let Some(object) = missing.iter().find(|object| !is_expected(object)) {
        return Ok(too_old(object.name.clone()));
    }
    for (table, wanted) in COLUMNS.iter().filter(|(table, _)| have.contains(table)) {
        let have = columns(conn, table)?;
        if let Some(column) = wanted.iter().find(|column| !have.contains(*column)) {
            return Ok(too_old(format!("{table}.{column}")));
        }
    }
    if missing.is_empty() && has_first_rows(conn)? {
        return Ok(State::Current);
    }
    Ok(State::Older(missing))
}

fn columns(conn: &Connection, table: &str) -> rusqlite::Result<HashSet<String>> {
    conn.prepare_cached("SELECT name FROM pragma_table_info(?)")?
        .query_map([table], |row| row.get(0))?
        .collect()
}

/// Whether the text index is of the older kind, which needs no view.
fn has_own_text(conn: &Connection) -> rusqlite::Result<bool> {
    let sql = "SELECT sql FROM sqlite_master WHERE name = 'genes_fts'";
    let sql: Option<String> = conn.query_row(sql, [], |row| row.get(0)).optional()?;
    Ok(sql.is_some_and(|sql| !sql.replace(' ', "").contains("content=")))
}

fn has_first_rows(conn: &Connection) -> rusqlite::Result<bool> {
    conn.query_row(
        "SELECT EXISTS (SELECT 1 FROM tag_clean_gen WHERE id = 0) \
         AND EXISTS (SELECT 1 FROM tagidx_state WHERE id = 0) \
         AND EXISTS (SELECT 1 FROM sidecar_delta_state WHERE id = 0) \
         AND EXISTS (SELECT 1 FROM orgs WHERE org_id = 'local')",
        [],
        |row| row.get(0),
    )
}

fn first_rows(tx: &Transaction<'_>, now: f64) -> rusqlite::Result<()> {
    tx.execute_batch(
        "INSERT OR IGNORE INTO tagidx_state (id, gen, dirty) VALUES (0, 0, 1);
         INSERT OR IGNORE INTO tag_clean_gen (id, n) VALUES (0, 0);",
    )?;
    // Clean: nothing has changed since build `gen`. Dirty: what changed is
    // unknown, so only the next build can be followed.
    tx.execute_batch(
        "INSERT OR IGNORE INTO sidecar_delta_state (id, tracked_from) \
         SELECT 0, CASE WHEN dirty = 0 THEN gen ELSE gen + 1 END FROM tagidx_state WHERE id = 0;",
    )?;
    tx.execute(
        "INSERT OR IGNORE INTO orgs (org_id, display_name, trust_domain, created_at) \
         VALUES ('local', 'Local Org (default)', 'local', ?)",
        params![now],
    )?;
    Ok(())
}
