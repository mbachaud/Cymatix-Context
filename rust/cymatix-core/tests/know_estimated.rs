//! A know says whether the store estimated it or people checked answers like
//! it, and marks silence an estimate that is too often wrong.

mod common;

use std::collections::HashSet;
use std::path::{Path, PathBuf};

use cymatix_core::config::Config;
use cymatix_core::engine::{Access, Engine};
use cymatix_core::know_own::{Calibration, Look, Rule, Way, FEWEST_QUESTIONS, SIGNALS};
use cymatix_core::marks::{NotMarked, FEWEST_CHECKED};
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{build_sidecars, config, TempDir, NOW};

const TOPICS: [&str; 4] = [
    "How long does the retention period for lifecycle logs last",
    "cache eviction policy",
    "login token session",
    "sqlite index query schema",
];

fn prepared(dir: &TempDir) -> PathBuf {
    let path = dir.copy_fixture("store");
    let db = Connection::open(&path).unwrap();
    db.execute("UPDATE genes SET supersedes = NULL", [])
        .unwrap();
    db.execute("DELETE FROM health_log", []).unwrap();
    for i in 0..FEWEST_QUESTIONS {
        let query = format!("{} {i}", TOPICS[i % TOPICS.len()]);
        let sql = "INSERT INTO health_log (timestamp, query, status) VALUES (0, ?, 'aligned')";
        db.execute(sql, [query]).unwrap();
    }
    drop(db);
    build_sidecars(&path);
    path
}

fn estimating() -> Config {
    let mut config = config();
    config.know.self_calibrate = true;
    config.context.freshness_basis = "source".into();
    config
}

/// The rule of a store whose best matches stand out, with this cut.
fn rule(cut: Option<f64>) -> Rule {
    let look = |i: usize| {
        let x = (i * 7919 % 1000) as f64 / 1000.0;
        Look {
            target: [x + 1.0; SIGNALS],
            decoy: [x; SIGNALS],
            second: [x; SIGNALS],
        }
    };
    let mut rule = Rule::fit(&(0..300).map(look).collect::<Vec<_>>());
    rule.cut = cut;
    rule.know = f64::from(u8::from(cut.is_some()));
    rule
}

/// A server whose store is sure of every answer on `/context` and, if `both`,
/// in packets.
fn open(path: &Path, config: &Config, both: bool) -> Engine {
    let clock = cymatix_core::clock::from_env(&|_| None);
    let access = Access::ReadWrite;
    let engine = Engine::open(path, config.clone(), access, clock, &|_| None).unwrap();
    let packet = rule(both.then_some(0.0));
    let reader = engine.store().reader().unwrap();
    let made = Calibration::new(&reader, config, 300, NOW, rule(Some(0.0)), packet).unwrap();
    drop(reader);
    engine.config().know.own.set(made);
    engine
}

fn asked(engine: &Engine, path: &str) -> Value {
    let fields = json!({"query": TOPICS[0], "read_only": true});
    let fields = fields.as_object().unwrap();
    match path {
        "/context" => engine.context(fields, false).unwrap().body[0].clone(),
        _ => engine.packet(fields, false).unwrap().body,
    }
}

fn basis(engine: &Engine, path: &str) -> Option<String> {
    let body = asked(engine, path);
    let know = body.get("know").filter(|know| !know.is_null())?;
    assert_eq!(know["found"], true);
    Some(know["basis"].as_str().unwrap_or("not said").to_string())
}

fn mark_all(engine: &Engine, drawn: &Value, is_right: bool) -> Vec<i64> {
    let questions = drawn["questions"].as_array().unwrap();
    for question in questions {
        let shown = question["documents"].as_array().unwrap();
        let ids: Vec<&Value> = shown.iter().map(|d| &d["gene_id"]).collect();
        let fields = match is_right {
            true => json!({"id": question["id"], "verdict": "right", "gene_ids": ids}),
            false => json!({"id": question["id"], "verdict": "wrong"}),
        };
        engine.mark(fields.as_object().unwrap()).unwrap();
    }
    let ids = questions.iter().map(|q| q["id"].as_i64().unwrap());
    ids.collect()
}

fn look_again(engine: &Engine) -> bool {
    engine.calibrate_know(&|_| true).unwrap()
}

#[test]
fn an_estimate_says_so_wherever_an_agent_reads_it() {
    let dir = TempDir::new("estimated-said");
    let path = prepared(&dir);
    let engine = open(&path, &estimating(), true);
    for path in ["/context", "/context/packet"] {
        assert_eq!(basis(&engine, path).as_deref(), Some("estimated"), "{path}");
    }
    // Whoever reads only the advice has to notice as well.
    let agent = &asked(&engine, "/context")["agent"];
    assert_eq!(agent["recommendation"], "verify");
    assert!(agent["hint"].as_str().unwrap().contains("estimate"));
    let packet = asked(&engine, "/context/packet");
    let notes = packet["notes"].as_array().unwrap();
    let is_said = |note: &Value| note.as_str().unwrap().contains("estimate");
    assert_eq!(notes.iter().filter(|n| is_said(n)).count(), 1);
}

/// Python's block has no such field, and nothing is known about these.
#[test]
fn a_know_from_numbers_in_the_settings_is_as_before() {
    let dir = TempDir::new("estimated-legacy");
    let path = prepared(&dir);
    let mut config = estimating();
    config.know.self_calibrate = false;
    config.know.betas = vec![9.0, 0.0, 0.0, 0.0, 0.0, 0.0];
    let engine = open(&path, &config, true);
    for path in ["/context", "/context/packet"] {
        assert_eq!(basis(&engine, path).as_deref(), Some("not said"), "{path}");
    }
    let hint = asked(&engine, "/context")["agent"]["hint"].clone();
    assert!(!hint.as_str().unwrap().contains("estimate"));
}

#[test]
fn a_check_silences_an_estimate_that_is_wrong() {
    let dir = TempDir::new("estimated-wrong");
    let path = prepared(&dir);
    let engine = open(&path, &estimating(), true);
    mark_all(
        &engine,
        &engine.draw_check(FEWEST_CHECKED - 1).unwrap(),
        false,
    );
    assert!(look_again(&engine));
    assert!(basis(&engine, "/context").is_some(), "too few to tell");
    mark_all(&engine, &engine.draw_check(1).unwrap(), false);
    assert!(look_again(&engine));
    for path in ["/context", "/context/packet"] {
        assert_eq!(basis(&engine, path), None, "{path}");
    }
    // It goes on being checked, so that it can come back.
    let more = engine.draw_check(10).unwrap();
    assert_eq!(more["questions"].as_array().unwrap().len(), 10);
}

#[test]
fn an_estimate_that_was_checked_stays_an_estimate() {
    let dir = TempDir::new("estimated-right");
    let path = prepared(&dir);
    let engine = open(&path, &estimating(), true);
    for _ in 0..3 {
        mark_all(&engine, &engine.draw_check(10).unwrap(), true);
    }
    assert!(look_again(&engine));
    // These answers were chosen because the store knew them. They say nothing
    // about where the line should be.
    assert_eq!(basis(&engine, "/context").as_deref(), Some("estimated"));
    let made = engine.config().know.own.get().unwrap();
    let marks = made.marks.as_ref().unwrap();
    assert_eq!(marks.of(Way::Context).counted, 0);
    assert_eq!(marks.of(Way::Context).checked, 30);
    assert_eq!(marks.of(Way::Context).checked_right, 30);
}

#[test]
fn only_answers_the_store_calls_known_are_checked() {
    let dir = TempDir::new("estimated-known");
    let path = prepared(&dir);
    let engine = open(&path, &estimating(), false);
    let drawn = engine.draw_check(10).unwrap();
    mark_all(&engine, &drawn, true);
    look_again(&engine);
    let made = engine.config().know.own.get().unwrap();
    let marks = made.marks.as_ref().unwrap();
    assert_eq!(marks.of(Way::Context).checked, 10);
    assert_eq!(
        marks.of(Way::Packet).checked,
        0,
        "it never knows in packets"
    );

    let silent = open(&path, &estimating(), false);
    let never = Calibration::new(
        &silent.store().reader().unwrap(),
        silent.config(),
        300,
        NOW,
        rule(None),
        rule(None),
    );
    silent.config().know.own.set(never.unwrap());
    mark_all(&silent, &silent.draw_check(10).unwrap(), true);
    let nothing = silent.draw_check(10).unwrap();
    assert_eq!(nothing["questions"], json!([]));
}

#[test]
fn a_store_that_has_not_calibrated_itself_has_nothing_to_check() {
    let dir = TempDir::new("estimated-early");
    let path = prepared(&dir);
    let clock = cymatix_core::clock::from_env(&|_| None);
    let config = estimating();
    let engine = Engine::open(&path, config, Access::ReadWrite, clock, &|_| None).unwrap();
    assert!(matches!(engine.draw_check(10), Err(NotMarked::Refused(_))));
}

/// The strict rule needs questions drawn from all of them, and those that were
/// checked must stay among these.
#[test]
fn the_two_draws_are_kept_apart() {
    let dir = TempDir::new("estimated-apart");
    let path = prepared(&dir);
    let engine = open(&path, &estimating(), true);
    let mut checked = HashSet::new();
    while checked.len() < FEWEST_QUESTIONS {
        checked.extend(mark_all(&engine, &engine.draw_check(10).unwrap(), true));
    }
    // An unfinished check does not hold up the other draw.
    let drawn = engine.draw_marks(10).unwrap();
    assert_eq!(drawn["drawn"], 10);
    assert_eq!(drawn["questions"], json!([]), "each has its mark already");
    look_again(&engine);
    let made = engine.config().know.own.get().unwrap();
    assert_eq!(made.marks.as_ref().unwrap().of(Way::Context).counted, 10);
}

#[test]
fn thirty_wrong_answers_to_random_questions_silence_it_too() {
    let dir = TempDir::new("estimated-random");
    let path = prepared(&dir);
    let engine = open(&path, &estimating(), true);
    for _ in 0..3 {
        mark_all(&engine, &engine.draw_marks(10).unwrap(), false);
    }
    look_again(&engine);
    assert_eq!(basis(&engine, "/context"), None);
}

#[test]
fn thirty_right_answers_to_random_questions_make_it_checked() {
    let dir = TempDir::new("estimated-checked");
    let path = prepared(&dir);
    for required in [false, true] {
        let mut config = estimating();
        config.know.require_marks = required;
        let engine = open(&path, &config, true);
        if !required {
            for _ in 0..3 {
                mark_all(&engine, &engine.draw_marks(10).unwrap(), true);
            }
        }
        look_again(&engine);
        assert_eq!(basis(&engine, "/context").as_deref(), Some("checked"));
        let agent = &asked(&engine, "/context")["agent"];
        assert!(agent["hint"].as_str().unwrap().contains("People checked"));
    }
}

#[test]
fn marks_change_nothing_while_both_settings_are_off() {
    let dir = TempDir::new("estimated-off");
    let path = prepared(&dir);
    let mut config = estimating();
    config.know.self_calibrate = false;
    let engine = open(&path, &config, true);
    let before = asked(&engine, "/context");
    for _ in 0..3 {
        mark_all(&engine, &engine.draw_marks(10).unwrap(), true);
    }
    assert!(!look_again(&engine));
    let after = asked(&engine, "/context");
    assert_eq!(after["miss"], before["miss"]);
    assert_eq!(after["agent"]["hint"], before["agent"]["hint"]);
    assert!(before["miss"].is_object());
}
