//! Answers that people marked right or wrong decide when a store says know
//! (`[know] require_marks`).

mod common;

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use cymatix_core::config::Config;
use cymatix_core::engine::{Access, Engine};
use cymatix_core::know_own::{file_of, Way, FEWEST_QUESTIONS};
use cymatix_core::learning::learn;
use cymatix_core::marks::{best_share, Marks, NotMarked, FEWEST_MARKS};
use cymatix_core::principal::Viewer;
use cymatix_core::scope::Scope;
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{build_sidecars, config, TempDir};

// -- The rule -----------------------------------------------------------------

/// `marks_fullfit.py` of the study wrote what its rule gives for these marks.
#[test]
fn the_rule_is_that_of_the_study() {
    let cases: Value = serde_json::from_str(include_str!("data/marks_vectors.json")).unwrap();
    let cases = cases.as_array().unwrap();
    assert!(cases.len() >= 7);
    for case in cases {
        let places: Vec<f64> = serde_json::from_value(case["places"].clone()).unwrap();
        let right: Vec<bool> = serde_json::from_value(case["right"].clone()).unwrap();
        let marks: Vec<(f64, bool)> = places.into_iter().zip(right).collect();
        let (share, _) = best_share(&marks, case["start"].as_f64().unwrap());
        assert_eq!(share, case["share"].as_f64().unwrap(), "{case}");
    }
}

#[test]
fn more_right_answers_never_make_a_store_say_less() {
    let marks = |right: usize| -> Vec<(f64, bool)> {
        let place = |i: usize| (i as f64 + 0.5) / 40.0;
        (0..40).map(|i| (place(i), i >= 40 - right)).collect()
    };
    let shares: Vec<f64> = [0, 10, 20, 30, 40]
        .map(|right| best_share(&marks(right), 0.0).0)
        .to_vec();
    assert_eq!(shares[0], 0.0);
    assert!(shares[4] > 0.8, "{shares:?}");
    assert!(shares.windows(2).all(|two| two[0] <= two[1]), "{shares:?}");
}

/// What the store lets through by itself stays only while the marks do not
/// speak against it.
#[test]
fn wrong_marks_take_back_what_the_store_allowed_itself() {
    let marks = |is_right: bool| -> Vec<(f64, bool)> {
        (0..40)
            .map(|i| ((f64::from(i) + 0.5) / 40.0, is_right))
            .collect()
    };
    assert_eq!(best_share(&marks(false), 0.5).0, 0.0);
    assert!(best_share(&marks(true), 0.5).0 >= 0.5);
}

// -- A store ------------------------------------------------------------------

const TOPICS: [&str; 4] = [
    "How long does the retention period for lifecycle logs last",
    "cache eviction policy",
    "login token session",
    "sqlite index query schema",
];

fn prepared(dir: &TempDir, questions: usize) -> PathBuf {
    let path = dir.copy_fixture("store");
    let db = Connection::open(&path).unwrap();
    db.execute("UPDATE genes SET supersedes = NULL", [])
        .unwrap();
    db.execute("DELETE FROM health_log", []).unwrap();
    for i in 0..questions {
        let query = format!("{} {i}", TOPICS[i % TOPICS.len()]);
        let sql = "INSERT INTO health_log (timestamp, query, status) VALUES (0, ?, 'aligned')";
        db.execute(sql, [query]).unwrap();
    }
    drop(db);
    build_sidecars(&path);
    path
}

fn strict() -> Config {
    let mut config = config();
    config.know.require_marks = true;
    config.context.freshness_basis = "source".into();
    config
}

fn open(path: &Path, config: &Config, access: Access) -> Engine {
    let clock = cymatix_core::clock::from_env(&|_| None);
    Engine::open(path, config.clone(), access, clock, &|_| None).unwrap()
}

fn drawn(engine: &Engine, n: usize) -> Vec<Value> {
    let answer = engine.draw_marks(n).unwrap();
    answer["questions"].as_array().unwrap().clone()
}

fn mark(engine: &Engine, fields: Value) -> Result<Value, NotMarked> {
    engine.mark(fields.as_object().unwrap())
}

/// Says that the first documents of the answers are the right ones.
fn mark_right(engine: &Engine, question: &Value) {
    let shown = question["documents"].as_array().unwrap();
    let ids: Vec<&Value> = shown.iter().map(|d| &d["gene_id"]).collect();
    let fields = json!({"id": question["id"], "verdict": "right", "gene_ids": ids});
    mark(engine, fields).unwrap();
}

fn mark_as(engine: &Engine, question: &Value, verdict: &str) {
    mark(engine, json!({"id": question["id"], "verdict": verdict})).unwrap();
}

fn calibrate(engine: &Engine) -> bool {
    engine.calibrate_know(&|_| true).unwrap()
}

fn counted(engine: &Engine) -> usize {
    let made = engine.config().know.own.get().unwrap();
    made.marks.as_ref().unwrap().of(Way::Context).counted
}

fn asked(engine: &Engine, path: &str) -> Value {
    let fields = json!({"query": TOPICS[0], "read_only": true});
    let fields = fields.as_object().unwrap();
    let answer = match path {
        "/context" => engine.context(fields, false),
        _ => engine.packet(fields, false),
    };
    answer.unwrap().body
}

fn says_know(body: &Value) -> bool {
    let block = body.get("know").or_else(|| body[0].get("know"));
    block.is_some_and(|know| know["found"] == true)
}

fn has_table(path: &Path) -> bool {
    let sql = "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE name = 'know_marks')";
    let db = Connection::open(path).unwrap();
    db.query_row(sql, [], |row| row.get(0)).unwrap()
}

#[test]
fn a_store_says_know_only_after_thirty_drawn_marks() {
    let dir = TempDir::new("marks-thirty");
    let path = prepared(&dir, FEWEST_QUESTIONS);
    let engine = open(&path, &strict(), Access::ReadWrite);
    assert!(calibrate(&engine));
    for path in ["/context", "/context/packet"] {
        assert!(!says_know(&asked(&engine, path)), "{path} without marks");
    }
    for n in [10, 10, 9] {
        for question in drawn(&engine, n) {
            mark_right(&engine, &question);
        }
    }
    assert!(calibrate(&engine), "there are new marks");
    assert_eq!(counted(&engine), FEWEST_MARKS - 1);
    assert!(!says_know(&asked(&engine, "/context")), "29 are too few");

    mark_right(&engine, &drawn(&engine, 1)[0]);
    assert!(calibrate(&engine));
    assert!(!calibrate(&engine), "nothing new");
    assert_eq!(counted(&engine), FEWEST_MARKS);
    for path in ["/context", "/context/packet"] {
        assert!(says_know(&asked(&engine, path)), "{path} with 30 marks");
    }
    let text = std::fs::read_to_string(file_of(&path)).unwrap();
    assert!(!text.contains("retention"), "no question is kept: {text}");
    drop(engine);

    // They stay with the store.
    let engine = open(&path, &strict(), Access::ReadOnly);
    assert!(says_know(&asked(&engine, "/context")));
    assert!(!calibrate(&engine));
    // Without its file it finds the same again.
    std::fs::remove_file(file_of(&path)).unwrap();
    let engine = open(&path, &strict(), Access::ReadOnly);
    assert!(!says_know(&asked(&engine, "/context")));
    assert!(calibrate(&engine));
    assert!(says_know(&asked(&engine, "/context")));
}

#[test]
fn thirty_wrong_answers_keep_a_store_silent() {
    let dir = TempDir::new("marks-wrong");
    let path = prepared(&dir, FEWEST_QUESTIONS);
    let engine = open(&path, &strict(), Access::ReadWrite);
    for verdict in ["wrong", "unsure", "wrong"] {
        for question in drawn(&engine, 10) {
            mark_as(&engine, &question, verdict);
        }
    }
    assert!(calibrate(&engine));
    assert_eq!(counted(&engine), 30, "unsure counts as wrong");
    assert!(!says_know(&asked(&engine, "/context")));
}

/// Leaving out the hard ones would make a store look better than it is.
#[test]
fn a_draw_counts_only_when_all_of_it_is_marked() {
    let dir = TempDir::new("marks-draw");
    let path = prepared(&dir, FEWEST_QUESTIONS);
    let engine = open(&path, &strict(), Access::ReadWrite);
    let ids = |questions: &[Value]| -> Vec<i64> {
        questions
            .iter()
            .map(|q| q["id"].as_i64().unwrap())
            .collect()
    };
    let first = drawn(&engine, 10);
    assert_eq!(first.len(), 10);
    let newest: HashSet<String> = (190..200)
        .map(|i| format!("{} {i}", TOPICS[i % 4]))
        .collect();
    let text = |q: &Value| q["question"].as_str().unwrap().to_string();
    let all: HashSet<String> = first.iter().map(text).collect();
    assert_eq!(all.len(), 10);
    assert_ne!(all, newest, "drawn at random");
    for question in &first[..9] {
        mark_right(&engine, question);
    }
    // No other questions while one is open.
    assert_eq!(ids(&drawn(&engine, 10)), ids(&first[9..]));
    assert!(calibrate(&engine));
    assert_eq!(counted(&engine), 0);
    mark_as(&engine, &first[9], "wrong");
    assert!(calibrate(&engine));
    assert_eq!(counted(&engine), 10);
    let second = drawn(&engine, 10);
    assert!(second.iter().all(|q| !all.contains(&text(q))));
}

#[test]
fn marks_somebody_picked_do_not_count_until_they_are_drawn() {
    let dir = TempDir::new("marks-picked");
    let path = prepared(&dir, FEWEST_QUESTIONS);
    let engine = open(&path, &strict(), Access::ReadWrite);
    for i in 0..FEWEST_QUESTIONS {
        let question = format!("{} {i}", TOPICS[i % 4]);
        mark(&engine, json!({"question": question, "verdict": "wrong"})).unwrap();
    }
    assert!(calibrate(&engine));
    assert_eq!(counted(&engine), 0);
    let status = engine.marks().unwrap();
    assert_eq!(status["picked"], json!(FEWEST_QUESTIONS));
    assert_eq!(status["drawn"], 0);

    // One that is drawn has its mark already, and nothing else is to do.
    let answer = engine.draw_marks(10).unwrap();
    assert_eq!(answer["questions"], json!([]));
    assert_eq!(answer["drawn"], 10);
    assert!(calibrate(&engine));
    assert_eq!(counted(&engine), 10);
}

#[test]
fn a_mark_can_be_changed_and_taken_back() {
    let dir = TempDir::new("marks-back");
    let path = prepared(&dir, FEWEST_QUESTIONS);
    let engine = open(&path, &strict(), Access::ReadWrite);
    let mut all = Vec::new();
    for _ in 0..3 {
        all.extend(drawn(&engine, 10));
        for question in &all[all.len() - 10..] {
            mark_right(&engine, question);
        }
    }
    calibrate(&engine);
    let right = |engine: &Engine| {
        let made = engine.config().know.own.get().unwrap();
        made.marks.as_ref().unwrap().of(Way::Context).right
    };
    assert_eq!(right(&engine), 30);
    mark_as(&engine, &all[0], "wrong");
    assert!(calibrate(&engine), "a change counts at once");
    assert_eq!((counted(&engine), right(&engine)), (30, 29));

    // Taken back it is open again, and as good as wrong until then: else
    // taking marks back would be a way to choose.
    mark(&engine, json!({"id": all[1]["id"], "verdict": null})).unwrap();
    assert!(calibrate(&engine));
    assert_eq!((counted(&engine), right(&engine)), (30, 28));
    let open = drawn(&engine, 10);
    assert_eq!(open.len(), 1);
    assert_eq!(open[0]["id"], all[1]["id"]);

    // One that somebody picked just goes.
    let is_drawn = |question: &String| all.iter().any(|q| q["question"] == json!(question));
    let mut others = (0..FEWEST_QUESTIONS).map(|i| format!("{} {i}", TOPICS[i % 4]));
    let other = others.find(|question| !is_drawn(question)).unwrap();
    let made = mark(&engine, json!({"question": other, "verdict": "wrong"})).unwrap();
    assert_eq!(made["picked"], 1);
    let after = mark(&engine, json!({"id": made["id"], "verdict": null})).unwrap();
    assert_eq!((&after["picked"], &after["drawn"]), (&json!(0), &json!(30)));
}

/// Marks the first documents as the right ones and removes the one named for a
/// question on `topic`. Gives the marks after that, and the questions that
/// are open again.
fn after_a_named_document_is_gone(dir: &TempDir, topic: &str) -> (Marks, Vec<i64>) {
    let path = prepared(dir, FEWEST_QUESTIONS);
    let engine = open(&path, &strict(), Access::ReadWrite);
    let is_on_topic = |q: &Value| q["question"].as_str().unwrap().starts_with(topic);
    let mut all: Vec<Value> = Vec::new();
    // What is drawn is random, so the topic may take another draw.
    while all.len() < FEWEST_MARKS || !all.iter().any(is_on_topic) {
        let questions = drawn(&engine, 10);
        for question in &questions {
            let first = &question["documents"][0]["gene_id"];
            let fields = json!({"id": question["id"], "verdict": "right", "gene_ids": [first]});
            mark(&engine, fields).unwrap();
        }
        all.extend(questions);
    }
    calibrate(&engine);
    let marks = || {
        let made = engine.config().know.own.get().unwrap();
        made.marks.clone().unwrap()
    };
    let before = marks();
    assert!(before.lapsed.is_empty());

    let question = all.iter().find(|q| is_on_topic(q)).unwrap();
    let gone = question["documents"][0]["gene_id"].as_str().unwrap();
    let db = Connection::open(&path).unwrap();
    db.execute("DELETE FROM genes WHERE gene_id = ?", [gone])
        .unwrap();
    drop(db);
    assert!(calibrate(&engine), "a marked document is gone");
    let after = marks();
    let counted = |marks: &Marks| marks.of(Way::Context).counted;
    assert_eq!((counted(&before), counted(&after)), (all.len(), all.len()));
    assert!(after.of(Way::Context).right < before.of(Way::Context).right);
    let drawn_before = |q: &Value| all.iter().any(|old| old["id"] == q["id"]);
    let open = drawn(&engine, 10);
    let open = open.iter().filter(|q| drawn_before(q));
    (after, open.map(|q| q["id"].as_i64().unwrap()).collect())
}

/// An id is made from the text, so a document whose text changed is another.
#[test]
fn a_mark_is_open_again_when_the_answer_holds_what_nobody_judged() {
    let dir = TempDir::new("marks-changed");
    // Another document takes the place of the one that is gone.
    let (after, open) = after_a_named_document_is_gone(&dir, "login token session");
    assert!(!open.is_empty());
    assert!(open.iter().all(|id| after.lapsed.contains_key(id)));
}

#[test]
fn a_mark_stays_when_the_answer_holds_only_what_somebody_judged() {
    let dir = TempDir::new("marks-kept");
    // The answer has room to spare: nothing new comes in, and what is left was
    // there when somebody named only the first one.
    let (after, open) = after_a_named_document_is_gone(&dir, TOPICS[0]);
    assert!(after.lapsed.is_empty(), "{:?}", after.lapsed);
    assert!(
        open.is_empty(),
        "it counts as wrong, and nobody is asked again"
    );
}

/// Every question teaches the store to bring other documents along. Nobody has
/// judged those, but the marks have to outlive that.
#[test]
fn marks_stay_when_the_store_learns() {
    let dir = TempDir::new("marks-learn");
    let path = prepared(&dir, FEWEST_QUESTIONS);
    let engine = open(&path, &strict(), Access::ReadWrite);
    for _ in 0..3 {
        for question in drawn(&engine, 10) {
            mark_as(&engine, &question, "wrong");
        }
    }
    calibrate(&engine);
    let marks = |engine: &Engine| {
        let made = engine.config().know.own.get().unwrap();
        made.marks.clone().unwrap()
    };
    let before = marks(&engine);
    let ids: Vec<String> = Connection::open(&path)
        .unwrap()
        .prepare("SELECT gene_id FROM genes WHERE chromatin < 2 ORDER BY gene_id")
        .unwrap()
        .query_map([], |row| row.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    for (at, used) in ids.chunks(5).enumerate() {
        let used = used.to_vec();
        engine
            .write(move |tx, now| {
                for _ in 0..=at % 4 {
                    learn(tx, &used, now)?;
                }
                Ok(())
            })
            .unwrap();
    }
    drop(engine);
    // Looks at every mark again.
    std::fs::remove_file(file_of(&path)).unwrap();
    let engine = open(&path, &strict(), Access::ReadWrite);
    assert!(calibrate(&engine));
    assert_eq!(marks(&engine), before);
    assert!(before.lapsed.is_empty());
}

#[test]
fn marks_change_nothing_while_the_setting_is_off() {
    let dir = TempDir::new("marks-off");
    let path = prepared(&dir, FEWEST_QUESTIONS);
    let mut off = config();
    off.know.self_calibrate = true;
    let engine = open(&path, &off, Access::ReadWrite);
    calibrate(&engine);
    assert!(!has_table(&path), "nothing is added before somebody asks");
    let mut before = asked(&engine, "/context/packet");
    for _ in 0..3 {
        for question in drawn(&engine, 10) {
            mark_as(&engine, &question, "wrong");
        }
    }
    assert!(!calibrate(&engine));
    let mut after = asked(&engine, "/context/packet");
    for body in [&mut before, &mut after] {
        body.as_object_mut().unwrap().remove("packet_id");
    }
    assert_eq!(after["know"], before["know"]);
    assert_eq!(after["miss"], before["miss"]);
}

/// Marks are to be the only way to know, so numbers in the settings are not.
#[test]
fn a_calibration_in_the_settings_does_not_replace_marks() {
    let dir = TempDir::new("marks-legacy");
    let path = prepared(&dir, 10);
    let mut config = strict();
    config.know.betas = vec![9.0, 0.0, 0.0, 0.0, 0.0, 0.0];
    for (required, is_known) in [(false, true), (true, false)] {
        config.know.require_marks = required;
        let engine = open(&path, &config, Access::ReadOnly);
        for path in ["/context", "/context/packet"] {
            assert_eq!(says_know(&asked(&engine, path)), is_known, "{path}");
        }
    }
}

// -- Who may ------------------------------------------------------------------

#[test]
fn nobody_marks_a_store_that_must_not_change() {
    let dir = TempDir::new("marks-frozen");
    let path = prepared(&dir, 20);
    for access in [Access::ReadOnly, Access::Frozen] {
        let engine = open(&path, &strict(), access);
        assert!(matches!(engine.draw_marks(5), Err(NotMarked::Frozen)));
        let picked = json!({"question": format!("{} 0", TOPICS[0]), "verdict": "wrong"});
        assert!(matches!(mark(&engine, picked), Err(NotMarked::Frozen)));
        assert_eq!(engine.marks().unwrap()["drawn"], 0);
    }
    assert!(!has_table(&path));
}

/// Nobody knows who asked what, and a mark counts for everybody.
#[test]
fn who_sees_a_part_of_the_store_neither_marks_nor_reads_marks() {
    let dir = TempDir::new("marks-limited");
    let path = prepared(&dir, 20);
    let whole = open(&path, &strict(), Access::ReadWrite);
    let viewer = Viewer {
        scope: Some(Arc::new(Scope::nothing())),
        ..Viewer::default()
    };
    let engine = whole.seen_by(viewer);
    assert!(matches!(engine.draw_marks(5), Err(NotMarked::Limited)));
    assert!(matches!(engine.marks(), Err(NotMarked::Limited)));
    let picked = json!({"question": format!("{} 0", TOPICS[0]), "verdict": "wrong"});
    assert!(matches!(mark(&engine, picked), Err(NotMarked::Limited)));
}

#[test]
fn what_makes_no_sense_is_refused() {
    let dir = TempDir::new("marks-refused");
    let path = prepared(&dir, 20);
    let engine = open(&path, &strict(), Access::ReadWrite);
    let question = drawn(&engine, 1).remove(0);
    let id = &question["id"];
    let shown = &question["documents"][0]["gene_id"];
    for fields in [
        json!({}),
        json!({"id": id}),
        json!({"id": id, "verdict": "maybe"}),
        json!({"id": id, "verdict": "right"}),
        json!({"id": id, "verdict": "right", "gene_ids": []}),
        json!({"id": id, "verdict": "right", "gene_ids": ["not-shown"]}),
        json!({"id": id, "verdict": "wrong", "gene_ids": [shown]}),
        json!({"id": id, "verdict": "wrong", "question": "both"}),
        json!({"id": id, "verdict": "wrong", "typo": 1}),
        json!({"id": 999, "verdict": "wrong"}),
        json!({"question": "never asked", "verdict": "wrong"}),
    ] {
        let refused = mark(&engine, fields.clone());
        assert!(matches!(refused, Err(NotMarked::Refused(_))), "{fields}");
    }
    assert_eq!(engine.marks().unwrap()["open"], 1);
}

/// The question of a saved chat is erased with it, wherever it was written.
#[test]
fn an_erased_chat_takes_its_mark_along() {
    let dir = TempDir::new("marks-erased");
    let path = prepared(&dir, 20);
    let engine = open(&path, &strict(), Access::ReadWrite);
    let question = format!("{} 0", TOPICS[0]);
    let picked = json!({"question": question, "verdict": "wrong"});
    mark(&engine, picked).unwrap();
    engine.learn(
        question.clone(),
        "The answer is kvothe-seventeen.".into(),
        None,
    );
    let find = "SELECT gene_id FROM genes WHERE content LIKE '%kvothe-seventeen%'";
    let mut saved: Option<String> = None;
    for _ in 0..200 {
        let db = Connection::open(&path).unwrap();
        saved = db.query_row(find, [], |row| row.get(0)).ok();
        if saved.is_some() {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    let selection = cymatix_core::erase::Selection {
        ids: Some(vec![saved.expect("the chat was saved")]),
        ..Default::default()
    };
    let done = engine.erase(&selection, false).unwrap().unwrap();
    assert_eq!(done.deleted, 1);
    assert_eq!(engine.marks().unwrap()["picked"], 0);
}
