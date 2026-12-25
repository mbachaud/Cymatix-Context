//! Noticing that source files have changed.

mod common;

use std::sync::Arc;
use std::time::{Duration, UNIX_EPOCH};

use cymatix_core::clock::FixedClock;
use cymatix_core::engine::{Access, Engine};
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
    ];
    let db = Connection::open(&path).unwrap();
    for (n, source) in sources.iter().enumerate() {
        let sql = "UPDATE genes SET source_id = ?, chromatin = 0, epigenetics = \
                   json_set(epigenetics, '$.decay_score', 0.9, '$.last_accessed', ?) \
                   WHERE rowid = (SELECT rowid FROM genes WHERE json_valid(epigenetics) \
                                  ORDER BY rowid LIMIT 1 OFFSET ?)";
        assert_eq!(db.execute(sql, (source, NOW, n)).unwrap(), 1);
    }
    let clock = Arc::new(FixedClock(NOW));
    let engine = Engine::open(&path, config(), Access::ReadWrite, clock, &|_| None).unwrap();
    assert_eq!(engine.mark_changed_sources().unwrap(), 1);
    let states = sources.map(|source| {
        let sql = "SELECT chromatin, json_extract(epigenetics, '$.decay_score') FROM genes \
                   WHERE source_id = ?";
        let state = |row: &rusqlite::Row<'_>| Ok((row.get(0)?, row.get(1)?));
        db.query_row(sql, [source], state).unwrap()
    });
    assert_eq!(states, [(0, 0.9), (1, 0.5), (0, 0.9), (0, 0.9)]);
}
