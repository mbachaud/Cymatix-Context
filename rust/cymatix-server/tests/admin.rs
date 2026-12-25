//! Looking after the store. The rows compaction and the search for facts leave
//! are compared with Python's by `scripts/parity/write_check.py`.

mod common;

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

use rusqlite::Connection;
use serde_json::{json, Value};

use common::{open_as, parity, running, scratch, start, start_with, Running, ENV};

fn post(server: &Running, path: &str, body: &Value) -> (u16, Value) {
    let reply = server.post(path, body.to_string().as_bytes());
    (reply.status, reply.json())
}

fn count(store: &Path, sql: &str) -> i64 {
    let db = Connection::open(store).unwrap();
    db.query_row(sql, [], |row| row.get(0)).unwrap()
}

/// Another store in the server's folder, with fewer documents.
fn other_store(server: &Running, name: &str) -> PathBuf {
    let path = server.dir.join(name);
    std::fs::copy(parity("store-parties.db"), &path).unwrap();
    path
}

const ALL: &str = "SELECT COUNT(*) FROM genes";

#[test]
fn vacuum_shrinks_the_file_and_keeps_every_row() {
    let server = start();
    // Rows are found by their number in the text index.
    let rows = "SELECT group_concat(rowid || gene_id) FROM genes WHERE gene_id < '8'";
    let contents = || -> String {
        let db = Connection::open(&server.store).unwrap();
        db.query_row(rows, [], |row| row.get(0)).unwrap()
    };
    let db = Connection::open(&server.store).unwrap();
    db.execute_batch(
        "CREATE TABLE ballast (x); INSERT INTO ballast VALUES (zeroblob(4000000)); DROP TABLE ballast;",
    )
    .unwrap();
    db.query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |_| Ok(()))
        .unwrap();
    drop(db);
    let before = contents();
    let (status, done) = post(&server, "/admin/vacuum", &json!({}));
    assert_eq!((status, &done["ok"]), (200, &json!(true)), "{done}");
    let bytes = |name: &str| done[name].as_i64().unwrap();
    assert!(bytes("reclaimed_bytes") > 3_000_000, "{done}");
    assert_eq!(
        bytes("before_bytes") - bytes("after_bytes"),
        bytes("reclaimed_bytes")
    );
    assert!(done["reclaimed_pct"].as_f64().unwrap() > 10.0);
    assert_eq!(contents(), before);
    let db = Connection::open(&server.store).unwrap();
    db.execute(
        "INSERT INTO genes_fts(genes_fts, rank) VALUES ('integrity-check', 1)",
        [],
    )
    .unwrap();
}

#[test]
fn compact_dry_run_changes_nothing() {
    let server = start();
    let cold = "SELECT COUNT(*) FROM genes WHERE compression_tier = 2";
    let db = Connection::open(&server.store).unwrap();
    let sql = "UPDATE genes SET source_id = '/x/node_modules/a.js', compression_tier = 0 \
               WHERE rowid IN (SELECT rowid FROM genes LIMIT 3)";
    db.execute(sql, []).unwrap();
    drop(db);
    let before = count(&server.store, cold);
    let (_, dry) = post(&server, "/admin/compact?dry_run=true", &json!({}));
    assert_eq!(count(&server.store, cold), before);
    let (_, done) = post(&server, "/admin/compact", &json!({}));
    assert_eq!(dry, done);
    assert_eq!(done["by_reason"]["deny_list"], 3);
    assert_eq!(count(&server.store, cold), before + 3);
}

#[test]
fn swap_respects_the_allowed_folders() {
    let allowed = scratch();
    let inside = allowed.join("inside.db");
    std::fs::copy(parity("store-parties.db"), &inside).unwrap();
    let roots = json!([allowed.to_str().unwrap()]);
    let server = start_with(&format!("swap_db_roots = {roots}"), &ENV);
    let outside = other_store(&server, "outside.db");
    let missing = server.dir.join("missing.db");
    let climbing = allowed
        .join("..")
        .join(server.dir.file_name().unwrap())
        .join("outside.db");
    // The same answer whether the file exists or not.
    let elsewhere = PathBuf::from(r"\\nobody.invalid\share\outside.db");
    for path in [&outside, &missing, &climbing, &elsewhere] {
        let path = path.to_str().unwrap();
        let (status, reply) = post(&server, "/admin/swap-db", &json!({ "path": path }));
        let text = format!("path outside [server] swap_db_roots: {path}");
        assert_eq!((status, reply), (403, json!({ "error": text })));
    }
    let (status, reply) = post(&server, "/admin/swap-db", &json!({"path": inside.to_str()}));
    assert_eq!((status, &reply["swapped"]), (200, &json!(true)), "{reply}");
    drop(server);
    std::fs::remove_dir_all(allowed).unwrap();
}

#[test]
fn questions_during_a_swap_are_answered_from_one_store_or_the_other() {
    let server = start();
    let other = other_store(&server, "other.db");
    let sizes = [count(&server.store, ALL), count(&other, ALL)];
    assert_ne!(sizes[0], sizes[1]);
    let is_done = AtomicBool::new(false);
    std::thread::scope(|scope| {
        let asking: Vec<_> = (0..4)
            .map(|n| {
                let (server, is_done) = (&server, &is_done);
                scope.spawn(move || {
                    let mut asked = 0;
                    while !is_done.load(Ordering::Acquire) {
                        let body = json!({"query": format!("cache eviction policy {n}")});
                        let (status, reply) = post(server, "/context", &body);
                        assert_eq!(status, 200, "{reply}");
                        let size = server.get("/health", "").json()["genes"].as_i64().unwrap();
                        assert!(sizes.contains(&size), "{size}");
                        asked += 1;
                    }
                    asked
                })
            })
            .collect();
        for (to, size) in [(&other, sizes[1]), (&server.store, sizes[0])].repeat(4) {
            let (status, reply) = post(&server, "/admin/swap-db", &json!({"path": to.to_str()}));
            assert_eq!(status, 200, "{reply}");
            assert_eq!(reply["genes"], size);
            assert_eq!(reply["new_path"], json!(to.to_str()));
        }
        is_done.store(true, Ordering::Release);
        for asked in asking {
            assert!(asked.join().unwrap() > 0);
        }
    });
    // Nothing keeps the store it left open, which Windows would show here.
    std::fs::remove_file(&other).unwrap();
}

#[test]
fn a_failed_swap_keeps_the_old_store() {
    let server = start();
    let broken = server.dir.join("broken.db");
    std::fs::write(&broken, "these are just some notes, and no database at all").unwrap();
    let songs = server.dir.join("songs.db");
    Connection::open(&songs)
        .unwrap()
        .execute_batch("CREATE TABLE songs (title)")
        .unwrap();
    for path in [&broken, &songs] {
        let (status, reply) = post(&server, "/admin/swap-db", &json!({"path": path.to_str()}));
        assert_eq!(status, 500);
        let error = reply["error"].as_str().unwrap();
        assert!(error.starts_with("swap failed: "), "{error}");
    }
    let genes = server.get("/health", "").json()["genes"].as_i64().unwrap();
    assert_eq!(genes, count(&server.store, ALL));
    let (status, _) = post(&server, "/ingest", &json!({"content": "still at work"}));
    assert_eq!(status, 200);
}

/// What a question, an ingest and upkeep must not change in a frozen store.
fn knowledge(store: &Path) -> Vec<i64> {
    [
        "SELECT COUNT(*) FROM genes",
        "SELECT COUNT(*) FROM health_log",
        "SELECT COUNT(*) FROM harmonic_links",
        "SELECT SUM(chromatin + compression_tier) FROM genes",
        "SELECT SUM(json_extract(epigenetics, '$.access_count')) FROM genes WHERE json_valid(epigenetics)",
        "SELECT COUNT(*) FROM genes WHERE key_values IS NULL",
    ]
    .map(|sql| count(store, sql))
    .to_vec()
}

fn cannot_be_changed(server: &Running, store: &Path) {
    let before = knowledge(store);
    let log = "SELECT COUNT(*) FROM session_delivery_log";
    let delivered = count(store, log);
    let (status, _) = post(server, "/ingest", &json!({"content": "a note"}));
    assert_eq!(status, 409);
    let query = json!({"query": "cache eviction policy", "session_id": "frozen"});
    assert_eq!(post(server, "/context", &query).0, 200);
    assert!(
        count(store, log) > delivered,
        "what was sent is written down"
    );
    let source = "SELECT source_id FROM genes WHERE source_id != '' AND chromatin < 2 LIMIT 1";
    let db = Connection::open(store).unwrap();
    let source: String = db.query_row(source, [], |row| row.get(0)).unwrap();
    let (_, hidden) = post(
        server,
        "/admin/genes/tombstone",
        &json!({ "source_id": source }),
    );
    assert_eq!(hidden["tombstoned"], 0);
    assert_eq!(post(server, "/admin/compact", &json!({})).0, 200);
    assert_eq!(post(server, "/admin/kv-backfill", &json!({})).0, 403);
    assert_eq!(knowledge(store), before);
}

#[test]
fn a_frozen_store_stays_read_only() {
    let dir = scratch();
    std::fs::write(
        dir.join("store.db.cymatix.json"),
        r#"{"v": 1, "frozen": true, "sync": {"enabled": true, "roots": ["."]}}"#,
    )
    .unwrap();
    let server = running(open_as(false, &dir, "127.0.0.1", "", &ENV).unwrap(), dir);
    cannot_be_changed(&server, &server.store);
    assert_eq!(
        server.get("/sync/status", "").json(),
        json!({"enabled": false})
    );

    // A frozen store is frozen whatever the one who swaps to it asks for.
    let server = start();
    let other = other_store(&server, "other.db");
    let settings = server.dir.join("other.db.cymatix.json");
    std::fs::write(settings, r#"{"frozen": true}"#).unwrap();
    let body = json!({"path": other.to_str(), "read_only": false});
    assert_eq!(post(&server, "/admin/swap-db", &body).0, 200);
    cannot_be_changed(&server, &other);
}

#[test]
fn a_store_swapped_in_to_be_read_is_not_changed() {
    let server = start();
    let other = other_store(&server, "other.db");
    let body = json!({"path": other.to_str(), "read_only": true});
    let (status, reply) = post(&server, "/admin/swap-db", &body);
    assert_eq!((status, &reply["read_only"]), (200, &json!(true)));
    cannot_be_changed(&server, &other);
}

#[test]
fn a_server_started_to_only_read_writes_nothing_after_a_swap_either() {
    let server = common::start_read_only();
    let other = other_store(&server, "other.db");
    let before = std::fs::read(&other).unwrap();
    let (status, _) = post(&server, "/admin/swap-db", &json!({"path": other.to_str()}));
    assert_eq!(status, 200);
    let query = json!({"query": "cache eviction policy", "session_id": "s"});
    assert_eq!(post(&server, "/context", &query).0, 200);
    assert_eq!(post(&server, "/admin/vacuum", &json!({})).0, 403);
    drop(server.get("/health", ""));
    assert_eq!(std::fs::read(&other).unwrap(), before);
}

#[test]
fn a_stores_own_settings_go_before_the_general_ones() {
    let dir = scratch();
    let settings = json!({"sync": {
        "enabled": true, "roots": [dir.join("notes").to_str(), "  ", 5], "interval_s": 1,
        "include": ["MD", ".md", " txt ", "."], "max_file_bytes": 1
    }});
    std::fs::write(dir.join("store.db.cymatix.json"), settings.to_string()).unwrap();
    let server = running(open_as(false, &dir, "127.0.0.1", "", &ENV).unwrap(), dir);
    let status = server.get("/sync/status", "").json();
    assert_eq!(status["enabled"], true);
    assert_eq!(status["interval_s"], 5.0);
    assert_eq!(status["roots"].as_array().unwrap().len(), 1);
    let shown = server.get("/admin/config-dump", "").json()["config"]["sync"].clone();
    assert_eq!(shown["include"], json!([".md", ".txt"]));
    assert_eq!(shown["max_file_bytes"], 1024);
}

#[test]
fn the_token_guards_all_of_it() {
    let server = start_with("admin_token = 'hush'", &ENV);
    for path in [
        "/admin/refresh",
        "/admin/vacuum",
        "/admin/compact",
        "/admin/checkpoint",
        "/admin/kv-backfill",
        "/admin/swap-db",
        "/admin/genes/tombstone",
        "/sync/rescan",
    ] {
        assert_eq!(post(&server, path, &json!({"path": "x"})).0, 401, "{path}");
    }
}
