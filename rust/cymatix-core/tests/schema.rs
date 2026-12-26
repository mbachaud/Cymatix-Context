//! Creating and upgrading a store (`scripts/parity/schema_vectors.py`).

mod common;

use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::Duration;

use cymatix_core::schema::{prepare, Options, Prepared};
use cymatix_core::writer::Writer;
use flate2::read::GzDecoder;
use rusqlite::types::Value as Sql;
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{config, sha256, TempDir, NOW};

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/schema_vectors.json")).unwrap()
}

/// A store as 0.14.0 left it.
fn old_store(dir: &TempDir) -> PathBuf {
    let path = dir.path("old.db");
    let mut bytes = Vec::new();
    GzDecoder::new(&include_bytes!("data/store-0.14.db.gz")[..])
        .read_to_end(&mut bytes)
        .unwrap();
    std::fs::write(&path, bytes).unwrap();
    path
}

/// The rows of a query as JSON lists.
fn rows(db: &Connection, sql: &str) -> Value {
    let mut query = db.prepare(sql).unwrap();
    let width = query.column_count();
    let row = |row: &rusqlite::Row<'_>| {
        let cell = |i| match row.get::<_, Sql>(i).unwrap() {
            Sql::Null => Value::Null,
            Sql::Integer(n) => json!(n),
            Sql::Real(x) => json!(x),
            Sql::Text(s) => json!(s),
            Sql::Blob(_) => panic!("no blob is expected"),
        };
        Ok((0..width).map(cell).collect::<Value>())
    };
    let rows = query.query_map([], row).unwrap();
    rows.collect::<Result<_, _>>().unwrap()
}

const MASTER: &str = "SELECT name, sql FROM sqlite_master ORDER BY name";

fn prepared(path: &Path) -> Prepared {
    let mut db = Connection::open(path).unwrap();
    prepare(&mut db, Options::default(), NOW).unwrap()
}

#[test]
fn a_new_store_has_pythons_schema() {
    let mut db = Connection::open_in_memory().unwrap();
    let done = prepare(&mut db, Options::default(), NOW).unwrap();
    assert_eq!(done, Prepared::Created);
    // The upgraded store of the vectors has all of it too.
    assert_eq!(rows(&db, MASTER), vectors()["master"]);
    let local = json!([["local", "Local Org (default)", "local", NOW, null]]);
    assert_eq!(rows(&db, "SELECT * FROM orgs"), local);
    assert_eq!(rows(&db, "SELECT * FROM tagidx_state"), json!([[0, 0, 1]]));
    assert_eq!(rows(&db, "SELECT * FROM tag_clean_gen"), json!([[0, 0]]));
    let tracked = rows(&db, "SELECT * FROM sidecar_delta_state");
    assert_eq!(tracked, json!([[0, 1]]));
    let again = prepare(&mut db, Options::default(), NOW).unwrap();
    assert_eq!(again, Prepared::Current);
}

#[test]
fn a_lean_store_lacks_two_indexes_until_it_is_opened_without_the_switch() {
    let mut db = Connection::open_in_memory().unwrap();
    let lean = Options {
        lean: true,
        ..Options::default()
    };
    prepare(&mut db, lean, NOW).unwrap();
    assert_eq!(prepare(&mut db, lean, NOW).unwrap(), Prepared::Current);
    let left_out = ["idx_promoter_value", "idx_entity_graph_entity"].map(String::from);
    let full = prepare(&mut db, Options::default(), NOW).unwrap();
    assert_eq!(full, Prepared::Upgraded(left_out.to_vec()));
}

#[test]
fn a_0_14_store_is_upgraded() {
    let dir = TempDir::new("schema");
    let path = old_store(&dir);
    let Prepared::Upgraded(added) = prepared(&path) else {
        panic!("it lacks the change log");
    };
    assert_eq!(added.len(), 5, "{added:?}");
    let db = Connection::open(&path).unwrap();
    let want = vectors();
    assert_eq!(rows(&db, MASTER), want["master"]);
    for table in [
        "orgs",
        "gene_attribution",
        "sidecar_delta_state",
        "tagidx_state",
        "tag_clean_gen",
        "sidecar_delta",
    ] {
        let found = rows(&db, &format!("SELECT * FROM {table} ORDER BY 1"));
        assert_eq!(found, want[table], "{table}");
    }
    assert_eq!(prepared(&path), Prepared::Current);
}

#[test]
fn an_older_store_is_refused_and_unchanged() {
    let dir = TempDir::new("schema");
    for (broken, named) in [
        ("DROP TABLE harmonic_links", "harmonic_links"),
        ("ALTER TABLE genes DROP COLUMN mtime", "genes.mtime"),
        ("DROP TRIGGER trg_tagidx_genes_ins", "trg_tagidx_genes_ins"),
        ("DROP TABLE genes_fts", "genes_fts"),
    ] {
        let path = old_store(&dir);
        Connection::open(&path)
            .unwrap()
            .execute_batch(broken)
            .unwrap();
        let before = sha256(&std::fs::read(&path).unwrap());
        let mut db = Connection::open(&path).unwrap();
        let error = prepare(&mut db, Options::default(), NOW).unwrap_err();
        let error = error.to_string();
        assert!(error.contains(named) && error.contains("0.15.0"), "{error}");
        drop(db);
        assert_eq!(sha256(&std::fs::read(&path).unwrap()), before);
    }
}

#[test]
fn a_database_of_another_program_is_left_alone() {
    let mut db = Connection::open_in_memory().unwrap();
    db.execute_batch("CREATE TABLE songs (title)").unwrap();
    let error = prepare(&mut db, Options::default(), NOW).unwrap_err();
    assert!(error.to_string().contains("another program"), "{error}");
    assert_eq!(
        rows(&db, "SELECT name FROM sqlite_master"),
        json!([["songs"]])
    );
}

#[test]
fn the_older_text_index_needs_no_view() {
    let mut db = Connection::open_in_memory().unwrap();
    prepare(&mut db, Options::default(), NOW).unwrap();
    db.execute_batch(
        "DROP TABLE genes_fts_vocab; DROP TABLE genes_fts; DROP VIEW genes_fts_source;
         CREATE VIRTUAL TABLE genes_fts USING fts5(gene_id, content, complement);
         CREATE VIRTUAL TABLE genes_fts_vocab USING fts5vocab(genes_fts, instance);",
    )
    .unwrap();
    let again = prepare(&mut db, Options::default(), NOW).unwrap();
    assert_eq!(again, Prepared::Current);
}

#[test]
fn a_dropped_index_comes_back() {
    let dir = TempDir::new("schema");
    let path = dir.copy_fixture("store");
    let db = Connection::open(&path).unwrap();
    db.execute_batch("DROP INDEX idx_promoter_cover").unwrap();
    drop(db);
    let added = vec!["idx_promoter_cover".to_string()];
    assert_eq!(prepared(&path), Prepared::Upgraded(added));
}

#[test]
fn an_index_older_than_a_gap_in_the_change_log_is_not_followed() {
    let mut db = Connection::open_in_memory().unwrap();
    prepare(&mut db, Options::default(), NOW).unwrap();
    db.execute_batch(
        "UPDATE tagidx_state SET gen = 4, dirty = 1; UPDATE sidecar_delta_state SET tracked_from = 2;
         DROP TRIGGER trg_sidecar_delta_upd;",
    )
    .unwrap();
    prepare(&mut db, Options::default(), NOW).unwrap();
    let tracked = rows(&db, "SELECT * FROM sidecar_delta_state");
    assert_eq!(tracked, json!([[0, 5]]));
}

#[test]
fn a_current_store_is_not_written_to() {
    let dir = TempDir::new("schema");
    let path = dir.copy_fixture("store");
    let before = sha256(&std::fs::read(&path).unwrap());
    assert_eq!(prepared(&path), Prepared::Current);
    // Not even the lock is taken: it opens while another program writes.
    let other = Connection::open(&path).unwrap();
    other
        .query_row("PRAGMA journal_mode = WAL", [], |_| Ok(()))
        .unwrap();
    other.execute_batch("BEGIN IMMEDIATE").unwrap();
    assert_eq!(prepared(&path), Prepared::Current);
    drop(other);
    let unchanged = dir.copy_fixture("store");
    assert_eq!(sha256(&std::fs::read(unchanged).unwrap()), before);
}

#[test]
fn programs_that_open_a_new_store_at_once_all_succeed() {
    let dir = TempDir::new("schema");
    for round in 0..5 {
        let path = dir.path(&format!("folder-{round}/new.db"));
        std::thread::scope(|scope| {
            for n in 0..6 {
                let path = &path;
                scope.spawn(move || {
                    let writer = Writer::open(path, &config(), NOW).unwrap();
                    let sql = "INSERT INTO health_log (query) VALUES (?)";
                    writer.write(move |tx| Ok(tx.execute(sql, [n])?)).unwrap();
                });
            }
        });
        let db = Connection::open(&path).unwrap();
        assert_eq!(rows(&db, "SELECT COUNT(*) FROM health_log"), json!([[6]]));
        assert_eq!(rows(&db, MASTER), vectors()["master"]);
    }
}

#[test]
fn a_locked_store_is_waited_for_only_as_long_as_asked() {
    let dir = TempDir::new("schema");
    let path = old_store(&dir);
    let other = Connection::open(&path).unwrap();
    other.execute_batch("BEGIN IMMEDIATE").unwrap();
    let mut config = config();
    config.sqlite_memory.writer_wait = Duration::from_millis(20);
    config.schema.wait = Duration::ZERO;
    let error = Writer::open(&path, &config, NOW).err().unwrap().to_string();
    assert!(error.contains("locked"), "{error}");

    config.schema.wait = Duration::from_secs(20);
    std::thread::scope(|scope| {
        let waiting = scope.spawn(|| Writer::open(&path, &config, NOW).map(drop));
        std::thread::sleep(Duration::from_millis(100));
        other.execute_batch("COMMIT").unwrap();
        drop(other);
        waiting.join().unwrap().unwrap();
    });
}
