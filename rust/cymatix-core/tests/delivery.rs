//! A session is not sent the same document twice. Whole answers and tables
//! against Python's: `scripts/parity/write_check.py`.

mod common;

use std::path::Path;
use std::sync::{Arc, Mutex};

use cymatix_core::clock::Clock;
use cymatix_core::config::Config;
use cymatix_core::delivery::{delivery_session, manifest, stub};
use cymatix_core::engine::{Access, Engine};
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{config, TempDir, NOW};

struct Hand(Mutex<f64>);

impl Clock for Hand {
    fn now(&self) -> f64 {
        *self.0.lock().unwrap()
    }
}

struct Chat {
    engine: Engine,
    clock: Arc<Hand>,
}

impl Chat {
    fn open(path: &Path, config: Config) -> Self {
        let clock = Arc::new(Hand(Mutex::new(NOW)));
        let engine = Engine::open(path, config, Access::ReadWrite, clock.clone(), &|_| None);
        let engine = engine.unwrap();
        Self { engine, clock }
    }

    fn ask(&self, request: Value) -> Value {
        let fields = request.as_object().unwrap();
        let answer = self.engine.context(fields, false).unwrap();
        assert_eq!(answer.status, 200, "{}", answer.body);
        answer.body[0].clone()
    }

    fn wait(&self, seconds: f64) {
        *self.clock.0.lock().unwrap() += seconds;
    }
}

fn stubs(answer: &Value) -> usize {
    answer["content"].as_str().unwrap().matches('↻').count()
}

fn count(path: &Path, sql: &str) -> i64 {
    let db = Connection::open(path).unwrap();
    db.query_row(sql, [], |r| r.get(0)).unwrap()
}

const LOGGED: &str = "SELECT COUNT(*) FROM session_delivery_log";

#[test]
fn a_stub_says_when_the_document_was_sent() {
    let ago = |queries, age| stub("0123456789abcdef", queries, age, false);
    let want = "[gene=0123456789ab ↻ delivered 3 queries ago / 45s — see earlier response]";
    assert_eq!(ago(3, 45.4), want);
    assert!(ago(0, 0.0).contains("delivered just now / 0s"));
    assert!(ago(1, -5.0).contains("1 queries ago / 0s"));
    assert!(ago(1, 60.0).contains(" / 1m "));
    assert!(ago(1, 150.0).contains(" / 2m "), "halves go to even");
    assert!(ago(1, 3599.0).contains(" / 60m "));
    assert!(ago(1, 5400.0).contains(" / 1.5h "));
    assert!(stub("abc", 1, 1.0, true).starts_with("[document=abc ↻"));
}

#[test]
fn a_named_profile_has_its_own_deliveries() {
    assert_eq!(delivery_session("s", None), "s");
    assert_eq!(delivery_session("s", Some("deep")), "s@profile:deep");
}

#[test]
fn the_second_answer_leaves_out_what_the_first_sent() {
    let dir = TempDir::new("delivery");
    let path = dir.copy_fixture("store");
    let chat = Chat::open(&path, config());
    let request = json!({"query": "sqlite index vacuum page", "session_id": " s "});
    let first = chat.ask(request.clone());
    let sent = first["delivery"]["delivered_count"].as_i64().unwrap();
    assert!(sent > 1 && stubs(&first) == 0);
    assert_eq!(count(&path, LOGGED), sent);

    chat.wait(45.0);
    let second = chat.ask(request.clone());
    assert_eq!(stubs(&second) as i64, sent);
    let text = second["content"].as_str().unwrap();
    // The first question itself does not count.
    assert!(text.contains("delivered just now / 45s"), "{text}");
    assert_eq!(count(&path, LOGGED), sent, "a stub is no delivery");

    let third = chat.ask(request);
    let text = third["content"].as_str().unwrap().to_string();
    assert!(text.contains("delivered 1 queries ago / 45s"), "{text}");
}

#[test]
fn only_an_open_session_with_the_switch_on_elides() {
    let dir = TempDir::new("delivery");
    let path = dir.copy_fixture("store");
    let chat = Chat::open(&path, config());
    let query = "sqlite index vacuum page";
    chat.ask(json!({"query": query, "session_id": "s"}));
    let logged = count(&path, LOGGED);
    for other in [
        json!({"query": query}),
        json!({"query": query, "session_id": "  "}),
        json!({"query": query, "session_id": 7}),
        json!({"query": query, "session_id": "s", "ignore_delivered": true}),
    ] {
        assert_eq!(stubs(&chat.ask(other.clone())), 0, "{other}");
        // As in Python: who asks to ignore deliveries is not tracked either.
        assert_eq!(count(&path, LOGGED), logged, "{other}");
    }
    assert_eq!(
        stubs(&chat.ask(json!({"query": query, "session_id": "t"}))),
        0
    );
    drop(chat);

    let mut off = config();
    off.budget.session_delivery_enabled = false;
    let chat = Chat::open(&path, off);
    assert_eq!(
        stubs(&chat.ask(json!({"query": query, "session_id": "s"}))),
        0
    );
}

#[test]
fn two_threads_one_session_lose_no_rows() {
    let dir = TempDir::new("delivery");
    let path = dir.copy_fixture("store");
    let chat = Chat::open(&path, config());
    let queries = [
        "sqlite index",
        "auth token",
        "cache eviction",
        "network retry",
    ];
    std::thread::scope(|scope| {
        for start in 0..2 {
            let chat = &chat;
            scope.spawn(move || {
                for n in 0..8 {
                    let query = queries[(start * 2 + n) % queries.len()];
                    chat.ask(json!({"query": query, "session_id": "shared"}));
                }
            });
        }
    });
    assert_eq!(count(&path, "SELECT COUNT(*) FROM cwola_log"), 16);
    assert_eq!(count(&path, "SELECT COUNT(*) FROM health_log"), 16);
    let every = "SELECT COUNT(DISTINCT gene_id) FROM session_delivery_log";
    assert!(count(&path, every) > 8);
    // Everything was sent by now.
    for query in queries {
        let answer = chat.ask(json!({"query": query, "session_id": "shared"}));
        let sent = answer["delivery"]["delivered_count"].as_i64().unwrap();
        assert_eq!(stubs(&answer) as i64, sent);
    }
}

#[test]
fn the_manifest_lists_the_newest_first() {
    let dir = TempDir::new("delivery");
    let path = dir.copy_fixture("store");
    let chat = Chat::open(&path, config());
    chat.ask(json!({"query": "sqlite index", "session_id": "s"}));
    chat.wait(10.0);
    chat.ask(json!({"query": "auth token", "session_id": "s"}));
    let db = Connection::open(&path).unwrap();
    let rows = manifest(&db, "s", 500).unwrap();
    assert_eq!(rows.len() as i64, count(&path, LOGGED));
    let times: Vec<f64> = rows
        .iter()
        .map(|r| r["delivered_at"].as_f64().unwrap())
        .collect();
    assert!(times.is_sorted_by(|a, b| a >= b) && times[0] == NOW + 10.0);
    let names: Vec<&String> = rows[0].as_object().unwrap().keys().collect();
    let want = "delivery_id gene_id delivered_at content_hash mode retrieval_id";
    assert_eq!(names, want.split(' ').collect::<Vec<_>>());
    assert_eq!(rows[0]["mode"], "full");
    assert_eq!(rows[0]["content_hash"].as_str().unwrap().len(), 16);
    assert_eq!(manifest(&db, "s", 1).unwrap().len(), 1);
    assert!(manifest(&db, "nobody", 9).unwrap().is_empty());
}

/// Between documents that fit a question equally well, the one that fits the
/// session comes first, until the session is told to start clean.
#[test]
fn a_session_keeps_to_its_topic() {
    let dir = TempDir::new("delivery");
    let path = dir.copy_fixture("store");
    let chat = Chat::open(&path, config());
    // Best first, with the scores. The refined order comes before the text's.
    let order = |query: &str, clean: bool| -> Vec<(String, f64)> {
        let request = json!({"query": query, "session_id": "s", "clean": clean,
            "stage_dump": ["refined"], "ignore_delivered": true, "read_only": true});
        let answer = chat.engine.context(request.as_object().unwrap(), true);
        let body = &answer.unwrap().body[0];
        serde_json::from_value(body["stage_dump"]["stages"]["refined"].clone()).unwrap()
    };
    // Fitting the session is worth 3 percent.
    let queries = [
        "token session",
        "retry limit",
        "stream buffer",
        "soil compost",
    ];
    let (query, before, at) = queries
        .iter()
        .find_map(|query| {
            let found = order(query, true);
            let near = |w: &[(String, f64)]| w[1].1 * 1.029 > w[0].1;
            let at = found.windows(2).position(near)?;
            Some((*query, found, at))
        })
        .expect("two neighbours that are close");
    // An old embedding is only a document's topic; it changes no score.
    let embed = |direction: f32, filter: &str| {
        let numbers = (0..20).flat_map(|n| (direction * (n as f32 - 7.0)).to_le_bytes());
        let blob: Vec<u8> = numbers.collect();
        let sql = format!("UPDATE genes SET embedding = ? WHERE {filter}");
        let db = Connection::open(&path).unwrap();
        assert!(db.execute(&sql, [blob]).unwrap() > 0, "{filter}");
    };
    embed(-1.0, "true");
    embed(1.0, "content LIKE '# database %'");
    embed(1.0, &format!("gene_id = '{}'", before[at + 1].0));

    assert_eq!(order(query, true), before);
    order("database schema migration", true);
    let after = order(query, false);
    let place = |id: &str| after.iter().position(|(other, _)| other == id);
    assert!(place(&before[at + 1].0) < place(&before[at].0), "{after:?}");
    assert_eq!(order(query, true), before);
}
