//! `POST /ingest`. The rows it leaves are compared with Python's by
//! `scripts/parity/write_check.py`.

mod common;

use std::time::{Duration, Instant};

use serde_json::{json, Value};

use common::{start, start_with, Running, ENV};

fn ingest(server: &Running, body: &Value) -> (u16, Value) {
    let reply = server.post("/ingest", body.to_string().as_bytes());
    (reply.status, reply.json())
}

fn finds(server: &Running, query: &str, party: &str) -> String {
    let body = json!({"query": query, "party_id": party, "ignore_delivered": true});
    server
        .post("/context/packet", body.to_string().as_bytes())
        .body
}

#[test]
fn refused_requests_say_why() {
    let server = start();
    for (body, want) in [
        ("{bad", "Request body must be valid JSON"),
        ("", "Request body must be valid JSON"),
        ("[1]", "Request body must be a JSON object"),
        ("{}", "No content provided"),
        (r#"{"content": " \n"}"#, "No content provided"),
        (r#"{"content": 5}"#, "content must be a string"),
        (r#"{"content": null}"#, "content must be a string"),
        (r#"{"content": "a\u0000b"}"#, "content contains NULL bytes"),
        (
            r#"{"content": "a", "participant_id": "nobody"}"#,
            "The caller's identity does not lead to a party",
        ),
    ] {
        let reply = server.post("/ingest", body.as_bytes());
        assert_eq!(reply.status, 400, "{body}");
        let error = reply.json()["error"].as_str().unwrap().to_string();
        assert!(error.starts_with(want), "{body}: {error}");
    }
    for metadata in [
        json!([1]),
        json!("x"),
        json!({"path": 5}),
        json!({"domains": 5}),
    ] {
        let (status, reply) = ingest(&server, &json!({"content": "a", "metadata": metadata}));
        assert_eq!(status, 422, "{metadata}");
        assert!(reply["error"]
            .as_str()
            .unwrap()
            .starts_with("Ingest failed: "));
        assert_eq!(
            (&reply["count"], &reply["gene_ids"]),
            (&json!(0), &json!([]))
        );
    }
    assert_eq!(server.get("/ingest", "").status, 405);
}

#[test]
fn an_ingest_belongs_to_its_party() {
    let server = start();
    let text = "The zanzibar quokka ledger lists seventeen ferry crossings of the Quokka Line.";
    let query = "zanzibar quokka ferry crossings";
    let (status, ann) = ingest(&server, &json!({"content": text, "party_id": " Ann "}));
    assert_eq!(
        (status, &ann["count"], &ann["attributed"]),
        (200, &json!(1), &json!(1))
    );
    let id = ann["gene_ids"][0].as_str().unwrap();
    assert!(finds(&server, query, "ann").contains(id));
    assert!(!finds(&server, query, "bob").contains(id));

    // Nobody named, and not filled in: everybody finds it.
    let shared = json!({"content": format!("{text} Shared."), "local_federation": false});
    let (_, shared) = ingest(&server, &shared);
    assert_eq!(shared.get("attributed"), None);
    let id = shared["gene_ids"][0].as_str().unwrap();
    for party in ["ann", "bob"] {
        assert!(finds(&server, query, party).contains(id), "{party}");
    }
}

#[test]
fn the_token_guards_it() {
    let server = start_with("admin_token = 'hush'", &ENV);
    let body = br#"{"content": "a note"}"#;
    assert_eq!(server.post("/ingest", body).status, 401);
}

#[test]
fn questions_are_answered_while_a_long_text_is_tagged() {
    let server = start();
    let line = "Ada Lovelace moved the redis cache to sqlite at port = 6379 on Tuesday. ";
    let long = json!({"content": format!("{line}\n\n").repeat(40_000), "metadata": {"path": "/x/long.md"}});
    std::thread::scope(|scope| {
        let ingesting = scope.spawn(|| {
            let started = Instant::now();
            assert_eq!(ingest(&server, &long).0, 200);
            started.elapsed()
        });
        let mut slowest = Duration::ZERO;
        let mut asked = 0;
        while !ingesting.is_finished() {
            let started = Instant::now();
            let body = json!({"query": format!("cache eviction {asked}")}).to_string();
            assert_eq!(server.post("/context", body.as_bytes()).status, 200);
            slowest = slowest.max(started.elapsed());
            asked += 1;
        }
        let took = ingesting.join().unwrap();
        assert!(
            asked > 3 && slowest < took / 2,
            "{asked} asked, {slowest:?} of {took:?}"
        );
    });
}

#[test]
fn a_read_only_server_says_so() {
    let server = common::start_read_only();
    let (status, reply) = ingest(&server, &json!({"content": "a note"}));
    assert_eq!(status, 409);
    assert!(reply["error"].as_str().unwrap().contains("read-only"));
}
