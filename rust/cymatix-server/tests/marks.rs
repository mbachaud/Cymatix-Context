//! `/admin/know/marks`: drawing questions and marking the answers to them.

mod common;

use std::path::Path;

use common::{open_as, running, scratch, start, start_read_only, start_with, Running, ENV};
use cymatix_core::kernels::bm25;
use rusqlite::Connection;
use serde_json::{json, Value};

const PATH: &str = "/admin/know/marks";
const ASKED: [&str; 3] = [
    "How long does the retention period for lifecycle logs last?",
    "cache eviction policy",
    "sqlite index query",
];

fn post(server: &Running, body: &Value) -> (u16, Value) {
    let reply = server.post(PATH, body.to_string().as_bytes());
    (reply.status, reply.json())
}

fn status(server: &Running) -> Value {
    server.get(PATH, "").json()
}

/// Marks need the full-text index, which the fixture does not have.
fn index(store: &Path) {
    let store = store.to_str().unwrap();
    let to = format!("{store}.tantivy");
    bm25::build_from_sqlite(store, &to, 1, 64, bm25::SchemaVersion::V2).unwrap();
}

/// So that the log has nothing but these questions.
fn ask_questions(server: &Running) {
    let db = Connection::open(&server.store).unwrap();
    db.execute("DELETE FROM health_log", []).unwrap();
    drop(db);
    for query in ASKED {
        let body = json!({"query": query}).to_string();
        assert_eq!(server.post("/context", body.as_bytes()).status, 200);
    }
    // They are written after the answer.
    for _ in 0..200 {
        let db = Connection::open(&server.store).unwrap();
        let sql = "SELECT COUNT(*) FROM health_log";
        let logged: usize = db.query_row(sql, [], |row| row.get(0)).unwrap();
        if logged >= ASKED.len() {
            return;
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    panic!("the questions were not logged");
}

#[test]
fn questions_are_drawn_from_the_log_and_marked() {
    let server = start();
    ask_questions(&server);
    let (code, refused) = post(&server, &json!({"draw": 2}));
    assert_eq!(code, 400);
    assert!(refused["error"]
        .as_str()
        .unwrap()
        .contains("full-text index"));
    index(&server.store);
    let (code, drawn) = post(&server, &json!({"draw": 2, "of": "all"}));
    assert_eq!(code, 200, "{drawn}");
    assert_eq!(drawn["check"]["needed"], 30);
    let questions = drawn["questions"].as_array().unwrap();
    assert_eq!(questions.len(), 2);
    let first = &questions[0];
    assert!(ASKED.contains(&first["question"].as_str().unwrap()));
    let document = &first["documents"][0];
    assert!(document["preview"]
        .as_str()
        .is_some_and(|text| !text.is_empty()));

    let right = json!({"id": first["id"], "verdict": "right", "gene_ids": [document["gene_id"]]});
    let (code, marked) = post(&server, &right);
    assert_eq!((code, &marked["open"]), (200, &json!(1)), "{marked}");
    let wrong = json!({"id": questions[1]["id"], "verdict": "wrong"});
    assert_eq!(post(&server, &wrong).0, 200);
    let now = status(&server);
    assert_eq!((&now["drawn"], &now["open"]), (&json!(2), &json!(0)));
    assert_eq!(
        (&now["needed"], &now["required"]),
        (&json!(30), &json!(false))
    );

    // The third is all that is left, and then nothing.
    let (_, last) = post(&server, &json!({"draw": 10}));
    assert_eq!(last["questions"].as_array().unwrap().len(), 1);
    let unsure = json!({"id": last["questions"][0]["id"], "verdict": "unsure"});
    assert_eq!(post(&server, &unsure).0, 200);
    let (code, none) = post(&server, &json!({"draw": 10}));
    assert_eq!((code, &none["questions"]), (200, &json!([])));
}

#[test]
fn what_makes_no_sense_is_refused() {
    let server = start();
    for body in [
        json!({}),
        json!({"draw": 0}),
        json!({"draw": 11}),
        json!({"draw": "two"}),
        json!({"draw": 2, "verdict": "wrong"}),
        json!({"draw": 2, "of": "some"}),
        // It has not calibrated itself, so it calls nothing known.
        json!({"draw": 2, "of": "known"}),
        json!({"id": 1, "verdict": "wrong"}),
        json!({"question": "never asked", "verdict": "wrong"}),
    ] {
        let (code, answer) = post(&server, &body);
        assert_eq!(code, 400, "{body}: {answer}");
        assert!(answer["error"].is_string());
    }
}

#[test]
fn marks_need_the_admin_token() {
    let server = start_with("admin_token = 'hush'", &ENV);
    assert_eq!(server.get(PATH, "").status, 401);
    assert_eq!(post(&server, &json!({"draw": 1})).0, 401);
    let bearer = "Authorization: Bearer hush\r\n";
    assert_eq!(server.get(PATH, bearer).status, 200);
}

#[test]
fn a_store_that_is_only_read_takes_no_marks() {
    let dir = scratch();
    let settings = dir.join("store.db.cymatix.json");
    std::fs::write(settings, r#"{"v": 1, "frozen": true}"#).unwrap();
    let frozen = running(open_as(false, &dir, "127.0.0.1", "", &ENV).unwrap(), dir);
    for server in [frozen, start_read_only()] {
        assert_eq!(post(&server, &json!({"draw": 1})).0, 403);
        let mark = json!({"question": ASKED[0], "verdict": "wrong"});
        assert_eq!(post(&server, &mark).0, 403);
        assert_eq!(status(&server)["drawn"], 0);
    }
}

#[test]
fn a_page_from_elsewhere_marks_nothing() {
    let server = start();
    let headers = "Origin: https://evil.example\r\nContent-Type: text/plain\r\n";
    let reply = server.send(&format!("POST {PATH}"), headers, br#"{"draw": 1}"#);
    assert_eq!(reply.status, 403);
}
