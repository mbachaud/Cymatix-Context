//! Ingesting many texts at once, and building the indexes beside the store.

mod common;

use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;

use cymatix_core::build_sidecars::{build_sidecars, Refresher, Which};
use cymatix_core::bulk::{ingest_many, Many};
use cymatix_core::clock::FixedClock;
use cymatix_core::ingest::{Ingestor, Item};
use cymatix_core::sidecars;
use cymatix_core::store::{Store, StoreError};
use cymatix_core::upsert::GateRules;
use cymatix_core::writer::Writer;
use rusqlite::Connection;
use serde_json::json;

use common::{config, TempDir, NOW};

fn ingestor() -> Ingestor {
    let config = Arc::new(config());
    let rules = Arc::new(GateRules::new(&config).unwrap());
    Ingestor::new(config, rules, Arc::new(FixedClock(NOW)), &|_| None)
}

/// Texts that share entities, some of several blocks, some stored twice.
fn text(n: usize) -> String {
    let n = n % 70;
    let line = format!("Ada Lovelace and Grace Hopper moved redis cache {n} to port = {n}. ");
    line.repeat(if n.is_multiple_of(7) { 100 } else { 3 })
}

fn ingest(writer: &Writer, count: usize, how: Many) -> Vec<Result<Vec<String>, String>> {
    let ingestor = ingestor();
    let prepare = |n: usize| {
        assert!(n != 33, "a fault in the program");
        if n == 5 {
            return Err("cannot be read".to_string());
        }
        let metadata = json!({"path": format!("/notes/file{n}.md")});
        ingestor.prepare(&Item {
            text: &text(n),
            content_type: "text",
            metadata: metadata.as_object(),
        })
    };
    ingest_many(writer, &ingestor, 0..count, prepare, how).unwrap()
}

/// Every table, and the names of the indexes.
fn contents(path: &Path) -> Vec<String> {
    let db = Connection::open(path).unwrap();
    let names = |kind: &str| -> Vec<String> {
        let sql = "SELECT name FROM sqlite_master WHERE type = ? ORDER BY name";
        let mut find = db.prepare(sql).unwrap();
        let names = find.query_map([kind], |r| r.get(0)).unwrap();
        names.collect::<Result<_, _>>().unwrap()
    };
    let mut out = names("index");
    for table in names("table")
        .iter()
        .filter(|t| !t.starts_with("genes_fts"))
    {
        let mut find = db.prepare(&format!("SELECT * FROM {table}")).unwrap();
        let width = find.column_count();
        let rows = find.query_map([], |row| {
            let cells = (0..width).map(|at| row.get::<_, rusqlite::types::Value>(at));
            Ok(format!("{table} {:?}", cells.collect::<Vec<_>>()))
        });
        out.extend(rows.unwrap().map(Result::unwrap));
    }
    out
}

#[test]
fn the_store_is_the_same_with_any_number_of_workers() {
    let dir = TempDir::new("bulk");
    let mut first = None;
    for (workers, defer_indexes) in [(1, false), (8, false), (3, true)] {
        let path = dir.path(&format!("{workers}.db"));
        let writer = Writer::open(&path, &config(), NOW).unwrap();
        let how = Many {
            workers,
            defer_indexes,
        };
        let results = ingest(&writer, 90, how);
        // A second time, so that documents are replaced as well.
        assert_eq!(results, ingest(&writer, 90, how));
        writer.close();
        let failed: Vec<usize> = (0..90).filter(|n| results[*n].is_err()).collect();
        assert_eq!(failed, [5, 33]);
        assert_eq!(results[5], Err("cannot be read".into()));
        assert_eq!(results[7].as_ref().unwrap().len(), 2);

        let found = (results, contents(&path));
        assert!(found.1.len() > 500);
        let first = first.get_or_insert_with(|| found.clone());
        assert!(*first == found, "{workers} workers");
    }
}

fn index_count(path: &Path) -> i64 {
    let db = Connection::open(path).unwrap();
    let sql = "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index'";
    db.query_row(sql, [], |r| r.get(0)).unwrap()
}

#[test]
fn dropped_indexes_come_back_after_an_error_and_after_a_kill() {
    let dir = TempDir::new("bulk");
    let path = dir.path("store.db");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    let all = index_count(&path);
    let how = Many {
        workers: 2,
        defer_indexes: true,
    };
    // The caller's own iterator fails halfway.
    let least = AtomicUsize::new(usize::MAX);
    let crashed = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let ingestor = ingestor();
        let jobs = (0..20).inspect(|n| {
            least.fetch_min(index_count(&path) as usize, Ordering::Relaxed);
            assert!(*n < 15, "the walk through the folder fails");
        });
        let prepare = |n: usize| {
            ingestor.prepare(&Item {
                text: &text(n),
                content_type: "text",
                metadata: None,
            })
        };
        ingest_many(&writer, &ingestor, jobs, prepare, how)
    }));
    assert!(crashed.is_err());
    assert_eq!(least.into_inner() as i64, all - 7);
    assert_eq!(index_count(&path), all);
    writer.close();

    // What a kill leaves behind.
    let db = Connection::open(&path).unwrap();
    db.execute_batch("DROP INDEX idx_promoter_cover; DROP INDEX idx_filename_gene")
        .unwrap();
    drop(db);
    drop(Writer::open(&path, &config(), NOW).unwrap());
    assert_eq!(index_count(&path), all);
}

#[test]
fn a_reader_answers_during_a_big_ingest() {
    let dir = TempDir::new("bulk");
    let path = dir.path("store.db");
    let writer = Writer::open(&path, &config(), NOW).unwrap();
    let store = Store::open(&path, &config()).unwrap();
    let is_done = AtomicBool::new(false);
    let seen = std::thread::scope(|scope| {
        let reading = scope.spawn(|| {
            let mut seen = Vec::new();
            while !is_done.load(Ordering::Acquire) {
                seen.push(store.reader().unwrap().corpus_size().unwrap());
            }
            seen
        });
        let how = Many {
            workers: 4,
            defer_indexes: true,
        };
        ingest(&writer, 300, how);
        is_done.store(true, Ordering::Release);
        reading.join().unwrap()
    });
    let mut counts = seen.clone();
    counts.dedup();
    assert!(counts.len() > 5, "{counts:?}");
    assert!(seen.is_sorted());
}

#[test]
fn built_indexes_are_used_and_follow_changes() {
    let dir = TempDir::new("bulk");
    let path = dir.path("store.db");
    let config = config();
    let writer = Writer::open(&path, &config, NOW).unwrap();
    let how = Many {
        workers: 4,
        defer_indexes: false,
    };
    ingest(&writer, 30, how);
    let store = Store::open(&path, &config).unwrap();
    let used = || sidecars::status(&store.reader().unwrap(), &config).unwrap();
    assert_eq!(used(), (false, false));

    let old = dir.path("store.db.tantivy.tmp-1");
    std::fs::create_dir(&old).unwrap();
    let report = build_sidecars(&writer, &path, &config, Which::BOTH).to_json();
    assert_eq!(report["errors"], json!([]));
    assert_eq!(report["tagidx"]["gen"], 1);
    assert_eq!(report["tantivy"]["n_docs"], report["tagidx"]["n_docs"]);
    assert!(old.exists(), "it may belong to a build that still runs");
    std::fs::remove_dir(&old).unwrap();
    let is_used = |what: (bool, bool)| {
        (0..100).any(|_| {
            std::thread::sleep(std::time::Duration::from_millis(20));
            used() == what
        })
    };
    assert!(is_used((true, true)));

    // One more document: tags are read from the store again, and the text
    // index is followed by the log of changes.
    ingest(&writer, 1, how);
    let logged = |writer: &Writer| -> i64 {
        let sql = "SELECT COUNT(*) FROM sidecar_delta";
        let count = move |tx: &rusqlite::Transaction<'_>| -> Result<i64, StoreError> {
            Ok(tx.query_row(sql, [], |r| r.get(0))?)
        };
        writer.write(count).unwrap()
    };
    assert!(is_used((false, true)));
    assert!(logged(&writer) > 0);
    // Built again while questions have the old files open.
    let report = build_sidecars(&writer, &path, &config, Which::BOTH).to_json();
    assert_eq!(report["errors"], json!([]));
    assert_eq!(report["tantivy"]["gen"], 2);
    assert_eq!(logged(&writer), 0);
    assert!(is_used((true, true)));
    let left: Vec<_> = std::fs::read_dir(path.parent().unwrap())
        .unwrap()
        .map(|f| f.unwrap().file_name().into_string().unwrap())
        .filter(|name| name.contains(".tmp-") || name.contains(".tantivy.old-"))
        .collect();
    assert_eq!(left, [] as [String; 0]);
}

#[test]
fn indexes_are_built_again_after_a_quiet_time() {
    let dir = TempDir::new("bulk");
    let path = dir.path("store.db");
    let config = config();
    let writer = Writer::open(&path, &config, NOW).unwrap();
    let few = Many {
        workers: 1,
        defer_indexes: false,
    };
    ingest(&writer, 30, few);
    let mut refresher = Refresher::new(&config).unwrap();
    let quiet = config.ingestion.sidecar_refresh_quiet_s;
    // A store without indexes is left without.
    for now in [0.0, 1000.0, 2000.0] {
        let built = refresher.tick(&writer, &path, &config, now);
        assert!(built.is_none());
    }
    build_sidecars(&writer, &path, &config, Which::BOTH);
    assert!(refresher.tick(&writer, &path, &config, 3000.0).is_none());

    // One changed document: only the tags are due, once nothing has changed
    // for a while.
    let change = |n: i64| {
        let sql = "UPDATE genes SET content = content || 'x' WHERE rowid % 7 = ?";
        let tags = "UPDATE promoter_index SET tag_value = tag_value || 'x' WHERE rowid = 1";
        let change = move |tx: &rusqlite::Transaction<'_>| {
            tx.execute(sql, [n])?;
            Ok(tx.execute(tags, [])?)
        };
        writer.write(change).unwrap();
    };
    let only_tags = "UPDATE promoter_index SET tag_value = tag_value || 'x' WHERE rowid = 1";
    writer
        .write(move |tx| Ok(tx.execute(only_tags, [])?))
        .unwrap();
    let mut at = 4000.0;
    assert!(refresher.tick(&writer, &path, &config, at).is_none());
    at += quiet - 1.0;
    assert!(refresher.tick(&writer, &path, &config, at).is_none());
    at += 1.0;
    let built = refresher.tick(&writer, &path, &config, at).unwrap();
    assert!(built.tagidx.is_some() && built.tantivy.is_none());
    assert!(built.errors.is_empty());

    // Many changed documents that never pause: at last the text index is
    // built all the same, and the tags with it.
    at += 1000.0;
    let mut builds = Vec::new();
    for n in 0..25 {
        change(n % 7);
        at += quiet - 1.0;
        if let Some(built) = refresher.tick(&writer, &path, &config, at) {
            builds.push((n, built.tagidx.is_some(), built.tantivy.is_some()));
        }
    }
    assert_eq!(builds.len(), 1, "{builds:?}");
    assert!(
        builds[0].0 >= 20 && builds[0].1 && builds[0].2,
        "{builds:?}"
    );

    let mut off = config.clone();
    off.ingestion.sidecar_refresh_quiet_s = 0.0;
    assert!(Refresher::new(&off).is_none());
}
