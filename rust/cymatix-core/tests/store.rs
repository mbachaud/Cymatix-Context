//! Opening stores, and reading rows as Python reads them
//! (`scripts/parity/document_vectors.py`).

mod common;

use cymatix_core::document::Document;
use cymatix_core::dump::StageDump;
use cymatix_core::store::Store;
use rusqlite::types::Value as Sql;
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{config, fixture, sha256, TempDir, NOW};

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/document_vectors.json")).unwrap()
}

fn as_json(d: &Document) -> Value {
    let typed: Vec<_> = d
        .typed_co_activated
        .iter()
        .map(|t| json!([t.gene_id, t.relation, t.confidence]))
        .collect();
    json!({
        "gene_id": d.gene_id, "complement": d.complement, "codons": d.codons,
        "content_sha256": sha256(d.content.as_bytes()),
        "domains": d.domains, "entities": d.entities, "summary": d.summary,
        "sequence_index": d.sequence_index,
        "created_at": d.created_at, "decay_score": d.decay_score,
        "co_activated_with": d.co_activated_with, "recent_accesses": d.recent_accesses,
        "typed_co_activated": typed,
        "key_values": d.key_values, "chromatin": d.chromatin, "source_id": d.source_id,
        "source_kind": d.source_kind, "observed_at": d.observed_at, "mtime": d.mtime,
        "volatility_class": d.volatility_class, "authority_class": d.authority_class,
        "repo_root": d.repo_root, "support_span": d.support_span,
        "last_verified_at": d.last_verified_at, "supersedes": d.supersedes,
    })
}

/// `want` is null for a document Python skips.
fn assert_document(id: &str, got: Option<&Document>, want: &Value) {
    match got {
        None => assert!(want.is_null(), "{id} was skipped, Python reads it"),
        Some(d) => assert_eq!(&as_json(d), want, "{id}"),
    }
}

#[test]
fn every_fixture_document_equals_pythons() {
    let vectors = vectors();
    for (name, rows) in vectors["stores"].as_object().unwrap() {
        let store = Store::open(&fixture(name), &config()).unwrap();
        let reader = store.reader().unwrap();
        let rows = rows.as_object().unwrap();
        let ids: Vec<String> = rows.keys().cloned().collect();
        let read = reader.documents(&ids, NOW).unwrap();
        assert!(ids.len() >= 40, "{name}");
        assert_eq!(reader.corpus_size().unwrap(), ids.len() as i64);
        for (id, want) in rows {
            assert_document(id, read.get(id), want);
        }
    }
}

#[test]
fn odd_rows_degrade_like_python() {
    let vectors = vectors();
    let dir = TempDir::new("odd");
    let path = dir.path("odd.db");
    let db = Connection::open(&path).unwrap();
    db.execute_batch(vectors["create"].as_str().unwrap())
        .unwrap();
    let odd = vectors["odd_rows"].as_array().unwrap();
    for case in odd {
        let row = case["row"].as_object().unwrap();
        let columns: Vec<_> = row.keys().cloned().collect();
        let marks = vec!["?"; row.len()].join(",");
        let values = row.values().map(|v| match v {
            Value::Null => Sql::Null,
            Value::Number(n) if n.is_i64() => Sql::Integer(n.as_i64().unwrap()),
            Value::Number(n) => Sql::Real(n.as_f64().unwrap()),
            Value::String(s) => Sql::Text(s.clone()),
            other => panic!("{other}"),
        });
        db.execute(
            &format!("INSERT INTO genes ({}) VALUES ({marks})", columns.join(",")),
            rusqlite::params_from_iter(values),
        )
        .unwrap();
    }
    drop(db);

    let store = Store::open(&path, &config()).unwrap();
    let reader = store.reader().unwrap();
    for case in odd {
        let id = case["row"]["gene_id"].as_str().unwrap().to_string();
        let read = reader.documents(std::slice::from_ref(&id), NOW).unwrap();
        assert_document(
            &format!("{id} {}", case["row"]),
            read.get(&id),
            &case["expect"],
        );
    }
}

#[test]
fn documents_come_back_in_the_order_asked() {
    let store = Store::open(&fixture("store"), &config()).unwrap();
    let reader = store.reader().unwrap();
    let vectors = vectors();
    let mut ids: Vec<String> = vectors["stores"]["store"]
        .as_object()
        .unwrap()
        .iter()
        .filter(|(_, want)| !want.is_null())
        .map(|(id, _)| id.clone())
        .take(20)
        .collect();
    ids.reverse();
    ids.insert(3, "not-there".into());
    let read = reader.documents(&ids, NOW).unwrap();
    ids.remove(3);
    assert_eq!(read.keys().cloned().collect::<Vec<_>>(), ids);
    assert!(reader.documents(&[], NOW).unwrap().is_empty());
}

/// Windows does not shorten a file that is mapped, and a large server that was
/// ended keeps its files mapped for a moment longer.
#[cfg(windows)]
#[test]
fn a_store_opens_right_after_another_server_was_ended() {
    use std::time::Duration;
    let dir = TempDir::new("ended-server");
    let (first, second) = (dir.copy_fixture("store"), dir.path("b.db"));
    let conn = Connection::open(&first).unwrap();
    conn.execute_batch("PRAGMA journal_mode = WAL; CREATE TABLE left_over (x);")
        .unwrap();
    // As an ended server leaves them.
    let beside = |store: &std::path::Path, ending: &str| format!("{}{ending}", store.display());
    for ending in ["", "-wal", "-shm"] {
        std::fs::copy(beside(&first, ending), beside(&second, ending)).unwrap();
    }
    let file = std::fs::File::open(beside(&second, "-shm")).unwrap();
    let held = unsafe { memmap2::Mmap::map(&file).unwrap() };
    let lets_go = std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(500));
        drop(held);
    });
    let store = Store::open(&second, &config());
    lets_go.join().unwrap();
    store.unwrap();
}

#[test]
fn a_store_from_an_older_version_opens() {
    let dir = TempDir::new("older");
    let path = dir.copy_fixture("store");
    let db = Connection::open(&path).unwrap();
    db.execute_batch(
        "DROP TABLE gene_attribution; DROP TABLE filename_index; DROP TABLE harmonic_links;
         ALTER TABLE genes DROP COLUMN repo_root; ALTER TABLE genes DROP COLUMN source_kind;
         ALTER TABLE genes DROP COLUMN observed_at; ALTER TABLE genes DROP COLUMN mtime;
         ALTER TABLE genes DROP COLUMN volatility_class; ALTER TABLE genes DROP COLUMN authority_class;
         ALTER TABLE genes DROP COLUMN last_verified_at; ALTER TABLE genes DROP COLUMN key_values;",
    )
    .unwrap();
    let id: String = db
        .query_row(
            "SELECT gene_id FROM genes WHERE json_valid(promoter) ORDER BY gene_id",
            [],
            |r| r.get(0),
        )
        .unwrap();
    drop(db);

    let store = Store::open(&path, &config()).unwrap();
    let reader = store.reader().unwrap();
    assert!(!reader.features().has_table("gene_attribution"));
    assert!(!reader.features().has_gene_column("mtime"));
    assert!(reader.features().has_table("promoter_index"));
    let read = reader.documents(std::slice::from_ref(&id), NOW).unwrap();
    assert_eq!(read[&id].last_verified_at, None);
    assert!(read[&id].key_values.is_empty() && !read[&id].content.is_empty());
}

#[test]
fn reading_does_not_change_the_file() {
    let dir = TempDir::new("unchanged");
    let path = dir.copy_fixture("store");
    let before = sha256(&std::fs::read(&path).unwrap());
    {
        let store = Store::open(&path, &config()).unwrap();
        let reader = store.reader().unwrap();
        reader.corpus_size().unwrap();
        assert!(
            reader
                .connection()
                .execute("DELETE FROM genes", [])
                .is_err(),
            "the connection must refuse writes"
        );
    }
    assert_eq!(sha256(&std::fs::read(&path).unwrap()), before);
}

#[test]
fn each_reader_sees_one_state_and_the_next_sees_the_last_commit() {
    let dir = TempDir::new("commits");
    let path = dir.copy_fixture("store");
    let writer = Connection::open(&path).unwrap();
    // As the live server runs. Readers do not block this writer.
    writer
        .query_row("PRAGMA journal_mode=WAL", [], |_| Ok(()))
        .unwrap();

    let store = Store::open(&path, &config()).unwrap();
    let first = store.reader().unwrap();
    let before = first.corpus_size().unwrap();
    writer
        .execute(
            "INSERT INTO genes (gene_id, content) VALUES ('new', 'text')",
            [],
        )
        .unwrap();
    let ids = ["new".to_string()];
    assert_eq!(first.corpus_size().unwrap(), before);
    assert!(first.documents(&ids, NOW).unwrap().is_empty());

    let second = store.reader().unwrap();
    assert_eq!(second.corpus_size().unwrap(), before + 1);
    assert_eq!(second.documents(&ids, NOW).unwrap().len(), 1);
    drop((first, second));

    // The pooled connection that counted before the commit counts again.
    for _ in 0..2 {
        let (a, b) = (store.reader().unwrap(), store.reader().unwrap());
        assert_eq!(
            (a.corpus_size().unwrap(), b.corpus_size().unwrap()),
            (before + 1, before + 1)
        );
    }
}

#[test]
fn opening_something_else_names_the_path() {
    let dir = TempDir::new("wrong");
    let missing = dir.path("missing.db");
    let error = |path: &std::path::Path| Store::open(path, &config()).err().unwrap().to_string();
    assert!(error(&missing).contains("missing.db"));
    assert!(!missing.exists(), "opening must not create the file");

    let text = dir.path("notes.db");
    std::fs::write(&text, "just some notes, long enough to have a header").unwrap();
    assert!(error(&text).contains("notes.db"));

    let other = dir.path("other.db");
    Connection::open(&other)
        .unwrap()
        .execute_batch("CREATE TABLE t (x)")
        .unwrap();
    assert!(error(&other).contains("other.db") && error(&other).contains("genes"));
}

#[test]
fn stage_dump_writes_phase_0s_shape() {
    let mut dump = StageDump::new(None);
    dump.put("signals", json!({"domains": ["a"]}));
    dump.put_scores("fused", [("b", 1.0), ("c", 2.0), ("a", 1.0)]);
    dump.put_pairs("tier.fts5", [("z", 0.5), ("a", 0.75)]);
    assert_eq!(
        dump.as_json(),
        json!({
            "version": 1,
            "stages": {
                "signals": {"domains": ["a"]},
                "fused": [["c", 2.0], ["a", 1.0], ["b", 1.0]],
                "tier.fts5": [["z", 0.5], ["a", 0.75]],
            },
            "order": ["signals", "fused", "tier.fts5"],
        })
    );

    let mut some = StageDump::new(Some(vec!["fused".into()]));
    some.put("signals", json!(1));
    some.put("fused", json!([]));
    assert_eq!(some.as_json()["order"], json!(["fused"]));
}
