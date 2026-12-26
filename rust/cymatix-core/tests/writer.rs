//! The one thread that writes to the store.

mod common;

use std::path::Path;
use std::sync::mpsc;
use std::sync::Arc;
use std::time::{Duration, Instant};

use cymatix_core::clock::FixedClock;
use cymatix_core::engine::{Access, Engine};
use cymatix_core::store::StoreError;
use cymatix_core::writer::{Checkpoint, Writer};
use rusqlite::{Connection, Transaction};

use common::{config, sha256, TempDir, NOW};

fn note(tx: &Transaction<'_>, text: &str) -> Result<i64, StoreError> {
    tx.execute("INSERT INTO health_log (query) VALUES (?)", [text])?;
    Ok(tx.last_insert_rowid())
}

fn notes(path: &Path) -> Vec<String> {
    let db = Connection::open(path).unwrap();
    let mut rows = db
        .prepare("SELECT query FROM health_log ORDER BY id")
        .unwrap();
    let rows = rows.query_map([], |r| r.get(0)).unwrap();
    rows.collect::<Result<_, _>>().unwrap()
}

#[test]
fn jobs_run_in_order() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    for n in 1..=5 {
        assert_eq!(writer.write(move |tx| note(tx, &n.to_string())).unwrap(), n);
        // Another connection sees it as soon as the call returns.
        assert_eq!(notes(&path).len(), n as usize);
    }
    assert_eq!(notes(&path), ["1", "2", "3", "4", "5"]);
}

#[test]
fn eight_threads_lose_nothing() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    std::thread::scope(|scope| {
        for _ in 0..8 {
            scope.spawn(|| {
                for _ in 0..20 {
                    writer.write(|tx| note(tx, "x")).unwrap();
                }
            });
        }
    });
    assert_eq!(notes(&path).len(), 160);
}

#[test]
fn an_error_rolls_the_job_back() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    let failed = writer.write(|tx| {
        note(tx, "half")?;
        tx.execute("INSERT INTO no_such_table VALUES (1)", [])?;
        Ok(())
    });
    assert!(failed.unwrap_err().to_string().contains("no_such_table"));
    writer.write(|tx| note(tx, "whole")).unwrap();
    assert_eq!(notes(&path), ["whole"]);
}

#[test]
fn a_panicking_job_does_not_stop_the_writer() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    let crashed = writer.write(|tx| -> Result<(), StoreError> {
        note(tx, "half")?;
        panic!("on purpose")
    });
    assert!(crashed.unwrap_err().to_string().contains("crashed"));
    writer.write(|tx| note(tx, "whole")).unwrap();
    assert_eq!(notes(&path), ["whole"]);
}

#[test]
fn a_store_without_current_tables_is_refused() {
    let changes = [
        ("DROP TABLE hitl_events", "hitl_events"),
        (
            "ALTER TABLE genes DROP COLUMN live_truth_score",
            "genes.live_truth_score",
        ),
        ("DROP TRIGGER trg_tagidx_genes_upd", "trg_tagidx_genes_upd"),
    ];
    for (change, missing) in changes {
        let dir = TempDir::new("writer");
        let path = dir.copy_fixture("store");
        Connection::open(&path)
            .unwrap()
            .execute_batch(change)
            .unwrap();
        let before = sha256(&std::fs::read(&path).unwrap());
        let refused = Writer::open(&path, &config(), NOW)
            .err()
            .unwrap()
            .to_string();
        assert!(refused.contains(missing), "{refused}");
        assert!(refused.contains("once with version 0.15.0"), "{refused}");
        assert_eq!(before, sha256(&std::fs::read(&path).unwrap()), "{change}");
        // Reading it is still fine.
        let clock = Arc::new(FixedClock(NOW));
        Engine::open(&path, config(), Access::ReadOnly, clock, &|_| None).unwrap();
    }
}

#[test]
fn a_missing_store_is_created_unless_it_is_only_read() {
    let dir = TempDir::new("writer");
    let path = dir.path("folder/none.db");
    let open = |access| {
        let clock = Arc::new(FixedClock(NOW));
        Engine::open(&path, config(), access, clock, &|_| None).map(drop)
    };
    assert!(open(Access::ReadOnly).is_err());
    assert!(!path.exists());
    open(Access::ReadWrite).unwrap();
    open(Access::ReadOnly).unwrap();
}

#[test]
fn read_only_leaves_the_file_unchanged() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let before = sha256(&std::fs::read(&path).unwrap());
    let clock = Arc::new(FixedClock(NOW));
    let engine = Engine::open(&path, config(), Access::ReadOnly, clock, &|_| None).unwrap();
    let request = serde_json::json!({"query": "cache eviction"});
    let answer = engine.context(request.as_object().unwrap(), false).unwrap();
    assert_eq!(answer.status, 200);
    drop(engine);
    assert_eq!(before, sha256(&std::fs::read(&path).unwrap()));
    assert!(!dir.path("store.db-wal").exists());
}

#[test]
fn close_finishes_queued_jobs() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    let (started, wait) = mpsc::channel();
    writer.submit(move |tx| {
        started.send(()).unwrap();
        std::thread::sleep(Duration::from_millis(200));
        note(tx, "slow")?;
        Ok(())
    });
    for n in 0..5 {
        writer.submit(move |tx| note(tx, &n.to_string()).map(drop));
    }
    wait.recv().unwrap();
    writer.close();
    assert_eq!(notes(&path), ["slow", "0", "1", "2", "3", "4"]);
    // Everything is in the store itself, nothing beside it.
    let log = std::fs::metadata(dir.path("store.db-wal")).map_or(0, |m| m.len());
    assert_eq!(log, 0);
}

/// `sqlite3` in Python does not enforce them, and replacing a document would
/// otherwise delete who owns it.
#[test]
fn foreign_keys_are_not_enforced() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    let done = writer.write(|tx| {
        tx.execute(
            "INSERT INTO gene_attribution (gene_id, party_id, authored_at) VALUES ('g', 'p', 1.0)",
            [],
        )?;
        Ok(())
    });
    done.unwrap();
}

#[test]
fn a_store_locked_by_another_program_is_an_error_after_the_wait() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let mut config = config();
    config.sqlite_memory.writer_wait = Duration::from_millis(150);
    let writer = Writer::open(&path, &config, NOW).unwrap();
    let other = Connection::open(&path).unwrap();
    other.execute_batch("BEGIN IMMEDIATE").unwrap();
    let started = Instant::now();
    let failed = writer.write(|tx| note(tx, "late")).unwrap_err().to_string();
    assert!(failed.contains("locked"), "{failed}");
    assert!(started.elapsed() >= Duration::from_millis(140));
    other.execute_batch("ROLLBACK").unwrap();
    writer.write(|tx| note(tx, "next")).unwrap();
    assert_eq!(notes(&path), ["next"]);
}

#[test]
fn a_checkpoint_empties_the_log() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    writer.write(|tx| note(tx, "x")).unwrap();
    let log = dir.path("store.db-wal");
    assert!(std::fs::metadata(&log).unwrap().len() > 0);
    writer.checkpoint(Checkpoint::Passive).unwrap();
    writer.checkpoint(Checkpoint::Truncate).unwrap();
    assert_eq!(std::fs::metadata(&log).unwrap().len(), 0);
}

#[test]
fn a_routine_checkpoint_leaves_a_short_log_alone() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    writer.write(|tx| note(tx, "x")).unwrap();
    let log = dir.path("store.db-wal");
    let before = std::fs::metadata(&log).unwrap().len();
    writer.checkpoint(Checkpoint::Routine).unwrap();
    assert_eq!(std::fs::metadata(&log).unwrap().len(), before);
}

/// Under steady questions there is never a moment without a reader, and SQLite
/// starts the log over only in such a moment unless it is made to wait.
#[test]
fn a_routine_checkpoint_empties_a_long_log_between_overlapping_readers() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    // With something in the log, a reader that stays keeps SQLite from starting
    // it over while it grows.
    writer.write(|tx| note(tx, "first")).unwrap();
    let (grown, long) = mpsc::channel::<()>();
    let (stop, stopped) = mpsc::channel::<()>();
    let (started, reading) = mpsc::channel();
    let readers = {
        let path = path.clone();
        std::thread::spawn(move || {
            let read = |conn: &Connection| {
                let sql = "BEGIN; SELECT COUNT(*) FROM health_log;";
                conn.execute_batch(sql).unwrap();
            };
            let pair = [(); 2].map(|()| Connection::open(&path).unwrap());
            read(&pair[0]);
            started.send(()).unwrap();
            long.recv().unwrap();
            for turn in 0..3_000 {
                let (old, new) = (&pair[turn % 2], &pair[(turn + 1) % 2]);
                read(new);
                old.execute_batch("COMMIT").unwrap();
                match stopped.recv_timeout(Duration::from_millis(20)) {
                    Err(mpsc::RecvTimeoutError::Timeout) => {}
                    _ => break,
                }
            }
        })
    };
    reading.recv().unwrap();
    let text = "x".repeat(1 << 20);
    for _ in 0..70 {
        let text = text.clone();
        writer.write(move |tx| note(tx, &text)).unwrap();
    }
    let log = dir.path("store.db-wal");
    assert!(std::fs::metadata(&log).unwrap().len() > 70 << 20);
    grown.send(()).unwrap();
    writer.checkpoint(Checkpoint::Routine).unwrap();
    let left = std::fs::metadata(&log).unwrap().len();
    stop.send(()).unwrap();
    readers.join().unwrap();
    assert_eq!(left, 0);
}

/// A reader that stays is waited for only briefly: questions that learn wait
/// for this thread.
#[test]
fn a_routine_checkpoint_gives_up_on_a_reader_that_stays() {
    let dir = TempDir::new("writer");
    let path = dir.copy_fixture("store");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    writer.write(|tx| note(tx, "first")).unwrap();
    let reader = Connection::open(&path).unwrap();
    let sql = "BEGIN; SELECT COUNT(*) FROM health_log;";
    reader.execute_batch(sql).unwrap();
    let text = "x".repeat(70 << 20);
    writer.write(move |tx| note(tx, &text)).unwrap();
    let started = Instant::now();
    writer.checkpoint(Checkpoint::Routine).unwrap();
    assert!(started.elapsed() < Duration::from_secs(8));
    writer.write(|tx| note(tx, "next")).unwrap();
    reader.execute_batch("COMMIT").unwrap();
    assert_eq!(notes(&path).last().unwrap(), "next");
}
