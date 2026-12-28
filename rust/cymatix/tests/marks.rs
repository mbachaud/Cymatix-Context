//! `cymatix marks`: the command for `/admin/know/marks`.

mod place;

use cymatix_core::kernels::bm25;
use place::{text, Place};
use serde_json::{json, Value};

const TOKEN: &str = "hush-hush";
const QUESTION: &str = "How long does the retention period for lifecycle logs last?";

#[test]
fn a_question_is_drawn_marked_and_taken_back() {
    let place = Place::new(&format!("[server]\nadmin_token = \"{TOKEN}\"\n"));
    let db = rusqlite::Connection::open(&place.store).unwrap();
    db.execute("DELETE FROM health_log", []).unwrap();
    let sql = "INSERT INTO health_log (timestamp, query, status) VALUES (0, ?, 'aligned')";
    db.execute(sql, [QUESTION]).unwrap();
    drop(db);
    let store = place.store.to_str().unwrap();
    let to = format!("{store}.tantivy");
    bm25::build_from_sqlite(store, &to, 1, 64, bm25::SchemaVersion::V2).unwrap();
    let server = place.serve(&[]);
    let marks = |args: &[&str]| -> String {
        place.works(&[&["marks"], args, &["--url", &server.url]].concat())
    };
    let status = || -> Value { serde_json::from_str(&marks(&["status", "--json"])).unwrap() };

    let shown = marks(&["draw"]);
    assert!(shown.contains(QUESTION), "{shown}");
    let drawn: Value = serde_json::from_str(&marks(&["draw", "--json"])).unwrap();
    let question = &drawn["questions"][0];
    let id = question["id"].to_string();
    let document = question["documents"][0]["gene_id"].as_str().unwrap();
    assert!(shown.contains(document), "{shown}");

    let said = marks(&["right", &id, document]);
    assert!(said.contains("1 of 30"), "{said}");
    assert_eq!(status()["open"], 0);
    marks(&["undo", &id]);
    assert_eq!(status()["open"], 1);
    marks(&["wrong", &id]);
    marks(&["unsure", &id]);
    assert_eq!(status()["open"], 0);
    assert!(marks(&["draw"]).contains("no more questions"));

    let done = place.run(&["marks", "check", "--url", &server.url]);
    assert!(!done.status.success());
    assert!(text(&done.stderr).contains("has not calibrated itself"));

    let url = server.url.clone();
    let done = place.run(&["marks", "wrong", "77", "--url", &url]);
    assert!(!done.status.success());
    assert!(text(&done.stderr).contains("no question 77"));
    server.stop(TOKEN);
    let done = place.run(&["marks", "status", "--json", "--url", &url]);
    assert!(!done.status.success());
    let said: Value = serde_json::from_str(&text(&done.stdout)).unwrap();
    assert_eq!(said["ok"], json!(false));
}
