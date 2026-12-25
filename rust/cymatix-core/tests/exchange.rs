//! Saving what was asked and answered. Whole tables against Python's:
//! `scripts/parity/write_check.py`.

mod common;

use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

use cymatix_core::clock::FixedClock;
use cymatix_core::engine::{Access, Engine};
use cymatix_core::upsert::gene_id;
use cymatix_core::writer::Writer;
use rusqlite::Connection;
use serde_json::json;

use common::{config, TempDir, NOW};

fn open(path: &Path) -> Engine {
    let clock = Arc::new(FixedClock(NOW));
    Engine::open(path, config(), Access::ReadWrite, clock, &|_| None).unwrap()
}

fn text(path: &Path, sql: &str) -> Option<String> {
    let db = Connection::open(path).unwrap();
    db.query_row(sql, [], |r| r.get(0)).unwrap()
}

const SAVED: &str = "SELECT COUNT(*) || '' FROM genes WHERE content LIKE 'User query: %'";

#[test]
fn an_exchange_becomes_a_document_of_its_party() {
    let dir = TempDir::new("exchange");
    let path = dir.copy_fixture("store");
    let engine = open(&path);
    let query = "é".repeat(250);
    let answer = "ü".repeat(350);
    engine.learn(query.clone(), answer.clone(), Some("party".into()));
    engine.learn("short".into(), "answer".into(), None);
    engine.close();

    let content = format!("User query: {query}\n\nAssistant response: {answer}");
    // The same exchange of another party is another document.
    let id = gene_id(&format!("party\0{content}"));
    let of = |column: &str| {
        text(
            &path,
            &format!("SELECT {column} FROM genes WHERE gene_id = '{id}'"),
        )
    };
    assert_eq!(of("content").unwrap(), content);
    let summary = format!("Q: {} A: {}", "é".repeat(200), "ü".repeat(300));
    assert_eq!(of("complement").unwrap(), summary);
    assert_eq!(of("codons").unwrap(), r#"["exchange"]"#);
    assert!(of("promoter")
        .unwrap()
        .contains(&format!("\"summary\":\"{}\"", "é".repeat(100))));
    let owner = format!("SELECT party_id FROM gene_attribution WHERE gene_id = '{id}'");
    assert_eq!(text(&path, &owner).unwrap(), "party");

    let id = gene_id("User query: short\n\nAssistant response: answer");
    let owner = format!("SELECT COUNT(*) || '' FROM gene_attribution WHERE gene_id = '{id}'");
    assert_eq!(text(&path, &owner).unwrap(), "0");
    assert_eq!(text(&path, SAVED).unwrap(), "2");
}

#[test]
fn another_party_never_finds_it() {
    let dir = TempDir::new("exchange");
    let path = dir.copy_fixture("store");
    let engine = open(&path);
    let ask = |party: &str| {
        let request = json!({"query": "zebrafish budget", "party_id": party});
        let answer = engine.context(request.as_object().unwrap(), false).unwrap();
        answer.body.to_string()
    };
    for n in 0..20 {
        engine.learn(
            format!("zebrafish budget {n}"),
            "secret".into(),
            Some("a".into()),
        );
        assert!(!ask("b").contains("secret"));
    }
    // Even once it counts as an ordinary document.
    engine
        .write(|tx, _| Ok(tx.execute("UPDATE genes SET chromatin = 0", [])?))
        .unwrap();
    assert!(!ask("b").contains("secret"));
    assert!(ask("a").contains("secret"));
}

#[test]
fn closing_saves_what_is_queued() {
    let dir = TempDir::new("exchange");
    let path = dir.copy_fixture("store");
    let engine = open(&path);
    for n in 0..50 {
        engine.learn(format!("question {n}"), "answer".into(), None);
    }
    engine.close();
    assert_eq!(text(&path, SAVED).unwrap(), "50");
}

#[test]
fn closing_does_not_wait_forever() {
    let dir = TempDir::new("exchange");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    writer.submit(|_| {
        std::thread::sleep(Duration::from_secs(3));
        Ok(())
    });
    let started = Instant::now();
    assert!(!writer.close_within(Duration::from_millis(200)));
    assert!(started.elapsed() < Duration::from_secs(2));
}

/// Runs only as the child process of the test below.
#[test]
#[ignore]
fn child_writes_until_killed() {
    let Ok(path) = std::env::var("CYMATIX_TEST_STORE") else {
        return;
    };
    let engine = open(Path::new(&path));
    for n in 0..100_000 {
        engine.learn(
            format!("question {n}"),
            "word ".repeat(400),
            Some("party".into()),
        );
        let request = json!({"query": "cache eviction policy", "session_id": format!("{n}")});
        engine.context(request.as_object().unwrap(), false).unwrap();
    }
}

#[test]
fn killing_the_process_leaves_a_clean_store() {
    let dir = TempDir::new("exchange");
    let path = dir.copy_fixture("store");
    let mut child = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "child_writes_until_killed", "--ignored"])
        .env("CYMATIX_TEST_STORE", &path)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let started = Instant::now();
    let saved = || text(&path, SAVED).unwrap().parse::<i64>().unwrap();
    while saved() < 25 {
        assert!(
            started.elapsed() < Duration::from_secs(60),
            "the child wrote nothing"
        );
        std::thread::sleep(Duration::from_millis(5));
    }
    child.kill().unwrap();
    child.wait().unwrap();

    assert_eq!(text(&path, "PRAGMA integrity_check").unwrap(), "ok");
    let db = Connection::open(&path).unwrap();
    db.execute(
        "INSERT INTO genes_fts(genes_fts, rank) VALUES ('integrity-check', 1)",
        [],
    )
    .unwrap();
    drop(db);
    // Every exchange has its owner, and every owner its exchange.
    let unowned = "SELECT COUNT(*) || '' FROM genes WHERE content LIKE 'User query: %' \
                   AND gene_id NOT IN (SELECT gene_id FROM gene_attribution)";
    assert_eq!(text(&path, unowned).unwrap(), "0");
    let left = "SELECT COUNT(*) || '' FROM gene_attribution \
                WHERE gene_id NOT IN (SELECT gene_id FROM genes)";
    assert_eq!(text(&path, left).unwrap(), "0");
    let before = saved();
    let engine = open(&path);
    engine.learn("after the crash".into(), "answer".into(), None);
    engine.close();
    assert_eq!(saved(), before + 1);
}
