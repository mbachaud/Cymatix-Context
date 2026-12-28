//! What a question changes in the store (`scripts/parity/learning_vectors.py`).
//! Whole tables against Python's: `scripts/parity/write_check.py`.

mod common;

use std::path::Path;
use std::sync::{mpsc, Arc};
use std::time::Duration;

use cymatix_core::clock::FixedClock;
use cymatix_core::config::Config;
use cymatix_core::document::{Signals, Tags};
use cymatix_core::engine::{Access, Engine, Look};
use cymatix_core::learning::{harmonic_weights, learn, synthetic_session};
use cymatix_core::store::Store;
use cymatix_core::writer::Checkpoint;
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{first_difference, fixture, TempDir, NOW};

/// The settings of the other tests, with a store that learns.
fn config() -> Config {
    let mut config = common::config();
    config.retrieval.learn_from_questions = true;
    config
}

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/learning_vectors.json")).unwrap()
}

fn open(path: &Path, config: Config) -> Engine {
    let env = |name: &str| (name == "CYMATIX_PARTY_ID").then(|| "parity-caller".to_string());
    let clock = Arc::new(FixedClock(NOW));
    Engine::open(path, config, Access::ReadWrite, clock, &env).unwrap()
}

fn ask(engine: &Engine, request: Value) -> Value {
    let answer = engine.context(request.as_object().unwrap(), false).unwrap();
    assert_eq!(answer.status, 200, "{}", answer.body);
    answer.body[0].clone()
}

fn one<T: rusqlite::types::FromSql>(path: &Path, sql: &str) -> T {
    let db = Connection::open(path).unwrap();
    db.query_row(sql, [], |row| row.get(0)).unwrap()
}

/// Everything a question can teach the store.
fn learned(path: &Path) -> [i64; 3] {
    [
        "SELECT COUNT(*) FROM genes WHERE epigenetics LIKE '%\"last_accessed\":1798000000.0%'",
        "SELECT COUNT(*) FROM harmonic_links",
        "SELECT TOTAL(LENGTH(epigenetics)) FROM genes",
    ]
    .map(|sql| one::<f64>(path, &format!("SELECT TOTAL(n) FROM (SELECT ({sql}) AS n)")) as i64)
}

#[test]
fn columns_are_written_as_the_models_write_them() {
    let vectors = vectors();
    let rows = vectors["rewritten"].as_array().unwrap();
    assert!(rows.len() > 200);
    for row in rows {
        let text = row[1].as_str().unwrap();
        let got = match row[0].as_str().unwrap() {
            "promoter" => Tags::parse(text).map(|t| t.to_json()),
            _ => Signals::parse(text, NOW).map(|s| s.to_json()),
        };
        assert_eq!(got.as_deref(), row[2].as_str(), "{text}");
    }
}

#[test]
fn touches_and_links_equal_pythons() {
    let dir = TempDir::new("learning");
    let path = dir.copy_fixture("store");
    let mut db = Connection::open(&path).unwrap();
    let vectors = vectors();
    let rows = vectors["touched"].as_array().unwrap();
    let ids: Vec<String> = (0..rows.len()).map(|n| format!("d{n}")).collect();
    for (id, row) in ids.iter().zip(rows) {
        let sql =
            "INSERT INTO genes (gene_id, content, epigenetics, chromatin) VALUES (?, '', ?, 1)";
        db.execute(sql, [Some(id.as_str()), row["before"].as_str()])
            .unwrap();
    }
    let tx = db.transaction().unwrap();
    learn(&tx, &ids, NOW).unwrap();
    tx.commit().unwrap();
    for (id, row) in ids.iter().zip(rows) {
        let sql = "SELECT epigenetics, chromatin FROM genes WHERE gene_id = ?";
        let got: (String, i64) = db
            .query_row(sql, [id], |r| Ok((r.get(0)?, r.get(1)?)))
            .unwrap();
        assert_eq!(got.0, row["after"].as_str().unwrap(), "{}", row["before"]);
        assert_eq!(got.1, row["chromatin"], "{}", row["before"]);
    }
}

#[test]
fn harmonic_weights_equal_pythons() {
    let store = Store::open(&fixture("store"), &config()).unwrap();
    let reader = store.reader().unwrap();
    let mut some = 0;
    for group in vectors()["weights"].as_array().unwrap() {
        let ids: Vec<String> = serde_json::from_value(group["ids"].clone()).unwrap();
        let documents = reader.documents(&ids, NOW).unwrap();
        let documents: Vec<_> = documents.into_values().collect();
        let weights = harmonic_weights(&documents, group["width"].as_f64().unwrap());
        some += weights.len();
        let found = first_difference(&group["weights"], &json!(weights), "");
        assert!(found.is_none(), "{}", found.unwrap());
    }
    assert!(some > 50);
}

#[test]
fn a_question_teaches_the_store() {
    let dir = TempDir::new("learning");
    let path = dir.copy_fixture("store");
    let engine = open(&path, config());
    let before = learned(&path);
    let body = ask(&engine, json!({"query": "cache eviction policy"}));
    let after = learned(&path);
    let top = body["delivery"]["delivered_gene_ids"][0].as_str().unwrap();
    assert!(
        after[0] >= 2 && after[1] > before[1],
        "{before:?} {after:?}"
    );
    let sql = "SELECT top_gene_id FROM cwola_log";
    assert_eq!(one::<String>(&path, sql), top);
}

/// The two logs are about the question, not about the documents.
#[test]
fn read_only_still_logs_health_and_cwola() {
    for request in [
        json!({"query": "cache eviction policy", "read_only": true}),
        json!({"query": "cache eviction policy", "clean": true}),
    ] {
        let dir = TempDir::new("learning");
        let path = dir.copy_fixture("store");
        let engine = open(&path, config());
        let before = learned(&path);
        ask(&engine, request);
        assert_eq!(before, learned(&path));
        for table in ["health_log", "cwola_log"] {
            assert_eq!(
                one::<i64>(&path, &format!("SELECT COUNT(*) FROM {table}")),
                1
            );
        }
        // `clean` alone means read-only; saying otherwise wins.
        let more = json!({"query": "cache eviction policy", "clean": true, "read_only": false});
        ask(&engine, more);
        assert_ne!(before, learned(&path));
    }
}

/// So asking again gives the same answer. The logs, which the store
/// calibrates itself with, go on.
#[test]
fn unless_told_to_learn_questions_are_logged_and_teach_nothing() {
    let dir = TempDir::new("learning");
    let path = dir.copy_fixture("store");
    // Off is the default.
    let engine = open(&path, common::config());
    let before = learned(&path);
    let query = "cache eviction policy";
    // The setting wins: a request can refuse to teach, not insist on it.
    let request = json!({"query": query, "read_only": false, "ignore_delivered": true});
    let first = ask(&engine, request.clone());
    engine.context_window(query, "", None, None).unwrap();
    let again = ask(&engine, request);
    assert_eq!(first["content"], again["content"]);
    assert_eq!(before, learned(&path));
    // The chat proxy writes only one of the two.
    assert_eq!(one::<i64>(&path, "SELECT COUNT(*) FROM cwola_log"), 2);
    assert_eq!(one::<i64>(&path, "SELECT COUNT(*) FROM health_log"), 3);

    // `cymatix query --learn` asks for it.
    let look = Look {
        query,
        k: None,
        decoder: None,
        learns: true,
    };
    engine.look(&look).unwrap();
    assert_ne!(before, learned(&path));
}

#[test]
fn an_answer_without_documents_is_only_logged_as_asked() {
    let dir = TempDir::new("learning");
    let path = dir.copy_fixture("store");
    let engine = open(&path, config());
    ask(&engine, json!({"query": "qwertyuiop asdfghjkl"}));
    assert_eq!(one::<i64>(&path, "SELECT COUNT(*) FROM health_log"), 0);
    let sql = "SELECT COUNT(*) FROM cwola_log WHERE top_gene_id IS NULL";
    assert_eq!(one::<i64>(&path, sql), 1);
}

#[test]
fn a_locked_store_still_answers() {
    let dir = TempDir::new("learning");
    let path = dir.copy_fixture("store");
    let mut config = config();
    config.sqlite_memory.writer_wait = Duration::from_millis(100);
    let engine = open(&path, config);
    let other = Connection::open(&path).unwrap();
    other.execute_batch("BEGIN IMMEDIATE").unwrap();
    let request = json!({"query": "cache eviction policy"});
    let locked = ask(&engine, request.clone());
    assert!(locked["delivery"]["delivered_count"].as_i64().unwrap() > 0);
    other.execute_batch("ROLLBACK").unwrap();
    assert_eq!(one::<i64>(&path, "SELECT COUNT(*) FROM cwola_log"), 0);
    ask(&engine, request);
    assert_eq!(one::<i64>(&path, "SELECT COUNT(*) FROM cwola_log"), 1);
}

/// `"syn_" + sha1("127.0.0.1:1797999900")[:12]`
/// A question that waits for the writer with the store still open for reading
/// would keep the writer from starting the log over, and both would wait.
#[test]
fn questions_that_learn_do_not_keep_the_log_from_being_emptied() {
    let dir = TempDir::new("learning");
    let path = dir.copy_fixture("store");
    let engine = open(&path, config());
    let text = "x".repeat(70 << 20);
    let query = "how does the cache expire entries";
    let (go, wait) = mpsc::channel::<()>();
    let pause = || std::thread::sleep(Duration::from_millis(500));
    std::thread::scope(|scope| {
        // The writer is busy, then makes a checkpoint, then stores what the
        // questions left behind.
        let busy = scope.spawn(|| {
            engine.write(move |tx, _| {
                tx.execute("INSERT INTO health_log (query) VALUES (?)", [text])?;
                wait.recv().unwrap();
                Ok(())
            })
        });
        pause();
        let checkpoint = scope.spawn(|| engine.checkpoint(Checkpoint::Routine));
        pause();
        let questions = [
            scope.spawn(|| drop(ask(&engine, json!({ "query": query })))),
            scope.spawn(|| drop(engine.context_window(query, "", None, None).unwrap())),
        ];
        pause();
        assert!(questions.iter().all(|question| !question.is_finished()));
        go.send(()).unwrap();
        busy.join().unwrap().unwrap();
        checkpoint.join().unwrap().unwrap();
    });
    let size = std::fs::metadata(dir.path("store.db-wal")).unwrap().len();
    assert!(size < 16 << 20, "{size}");
}

#[test]
fn a_caller_without_a_session_gets_one_by_address_and_time() {
    let mut config = config();
    let id = synthetic_session("127.0.0.1", NOW, &config).unwrap();
    assert_eq!(id, "syn_ed259c6c51d9");
    assert_eq!(
        synthetic_session("127.0.0.1", NOW + 199.0, &config),
        Some(id.clone())
    );
    assert_ne!(
        synthetic_session("127.0.0.1", NOW + 200.0, &config),
        Some(id.clone())
    );
    assert_ne!(synthetic_session("::1", NOW, &config), Some(id));
    config.session.synthetic_session_enabled = false;
    assert_eq!(synthetic_session("127.0.0.1", NOW, &config), None);
}
