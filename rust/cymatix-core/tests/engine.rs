//! Whole answers, from the request's fields to the body Python would send.

mod common;

use std::path::Path;
use std::sync::Arc;

use cymatix_core::clock::FixedClock;
use cymatix_core::config::Config;
use cymatix_core::document::Document;
use cymatix_core::engine::{Answer, Engine};
use cymatix_core::know::MtimeCache;
use cymatix_core::packet::{Judging, Labels};
use serde_json::{json, Map, Value};

use common::{
    build_sidecars, config, config_for, first_difference, goldens, normalise, Golden, TempDir, NOW,
};

fn open(path: &Path, config: Config) -> Engine {
    let env = |name: &str| (name == "CYMATIX_PARTY_ID").then(|| "Parity-Caller ".to_string());
    Engine::open(path, config, Arc::new(FixedClock(NOW)), &env).unwrap()
}

/// An engine per fixture store, as a variant was recorded.
struct Engines {
    open: Vec<(&'static str, Engine)>,
    _dir: TempDir,
}

impl Engines {
    fn for_variant(variant: &str) -> Self {
        let dir = TempDir::new(variant);
        let open = ["store", "store-parties"]
            .map(|name| {
                let path = dir.copy_fixture(name);
                if variant == "tantivy" {
                    build_sidecars(&path);
                }
                (name, open(&path, config_for(variant)))
            })
            .into();
        Self { open, _dir: dir }
    }

    fn answer(&self, golden: &Golden) -> Answer {
        let engine = &self
            .open
            .iter()
            .find(|(n, _)| *n == golden.store)
            .unwrap()
            .1;
        ask(engine, &golden.endpoint, &golden.request)
    }
}

fn ask(engine: &Engine, endpoint: &str, request: &Map<String, Value>) -> Answer {
    match endpoint {
        "/context" => engine.context(request, true),
        "/context/packet" => engine.packet(request, true),
        other => panic!("{other}"),
    }
    .unwrap()
}

/// What differs from the recorded answer: the stage first, then the body.
fn difference(golden: &Golden, answer: Answer) -> Option<String> {
    let differs = |what: &str, found: String| {
        let query: String = golden.query().chars().take(80).collect();
        Some(format!("{} [{what}] {query:?}{found}", golden.id))
    };
    if i64::from(answer.status) != golden.status {
        return differs("status", format!(" {} {}", answer.status, answer.body));
    }
    let (stages, body) = normalise(answer.body);
    for (stage, want) in &golden.stages {
        let got = stages.get(stage).unwrap_or(&Value::Null);
        if let Some(found) = first_difference(want, got, "") {
            return differs(stage, found);
        }
    }
    if let Some(extra) = stages.keys().find(|s| !golden.stages.contains_key(*s)) {
        return differs(extra, " should not have run".into());
    }
    first_difference(&golden.body, &body, "").and_then(|found| differs("answer", found))
}

#[test]
fn every_recorded_answer_is_the_same() {
    for variant in common::VARIANTS {
        let engines = Engines::for_variant(variant);
        let goldens = goldens(variant);
        let found: Vec<String> = goldens
            .iter()
            .filter_map(|g| difference(g, engines.answer(g)))
            .collect();
        assert!(
            found.is_empty(),
            "{variant}: {} of {} differ\n{}",
            found.len(),
            goldens.len(),
            found[..found.len().min(8)].join("\n")
        );
    }
}

/// JSON readers do not care about key order, but logs and diffs do.
#[test]
fn fields_come_in_the_recorded_order() {
    fn keys(value: &Value, path: &str, out: &mut Vec<String>) {
        match value {
            Value::Object(fields) => {
                for (key, value) in fields {
                    out.push(format!("{path}.{key}"));
                    keys(value, &format!("{path}.{key}"), out);
                }
            }
            Value::Array(items) => {
                for item in items {
                    keys(item, path, out);
                }
            }
            _ => {}
        }
    }
    for variant in ["fts", "canonical"] {
        let engines = Engines::for_variant(variant);
        for golden in goldens(variant).iter().step_by(7) {
            let (_, body) = normalise(engines.answer(golden).body);
            let (mut want, mut got) = (Vec::new(), Vec::new());
            keys(&golden.body, "", &mut want);
            keys(&body, "", &mut got);
            assert_eq!(want, got, "{}", golden.id);
        }
    }
}

#[test]
fn eight_threads_get_the_serial_answers() {
    let engines = Engines::for_variant("fts");
    let goldens = goldens("fts");
    std::thread::scope(|scope| {
        for start in 0..8 {
            let (engines, goldens) = (&engines, &goldens);
            scope.spawn(move || {
                // Each thread asks everything, from a different place on.
                let from = start * goldens.len() / 8;
                for golden in goldens.iter().cycle().skip(from).take(goldens.len()) {
                    let found = difference(golden, engines.answer(golden));
                    assert!(found.is_none(), "{}", found.unwrap());
                }
            });
        }
    });
}

#[test]
fn item_labels_match_python() {
    let rows: Vec<Value> = serde_json::from_str(include_str!("data/packet_vectors.json")).unwrap();
    let cache = MtimeCache::default();
    for row in rows {
        let (doc, how) = (&row["doc"], &row["how"]);
        let text = |name: &str| doc[name].as_str().map(String::from);
        let document = Document {
            gene_id: text("gene_id").unwrap(),
            content: text("content").unwrap(),
            complement: text("complement").unwrap(),
            summary: text("summary").unwrap(),
            created_at: doc["created_at"].as_f64().unwrap(),
            source_id: text("source_id"),
            source_kind: text("source_kind"),
            observed_at: doc["observed_at"].as_f64(),
            last_verified_at: doc["last_verified_at"].as_f64(),
            volatility_class: text("volatility_class"),
            authority_class: text("authority_class"),
            support_span: text("support_span"),
            ..Document::default()
        };
        // Python takes file names apart by the rules of the system it runs on.
        let source = document.source_id.as_deref().unwrap_or_default();
        if !cfg!(windows) && (source.contains('\\') || source.contains(':')) {
            continue;
        }
        let judging = Judging {
            task: how["task_type"].as_str().unwrap(),
            now: NOW,
            coordinate: how["coordinate_confidence"].as_f64().unwrap(),
            file_coverage: how["file_coverage"].as_f64().unwrap(),
            by_source: false,
        };
        let labels: Labels = judging.labels(&document, &cache);
        let item = labels.item(
            &document,
            how["relevance_score"].as_f64().unwrap(),
            how["max_item_chars"].as_i64().unwrap(),
            how["prefer_raw"].as_bool().unwrap(),
        );
        let target = serde_json::to_value(judging.refresh_target(&item)).unwrap();
        let item = serde_json::to_value(item).unwrap();
        let found = first_difference(&row["item"], &item, "item")
            .or_else(|| first_difference(&row["target"], &target, "target"));
        assert!(found.is_none(), "{row}\n{}", found.unwrap());
    }
}

// -- Requests ----------------------------------------------------------------

fn request(fields: Value) -> Map<String, Value> {
    fields.as_object().unwrap().clone()
}

/// The status and body for a request to the main fixture store.
fn answer(endpoint: &str, fields: Value) -> (u16, Value) {
    let dir = TempDir::new("request");
    let engine = open(&dir.copy_fixture("store"), config());
    let answer = ask(&engine, endpoint, &request(fields));
    (answer.status, answer.body)
}

#[test]
fn a_session_is_refused() {
    for endpoint in ["/context", "/context/packet"] {
        let (status, body) = answer(endpoint, json!({"query": "cache", "session_id": "s1"}));
        assert_eq!(status, 501);
        assert_eq!(body, json!({"error": "sessions are not supported yet"}));
        // Python takes these for no session.
        for none in [json!(null), json!(""), json!("  "), json!(7)] {
            let fields = json!({"query": "cache", "session_id": none});
            assert_eq!(answer(endpoint, fields).0, 200);
        }
    }
}

#[test]
fn a_query_of_the_wrong_type_is_refused() {
    let (status, _) = answer("/context", json!({"query": ["cache"]}));
    assert_eq!(status, 400);
    for nothing in [json!(null), json!(0), json!([]), json!(false)] {
        let (status, body) = answer("/context", json!({"query": nothing}));
        assert_eq!((status, body), (400, json!({"error": "No query provided"})));
    }
    // The packet endpoint asks for the text of whatever it gets.
    assert_eq!(answer("/context/packet", json!({"query": 8080})).0, 200);
}

#[test]
fn a_dump_is_only_given_when_asked_for_and_allowed() {
    let dir = TempDir::new("dump");
    let engine = open(&dir.copy_fixture("store"), config());
    let has_dump = |fields: Value, allowed: bool| {
        let body = engine.packet(&request(fields), allowed).unwrap().body;
        body.get("stage_dump").is_some()
    };
    assert!(has_dump(
        json!({"query": "cache", "stage_dump": true}),
        true
    ));
    assert!(has_dump(
        json!({"query": "cache", "stage_dump": ["fused"]}),
        true
    ));
    assert!(!has_dump(
        json!({"query": "cache", "stage_dump": true}),
        false
    ));
    for no in [json!(1), json!("true"), json!([]), json!(false)] {
        assert!(!has_dump(json!({"query": "cache", "stage_dump": no}), true));
    }
    let only = json!({"query": "cache", "stage_dump": ["fused"]});
    let body = engine.packet(&request(only), true).unwrap().body;
    let stages = body["stage_dump"]["stages"].as_object().unwrap();
    assert_eq!(stages.keys().collect::<Vec<_>>(), ["fused"]);
}

#[test]
fn every_answer_has_its_own_packet_id() {
    let dir = TempDir::new("ids");
    let engine = open(&dir.copy_fixture("store"), config());
    let id = |body: &Value| body["packet_id"].as_str().unwrap().to_string();
    let first = engine
        .packet(&request(json!({"query": "cache"})), false)
        .unwrap();
    let second = engine
        .context(&request(json!({"query": "cache"})), false)
        .unwrap();
    let ids = [id(&first.body), id(&second.body[0])];
    assert_ne!(ids[0], ids[1]);
    for id in &ids {
        assert_eq!(id.len(), 26);
        assert!(id
            .chars()
            .all(|c| "0123456789ABCDEFGHJKMNPQRSTVWXYZ".contains(c)));
    }
    assert_eq!(first.packet_id.as_ref(), Some(&ids[0]));
}

#[test]
fn a_packet_that_cannot_fit_its_own_fields_is_an_error() {
    let dir = TempDir::new("too-small");
    let mut config = config_for("fulltext");
    config.budget.context_max_chars = 10;
    let engine = open(&dir.copy_fixture("store"), config);
    let error = engine.packet(&request(json!({"query": "cache"})), false);
    let message = error.err().unwrap().to_string();
    assert_eq!(
        message,
        "context_max_chars is too small for packet metadata"
    );
}

#[test]
fn a_named_profile_changes_one_request() {
    let dir = TempDir::new("profile");
    let text = std::fs::read_to_string(common::parity_dir().join("../../cymatix.toml")).unwrap();
    let text = format!("{text}\n[retrieval_profiles.small]\nmax_genes_per_turn = 1\n");
    let config = Config::parse(Some(&text), &|_| None).unwrap().0;
    let engine = open(&dir.copy_fixture("store"), config);
    let count = |fields: Value| {
        let body = engine.context(&request(fields), false).unwrap().body;
        body[0]["delivery"]["delivered_count"].as_u64().unwrap()
    };
    let query = "how does the cache eviction policy work";
    assert_eq!(
        count(json!({"query": query, "retrieval_profile": "small"})),
        1
    );
    assert!(count(json!({"query": query})) > 1);
    // A packet adds linked documents, so compare with asking for one.
    let packet = |more: (&str, Value)| {
        let mut fields = request(json!({"query": query, "response_mode": "packet"}));
        fields.insert(more.0.into(), more.1);
        engine.context(&fields, false).unwrap().body
    };
    let body = packet(("retrieval_profile", json!("small")));
    assert_eq!(body["retrieval_profile"], "small");
    let one = packet(("max_genes", json!(1)));
    assert_eq!(body["delivery"], one["delivery"]);
}

/// Items, the chunks added from the same files, and the sources to read again.
#[test]
fn a_packet_holds_no_documents_of_another_party() {
    let dir = TempDir::new("packet-party");
    let path = dir.copy_fixture("store-parties");
    let db = rusqlite::Connection::open(&path).unwrap();
    // Each file now has chunks of every party, so companions could mix them.
    db.execute(
        "UPDATE genes SET source_id = 'shared/' || rowid % 2 || '.md'",
        [],
    )
    .unwrap();
    let owner_of = |id: &str| -> Option<String> {
        let sql = "SELECT party_id FROM gene_attribution WHERE gene_id = ?";
        db.query_row(sql, [id], |r| r.get(0)).ok()
    };
    let mut config = config_for("fulltext");
    config.budget.context_max_chars = 1_000_000;
    config.budget.expression_tokens = 1_000_000;
    config.budget.companion_chunks = 40;
    let engine = open(&path, config);
    for (asked, party) in [
        (None, "parity-caller"),
        (Some("PARTY-B "), "party-b"),
        (Some("stranger"), "stranger"),
    ] {
        let mut fields = request(json!({"query": "handbook travel policy", "max_genes": 2}));
        if let Some(asked) = asked {
            fields.insert("party_id".into(), asked.into());
        }
        let direct = engine.packet(&fields, false).unwrap().body;
        fields.insert("response_mode".into(), "packet".into());
        let through_context = engine.context(&fields, false).unwrap().body;
        for body in [direct, through_context] {
            let companions = body["companions"].as_array().unwrap().len();
            assert!(companions > 5, "{party}: {companions}");
            let ids = body["delivery"]["delivered_gene_ids"].as_array().unwrap();
            for id in ids {
                let owner = owner_of(id.as_str().unwrap());
                assert!(
                    owner.is_none() || owner.as_deref() == Some(party),
                    "{owner:?}"
                );
            }
        }
    }
}

/// Nor does a miss name the replacement another party wrote.
#[test]
fn a_miss_names_no_document_of_another_party() {
    let dir = TempDir::new("superseded-party");
    let path = dir.copy_fixture("store");
    rusqlite::Connection::open(&path)
        .unwrap()
        .execute_batch(
            "INSERT INTO parties (party_id, display_name, created_at) VALUES ('bob', 'b', 0);
             INSERT INTO gene_attribution (gene_id, party_id, authored_at)
               SELECT gene_id, 'bob', 0 FROM genes WHERE supersedes IS NOT NULL;",
        )
        .unwrap();
    let engine = open(&path, config());
    let reason = |party: &str| {
        let query = "How long does the retention period for lifecycle logs last?";
        let fields = request(json!({"query": query, "party_id": party}));
        let body = engine.context(&fields, false).unwrap().body;
        body[0]["miss"]["reason"].clone()
    };
    assert_eq!(reason("bob"), "superseded");
    assert_ne!(reason("alice"), "superseded");
}

#[test]
fn the_authors_of_a_document_are_named() {
    let dir = TempDir::new("authors");
    let path = dir.copy_fixture("store-parties");
    let db = rusqlite::Connection::open(&path).unwrap();
    db.execute_batch(
        "PRAGMA foreign_keys = OFF;
         INSERT INTO participants (participant_id, party_id, handle, started_at, last_heartbeat)
           VALUES ('p1', 'parity-caller', 'laude', 0, 0);
         UPDATE gene_attribution SET participant_id = 'p1' WHERE party_id = 'parity-caller';",
    )
    .unwrap();
    drop(db);
    let engine = open(&path, config());
    let fields = json!({"query": "handbook travel policy", "party_id": "parity-caller"});
    let body = engine.context(&request(fields), false).unwrap().body;
    let citations = body[0]["agent"]["citations"].as_array().unwrap();
    let mine: Vec<_> = citations
        .iter()
        .filter(|c| c.get("authored_by_party").is_some())
        .collect();
    assert!(!mine.is_empty() && mine.len() < citations.len());
    assert!(mine.iter().all(|c| c["authored_by_handle"] == "laude"));
}
