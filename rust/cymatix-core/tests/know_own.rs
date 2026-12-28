//! A store finds out by itself, from questions without right answers, when
//! its best match can be trusted (`[know] self_calibrate`).

mod common;

use std::collections::HashSet;
use std::path::Path;
use std::time::Duration;

use cymatix_core::config::Config;
use cymatix_core::document::Document;
use cymatix_core::engine::{Access, Engine};
use cymatix_core::know::{decide_for_window, MtimeCache, Verdict};
use cymatix_core::know_own::{
    file_of, known, look_at, signals, Calibration, Evidence, Look, Rule, Way, FEWEST_QUESTIONS,
    SIGNALS,
};
use cymatix_core::learning::learn;
use cymatix_core::packet::{build_packet, PacketRequest};
use cymatix_core::store::Store;
use cymatix_core::window::{build_window, WindowRequest};
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{build_sidecars, config, TempDir, NOW};

const QUESTION: &str = "How long does the retention period for lifecycle logs last?";

/// Numbers from 0 to 1 that look random and are the same every time.
fn noise(seed: u64) -> impl FnMut() -> f64 {
    let mut state = seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1;
    move || {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        (state >> 11) as f64 / (1u64 << 53) as f64
    }
}

/// Questions whose best match scores `lead` more than what is left without it.
fn looks(n: usize, lead: f64) -> Vec<Look> {
    let mut random = noise(7);
    let mut side = |lead: f64| -> [f64; SIGNALS] { std::array::from_fn(|_| random() + lead) };
    (0..n)
        .map(|_| Look {
            target: side(lead),
            decoy: side(0.0),
            second: side(0.0),
        })
        .collect()
}

// -- The rule -----------------------------------------------------------------

#[test]
fn a_store_whose_best_match_stands_out_says_know() {
    let rule = Rule::fit(&looks(300, 1.0));
    let cut = rule.cut.expect("it can tell");
    assert!(rule.right >= 0.85, "{rule:?}");
    assert!(rule.absent_know <= 0.15, "{rule:?}");
    let known = |side: &dyn Fn(&Look) -> [f64; SIGNALS]| {
        let all = looks(300, 1.0);
        let known = all.iter().filter(|l| rule.rate(&side(l)) >= cut);
        known.count() as f64 / 300.0
    };
    assert!(known(&|l| l.target) > 0.8);
    assert!(known(&|l| l.decoy) < 0.16);
    assert_eq!(rule.known(&[2.0; SIGNALS]), Some(rule.right));
    assert_eq!(rule.known(&[0.0; SIGNALS]), None);
}

#[test]
fn a_store_that_cannot_tell_never_says_know() {
    for lead in [0.0, 0.05] {
        let rule = Rule::fit(&looks(300, lead));
        assert_eq!(rule.cut, None, "{rule:?}");
        assert_eq!(rule.known(&[9.0; SIGNALS]), None);
    }
}

/// The best of many wrong documents beats the second best, so a target that is
/// ahead of its decoy by as much as that one is ahead of the next proves
/// nothing.
#[test]
fn the_usual_step_from_second_best_to_best_counts_as_none() {
    let steps = |second: f64| -> Vec<Look> {
        let mut looks = looks(600, 0.1);
        for (at, look) in looks.iter_mut().enumerate() {
            // A third of the questions really have an answer.
            let found = if at % 3 == 0 { 0.4 } else { 0.0 };
            look.target.iter_mut().for_each(|x| *x += found);
            look.second.iter_mut().for_each(|x| *x += second);
        }
        looks
    };
    let (alone, stepped) = (Rule::fit(&steps(0.0)), Rule::fit(&steps(-0.1)));
    assert!(alone.cut.is_some(), "{alone:?}");
    assert!(stepped.know < 0.8 * alone.know, "{stepped:?} {alone:?}");
}

#[test]
fn a_signal_that_never_varies_or_is_no_number_does_no_harm() {
    let mut same = looks(200, 1.0);
    for look in &mut same {
        (look.target[2], look.decoy[2]) = (1.0, 1.0);
    }
    let rule = Rule::fit(&same);
    assert!(rule.cut.is_some());
    assert!(rule.rate(&[0.5; SIGNALS]).is_finite());
    assert_eq!(rule.known(&[f64::NAN; SIGNALS]), None);
}

/// The study was made with scikit-learn; `scripts/know_own_vectors.py` wrote
/// what it gives for the same numbers.
#[test]
fn the_fit_is_that_of_the_study() {
    let vectors: Value = serde_json::from_str(include_str!("data/know_own_vectors.json")).unwrap();
    let looks: Vec<Look> = serde_json::from_value(vectors["looks"].clone()).unwrap();
    let rule = Rule::fit(&looks);
    for (at, want) in vectors["rates"].as_array().unwrap().iter().enumerate() {
        let got = rule.rate(&looks[at].target);
        let want = want.as_f64().unwrap();
        assert!((got - want).abs() < 1e-4, "{at}: {got} instead of {want}");
    }
}

// -- The signals ----------------------------------------------------------------

fn evidence(id: &str, source: &str, has: &[u8], score: f64) -> Evidence {
    Evidence {
        id: id.into(),
        source: source.into(),
        has: has.to_vec(),
        length: 100,
        score,
    }
}

#[test]
fn signals_mean_the_same_in_every_store() {
    let found = [
        evidence("a", "", &[1, 1, 0], 8.0),
        evidence("b", "", &[1, 0, 0], 4.0),
        evidence("c", "", &[0, 0, 0], 2.0),
    ];
    let seen = signals(&[10, 10, 10], 1000, &found).unwrap();
    let near = |at: usize, want: f64| assert!((seen[at] - want).abs() < 1e-9, "{at}: {seen:?}");
    near(0, 2.0 / 3.0); // of the first document
    near(1, 2.0 / 3.0); // of the best one
    near(4, 0.5); // the second scores half
    near(5, 0.75); // the last a quarter
    near(7, 1.0); // the first has the best score
    assert_eq!(signals(&[10], 1000, &[]), None);
    assert_eq!(signals(&[], 1000, &found), None);
}

#[test]
fn copies_of_the_best_match_go_with_it() {
    let found = vec![
        evidence("a", "one.md", &[1, 1], 8.0),
        evidence("b", "one.md", &[1, 0], 7.0),
        evidence("c", "two.md", &[1, 1], 6.0),
        evidence("d", "three.md", &[0, 1], 5.0),
        evidence("e", "", &[1, 0], 4.0),
        evidence("f", "", &[0, 0], 3.0),
    ];
    let left = Evidence::without_first(&found);
    let ids: Vec<&str> = left.iter().map(|e| e.id.as_str()).collect();
    assert_eq!(ids, ["d", "e", "f"]);
}

// -- What is kept -----------------------------------------------------------------

fn calibration(store: &Path, config: &Config, rule: Rule) -> Calibration {
    let store = Store::open(store, config).unwrap();
    let reader = store.reader().unwrap();
    Calibration::new(&reader, config, 300, NOW, rule.clone(), rule).unwrap()
}

/// One that is sure of everything.
fn sure() -> Rule {
    let mut rule = Rule::fit(&looks(300, 1.0));
    rule.cut = Some(0.0);
    rule
}

#[test]
fn a_calibration_only_counts_for_the_store_and_settings_it_was_made_with() {
    let dir = TempDir::new("know-own-file");
    let path = dir.copy_fixture("store");
    let config = config();
    let made = calibration(&path, &config, sure());
    made.save(&path).unwrap();
    assert_eq!(Calibration::load(&path), Some(made.clone()));

    let store = Store::open(&path, &config).unwrap();
    assert!(made.fits(&store.reader().unwrap(), &config).unwrap());
    let mut other = config.clone();
    other.retrieval.fts5_weight += 1.0;
    assert!(!made.fits(&store.reader().unwrap(), &other).unwrap());
    let elsewhere = dir.copy_fixture("store-parties");
    let elsewhere = Store::open(&elsewhere, &config).unwrap();
    assert!(!made.fits(&elsewhere.reader().unwrap(), &config).unwrap());

    std::fs::write(file_of(&path), "{ half").unwrap();
    assert_eq!(Calibration::load(&path), None);
}

/// A lane that serves shards keeps one calibration for all of them.
#[test]
fn a_calibration_can_name_several_shards() {
    let dir = TempDir::new("know-own-shards");
    let config = config();
    let mut made = calibration(&dir.copy_fixture("store"), &config, sure());
    let other = calibration(&dir.copy_fixture("store-parties"), &config, sure());
    made.parts.extend(other.parts);
    let path = dir.path("lane.db");
    made.save(&path).unwrap();
    assert_eq!(Calibration::load(&path).unwrap().parts.len(), 2);
}

// -- Verdicts -------------------------------------------------------------------

fn prepared(dir: &TempDir) -> std::path::PathBuf {
    let path = dir.copy_fixture("store");
    let db = Connection::open(&path).unwrap();
    db.execute("UPDATE genes SET supersedes = NULL", [])
        .unwrap();
    drop(db);
    build_sidecars(&path);
    path
}

fn window_verdict(path: &Path, config: &Config) -> (Verdict, String) {
    let store = Store::open(path, config).unwrap();
    let reader = store.reader().unwrap();
    let request = WindowRequest {
        query: QUESTION,
        caller_class: "generic",
        ..WindowRequest::default()
    };
    let window = build_window(&reader, &request, config, NOW, None).unwrap();
    let cache = MtimeCache::default();
    let verdict = decide_for_window(&reader, &window, QUESTION, None, config, NOW, &cache);
    (verdict, window.text)
}

fn packet(path: &Path, config: &Config) -> Value {
    let store = Store::open(path, config).unwrap();
    let request = PacketRequest {
        query: QUESTION,
        rephrasings: &[],
        party: None,
        task: "explain",
        max_genes: 8,
        raw: false,
        max_item_chars: None,
    };
    let reader = store.reader().unwrap();
    let cache = MtimeCache::default();
    json!(build_packet(&reader, &request, config, NOW, &cache, None).unwrap())
}

#[test]
fn only_the_verdict_changes_and_only_when_it_is_on() {
    let dir = TempDir::new("know-own-verdict");
    let path = prepared(&dir);
    let mut config = config();
    config.context.freshness_basis = "source".into();
    let (before, text) = window_verdict(&path, &config);
    let packet_before = packet(&path, &config);
    assert!(matches!(&before, Verdict::Miss(m) if m.reason == "sparse"));

    let made = calibration(&path, &config, sure());
    config.know.own.set(made.clone());
    assert_eq!(
        window_verdict(&path, &config),
        (before.clone(), text.clone())
    );
    assert_eq!(packet(&path, &config), packet_before);

    config.know.self_calibrate = true;
    let (after, same_text) = window_verdict(&path, &config);
    let Verdict::Know(know) = after else {
        panic!("{after:?}");
    };
    assert_eq!(know.confidence, made.rule(Way::Context).right);
    assert_eq!(same_text, text);
    let mut packet_after = packet(&path, &config);
    assert_eq!(packet_after["know"]["found"], true);
    packet_after["know"] = packet_before["know"].clone();
    packet_after["miss"] = packet_before["miss"].clone();
    // The last note says that this know is an estimate.
    let last = packet_after["notes"].as_array_mut().unwrap().pop();
    assert!(last.unwrap().as_str().unwrap().contains("estimate"));
    assert_eq!(packet_after, packet_before);

    // One that cannot tell leaves every verdict as it was.
    let mut silent = sure();
    silent.cut = None;
    config.know.own.set(calibration(&path, &config, silent));
    assert_eq!(window_verdict(&path, &config), (before, text));
    assert_eq!(packet(&path, &config), packet_before);
}

/// An answer may bring more than the search found, such as the neighbours of a
/// piece. They have no score, and the store was not calibrated with them.
#[test]
fn only_what_the_search_found_is_judged() {
    let dir = TempDir::new("know-own-extra");
    let path = prepared(&dir);
    let mut config = config();
    config.know.self_calibrate = true;
    let store = Store::open(&path, &config).unwrap();
    let reader = store.reader().unwrap();
    let request = WindowRequest {
        query: QUESTION,
        caller_class: "generic",
        ..WindowRequest::default()
    };
    let window = build_window(&reader, &request, &config, NOW, None).unwrap();
    let ids: HashSet<&String> = window.gene_ids.iter().collect();
    let all: Vec<String> = Connection::open(&path)
        .unwrap()
        .prepare("SELECT gene_id FROM genes")
        .unwrap()
        .query_map([], |row| row.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    let others: Vec<String> = all.into_iter().filter(|id| !ids.contains(id)).collect();
    let others = reader.documents(&others[..6], NOW).unwrap();
    let found: Vec<&Document> = window.documents.iter().collect();
    let with_more: Vec<&Document> = others.values().chain(found.iter().copied()).collect();

    let look = look_at(&reader, &config, Way::Context, QUESTION, NOW).unwrap();
    let rate = sure().rate(&look.unwrap().target);
    for (cut, is_known) in [(rate - 1e-9, true), (rate + 1e-9, false)] {
        let mut rule = sure();
        rule.cut = Some(cut);
        config.know.own.set(calibration(&path, &config, rule));
        for documents in [&found, &with_more] {
            let known = known(&reader, &config, Way::Context, &window.matched, documents);
            assert_eq!(known.is_some(), is_known);
        }
    }
}

#[test]
fn a_changed_source_still_wins_over_a_good_match() {
    let dir = TempDir::new("know-own-stale");
    let path = prepared(&dir);
    let source = dir.path("source.md");
    std::fs::write(&source, "text").unwrap();
    let db = Connection::open(&path).unwrap();
    let sql = "UPDATE genes SET source_id = ?1, last_verified_at = 1000";
    db.execute(sql, [source.to_str().unwrap()]).unwrap();
    drop(db);
    let mut config = config();
    config.know.self_calibrate = true;
    config.know.own.set(calibration(&path, &config, sure()));
    let (verdict, _) = window_verdict(&path, &config);
    assert!(
        matches!(&verdict, Verdict::Miss(m) if m.reason == "stale"),
        "{verdict:?}"
    );
}

// -- In a server ------------------------------------------------------------------

fn open(path: &Path, config: &Config, access: Access) -> Engine {
    let clock = cymatix_core::clock::from_env(&|_| None);
    Engine::open(path, config.clone(), access, clock, &|_| None).unwrap()
}

fn log_questions(path: &Path, from: usize, to: usize) {
    let db = Connection::open(path).unwrap();
    let words = "cache eviction policy login token session sqlite index query schema retention \
                 lifecycle logs deploy rollback alert budget invoice";
    let words: Vec<&str> = words.split_whitespace().collect();
    for i in from..to {
        let word = |step: usize| words[(i * step + i / 7) % words.len()];
        let query = format!("{} {} {} {i}", word(1), word(3), word(5));
        db.execute(
            "INSERT INTO health_log (timestamp, query, status) VALUES (0, ?, 'aligned')",
            [query],
        )
        .unwrap();
    }
}

#[test]
fn a_server_calibrates_itself_once_there_are_enough_questions() {
    let dir = TempDir::new("know-own-engine");
    let path = prepared(&dir);
    let mut config = config();
    let go_on = |_: Duration| true;

    log_questions(&path, 0, FEWEST_QUESTIONS - 1);
    let off = open(&path, &config, Access::ReadWrite);
    assert!(!off.calibrate_know(&go_on).unwrap());
    drop(off);

    config.know.self_calibrate = true;
    let engine = open(&path, &config, Access::ReadWrite);
    assert!(!engine.calibrate_know(&go_on).unwrap(), "too few questions");
    log_questions(&path, FEWEST_QUESTIONS, FEWEST_QUESTIONS + 1);
    assert!(engine.calibrate_know(&go_on).unwrap());
    assert!(!engine.calibrate_know(&go_on).unwrap(), "nothing new");
    let kept = Calibration::load(&path).unwrap();
    assert_eq!(kept.questions, FEWEST_QUESTIONS);
    let text = std::fs::read_to_string(file_of(&path)).unwrap();
    assert!(!text.contains("retention"), "no question is kept: {text}");
    drop(engine);

    // The next server begins with it.
    let engine = open(&path, &config, Access::ReadWrite);
    assert_eq!(engine.config().know.own.get().as_deref(), Some(&kept));
    assert!(!engine.calibrate_know(&go_on).unwrap());
    // Twice as many questions tell more.
    log_questions(&path, 1000, 1000 + FEWEST_QUESTIONS);
    assert!(engine.calibrate_know(&go_on).unwrap());
}

/// The same questions give the same calibration, in any order and however
/// often some were asked.
#[test]
fn only_which_questions_there_were_counts() {
    let dir = TempDir::new("know-own-order");
    let path = prepared(&dir);
    let mut config = config();
    config.know.self_calibrate = true;
    let words = [
        "cache policy",
        "login token",
        "sqlite index",
        "retention logs",
    ];
    let asked: Vec<String> = (0..240)
        .map(|i| format!("{} {} {i}", words[i % 4], words[i / 7 % 4]))
        .collect();
    let calibrated = |questions: Vec<&String>| {
        let engine = open(&path, &config, Access::ReadOnly);
        questions
            .iter()
            .for_each(|q| engine.config().know.own.note(q));
        assert!(engine.calibrate_know(&|_| true).unwrap());
        let made = engine.config().know.own.get().unwrap();
        (made.questions, made.rule(Way::Context).clone())
    };
    let once = calibrated(asked.iter().collect());
    assert_eq!(once.0, 240);
    // One question a thousand times must not push the others out.
    let again = asked.iter().rev().chain((0..1000).map(|_| &asked[3]));
    assert_eq!(calibrated(again.collect()), once);
}

/// Of the sets of 100 questions that said know in stores where that is hard,
/// half promised too much (2026-12-26-know-self-calibration-round-2.md).
#[test]
fn a_hundred_questions_are_too_few() {
    let dir = TempDir::new("know-own-few");
    let path = prepared(&dir);
    log_questions(&path, 0, 199);
    let mut config = config();
    config.know.self_calibrate = true;
    let engine = open(&path, &config, Access::ReadOnly);
    assert!(!engine.calibrate_know(&|_| true).unwrap());
    log_questions(&path, 199, 200);
    assert!(engine.calibrate_know(&|_| true).unwrap());
}

/// A store learns which documents a question used, and brings them again. Asked
/// once more without its best match, such a question still looks answered, and
/// the store would think that it cannot tell
/// (2026-12-26-know-and-learning.md).
#[test]
fn a_store_that_learned_calibrates_as_if_it_had_not() {
    let dir = TempDir::new("know-own-learned");
    let path = prepared(&dir);
    let mut config = config();
    config.know.self_calibrate = true;
    log_questions(&path, 0, 220);
    let answer = |engine: &Engine| {
        let fields = json!({"query": QUESTION, "read_only": true, "ignore_delivered": true});
        let body = engine.context(fields.as_object().unwrap(), false);
        let body = body.unwrap().body;
        assert!(body[0]["delivery"].is_object());
        body[0]["delivery"]["delivered_gene_ids"].clone()
    };
    let calibrated = |engine: &Engine| {
        assert!(engine.calibrate_know(&|_| true).unwrap());
        let made = engine.config().know.own.get().unwrap();
        (
            made.rule(Way::Context).clone(),
            made.rule(Way::Packet).clone(),
        )
    };
    let before = open(&path, &config, Access::ReadOnly);
    // Asked of both, because a question also counts for the calibration.
    let unused = answer(&before);
    let plain = calibrated(&before);
    drop(before);

    // Just now, so that recent use counts as well.
    let ids: Vec<String> = Connection::open(&path)
        .unwrap()
        .prepare("SELECT gene_id FROM genes WHERE chromatin < 2 ORDER BY gene_id")
        .unwrap()
        .query_map([], |row| row.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    let engine = open(&path, &config, Access::ReadWrite);
    for (at, used) in ids.chunks(5).enumerate() {
        let used = used.to_vec();
        let link = "INSERT OR REPLACE INTO harmonic_links \
                    (gene_id_a, gene_id_b, weight, updated_at, source) \
                    VALUES (?, ?, 0.9, ?, 'co_retrieved')";
        engine
            .write(move |tx, now| {
                // Not all equally often, or it would make no difference.
                for _ in 0..=at % 4 {
                    learn(tx, &used, now)?;
                }
                for two in used.windows(2) {
                    tx.execute(link, (&two[0], &two[1], now))?;
                }
                Ok(())
            })
            .unwrap();
    }
    let learned = answer(&engine);
    assert_ne!(learned, unused, "the test needs an answer that changed");
    assert_eq!(calibrated(&engine), plain);
    // Only the calibration leaves it out.
    assert_eq!(answer(&engine), learned);
}

#[test]
fn a_calibration_that_is_stopped_leaves_nothing() {
    let dir = TempDir::new("know-own-stopped");
    let path = prepared(&dir);
    log_questions(&path, 0, FEWEST_QUESTIONS);
    let mut config = config();
    config.know.self_calibrate = true;
    let engine = open(&path, &config, Access::ReadWrite);
    assert!(!engine.calibrate_know(&|_| false).unwrap());
    assert!(!file_of(&path).exists());
}

#[test]
fn a_read_only_server_calibrates_in_memory() {
    let dir = TempDir::new("know-own-read-only");
    let path = prepared(&dir);
    log_questions(&path, 0, FEWEST_QUESTIONS);
    let mut config = config();
    config.know.self_calibrate = true;
    let engine = open(&path, &config, Access::ReadOnly);
    assert!(engine.calibrate_know(&|_| true).unwrap());
    assert!(engine.config().know.own.get().is_some());
    assert!(!file_of(&path).exists());
}

#[test]
fn two_stores_in_one_process_keep_their_own() {
    let dir = TempDir::new("know-own-two");
    let path = prepared(&dir);
    let mut config = config();
    config.know.self_calibrate = true;
    let first = open(&path, &config, Access::ReadOnly);
    first
        .config()
        .know
        .own
        .set(calibration(&path, &config, sure()));
    let other = dir.copy_fixture("store-parties");
    let second = first.with_store(&other, Access::ReadOnly).unwrap();
    assert!(second.config().know.own.get().is_none());
    let reloaded = first.with_config(config, &|_| None).unwrap();
    assert!(reloaded.config().know.own.get().is_some());
}
