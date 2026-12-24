//! Looking into the store, and the counts of tokens. That the answers are
//! Python's is checked by `scripts/parity/goldens.py check --rust`.

mod common;

use std::time::{Duration, Instant};

use cymatix_server::tokens::TokenCounter;
use rusqlite::Connection;
use serde_json::json;

use common::{scratch, start, Running};

const CHAIN: &str = "472932ada7bb6a90";

fn assert_answers_soon(server: &Running, path: &str) {
    let asked = Instant::now();
    assert_eq!(server.read(path).0, 200, "{path}");
    let took = asked.elapsed();
    assert!(took < Duration::from_secs(5), "{path} took {took:?}");
}

#[test]
fn health_answers_while_all_question_threads_are_busy() {
    let server = start();
    // Questions wait here for a turn to write what they leave behind.
    let store = Connection::open(&server.store).unwrap();
    store.execute_batch("BEGIN IMMEDIATE").unwrap();
    std::thread::scope(|scope| {
        let ask = |n: usize| server.tell("/context", json!({"query": format!("cache policy {n}")}));
        let questions: Vec<_> = (0..12).map(|n| scope.spawn(move || ask(n))).collect();
        std::thread::sleep(Duration::from_millis(1500));
        assert!(questions.iter().all(|q| !q.is_finished()));

        assert_answers_soon(&server, "/health");
        assert_answers_soon(&server, "/stats");
        assert_answers_soon(&server, "/metrics/tokens");

        store.execute_batch("ROLLBACK").unwrap();
        for question in questions {
            assert_eq!(question.join().unwrap().0, 200);
        }
    });
}

#[test]
fn a_number_that_makes_no_sense_is_refused() {
    let server = start();
    for path in [
        "/debug/resonance?query=cache&downsample=0",
        "/debug/resonance?query=cache&downsample=-3",
        "/debug/preview?query=cache&score_floor=nan",
    ] {
        assert_eq!(server.read(path).0, 400, "{path}");
    }
    for floor in [json!("inf"), json!("nan"), json!([1])] {
        let (status, _) = server.tell(
            "/fingerprint",
            json!({"query": "cache", "score_floor": floor}),
        );
        assert_eq!(status, 400, "{floor}");
    }
    let (status, body) = server.read("/debug/preview?query=cache&max_genes=-4");
    assert_eq!((status, &body["count"]), (200, &json!(0)));
}

#[test]
fn a_damaged_document_is_an_error_that_names_no_path() {
    let server = start();
    let store = Connection::open(&server.store).unwrap();
    let broken = "UPDATE genes SET codons = 'not a list' WHERE gene_id = ?";
    store.execute(broken, [CHAIN]).unwrap();
    let (status, body) = server.read(&format!("/genes/{CHAIN}"));
    assert_eq!(status, 500);
    assert_eq!(body, json!({"error": "Internal Server Error"}));
}

// -- Tokens ------------------------------------------------------------------

#[test]
fn lifetime_tokens_survive_a_restart() {
    let dir = scratch();
    let path = dir.join("metrics.json");
    let first = TokenCounter::open(&path, true);
    first.add(100, 20, false);
    first.add(7, 3, true);
    first.add(-1, 5, false);
    first.flush();

    let second = TokenCounter::open(&path, true);
    second.add(1, 1, false);
    let counts = second.snapshot();
    assert_eq!(counts["session"]["total"], 2);
    let lifetime = &counts["lifetime"];
    assert_eq!(lifetime["prompt_tokens"], 101);
    assert_eq!(lifetime["completion_tokens"], 21);
    assert_eq!(lifetime["total"], 122);
    assert_eq!(lifetime["estimated_total"], 10);
    assert_eq!(
        lifetime["first_seen_at"],
        first.snapshot()["lifetime"]["first_seen_at"]
    );
    // Only the counts are there, no half-written file.
    assert_eq!(std::fs::read_dir(&dir).unwrap().count(), 1);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_damaged_metrics_file_starts_at_zero() {
    let dir = scratch();
    let path = dir.join("metrics.json");
    for damaged in [
        "{\"prompt_tokens\": 5",
        "[1]",
        "",
        "{\"prompt_tokens\": \"x\"}",
    ] {
        std::fs::write(&path, damaged).unwrap();
        let counter = TokenCounter::open(&path, true);
        assert_eq!(counter.snapshot()["lifetime"]["total"], 0, "{damaged}");
        counter.add(2, 1, false);
        counter.flush();
        let again = TokenCounter::open(&path, true);
        assert_eq!(again.snapshot()["lifetime"]["total"], 3, "{damaged}");
    }
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_server_that_may_write_keeps_its_counts() {
    let mut server = start();
    let (status, counts) = server.read("/metrics/tokens");
    assert_eq!(status, 200);
    assert_eq!(counts["lifetime"]["total"], 0);
    server.stop();
    assert!(server.dir.join("metrics.json").exists());
}
