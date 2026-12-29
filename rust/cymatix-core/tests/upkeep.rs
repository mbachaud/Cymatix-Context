//! Noticing that source files have changed.

mod common;

use std::sync::Arc;
use std::time::{Duration, UNIX_EPOCH};

use cymatix_core::clock::FixedClock;
use cymatix_core::engine::{Access, Engine, NotIngested};
use rusqlite::Connection;

use common::{config, TempDir, NOW};

#[test]
fn a_document_whose_file_changed_is_outdated_and_stays() {
    let dir = TempDir::new("upkeep");
    let path = dir.copy_fixture("store");
    let file = |name: &str, at: f64| {
        let path = dir.path(name);
        let file = std::fs::File::create(&path).unwrap();
        let at = UNIX_EPOCH + Duration::from_secs_f64(at);
        file.set_modified(at).unwrap();
        path.to_str().unwrap().to_string()
    };
    let sources = [
        file("old.md", NOW - 1e9),
        file("new.md", NOW + 5.0),
        dir.path("gone.md").to_str().unwrap().to_string(),
        r"\\nobody.invalid\share\new.md".to_string(),
        file("hidden.md", NOW + 5.0),
    ];
    let db = Connection::open(&path).unwrap();
    for (n, source) in sources.iter().enumerate() {
        let sql = "UPDATE genes SET source_id = ?, chromatin = 0, epigenetics = \
                   json_set(epigenetics, '$.decay_score', 0.9, '$.last_accessed', ?) \
                   WHERE rowid = (SELECT rowid FROM genes WHERE json_valid(epigenetics) \
                                  ORDER BY rowid LIMIT 1 OFFSET ?)";
        assert_eq!(db.execute(sql, (source, NOW, n)).unwrap(), 1);
    }
    let hide = "UPDATE genes SET chromatin = 2 WHERE source_id = ?";
    db.execute(hide, [&sources[4]]).unwrap();
    let clock = Arc::new(FixedClock(NOW));
    let engine = Engine::open(&path, config(), Access::ReadWrite, clock, &|_| None).unwrap();
    assert_eq!(engine.mark_changed_sources().unwrap(), 1);
    let states = sources.map(|source| {
        let sql = "SELECT chromatin, json_extract(epigenetics, '$.decay_score') FROM genes \
                   WHERE source_id = ?";
        let state = |row: &rusqlite::Row<'_>| Ok((row.get(0)?, row.get(1)?));
        db.query_row(sql, [source], state).unwrap()
    });
    assert_eq!(states, [(0, 0.9), (1, 0.5), (0, 0.9), (0, 0.9), (2, 0.9)]);
}

/// The server may have gone on with another store since it looked.
#[test]
fn a_frozen_engine_takes_no_ingest() {
    let dir = TempDir::new("frozen-ingest");
    let path = dir.copy_fixture("store");
    let clock = Arc::new(FixedClock(NOW));
    let engine = Engine::open(&path, config(), Access::Frozen, clock, &|_| None).unwrap();
    let before = engine.corpus_size().unwrap();
    let fields = serde_json::json!({"content": "A note about nothing else in this store."});
    let done = engine.ingest(fields.as_object().unwrap());
    assert!(matches!(done, Err(NotIngested::Frozen)));
    assert_eq!(engine.corpus_size().unwrap(), before);
}
