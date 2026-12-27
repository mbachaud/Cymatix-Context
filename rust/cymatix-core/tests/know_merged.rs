//! `[know] self_calibrate` when a question brings rephrasings: a store is
//! calibrated with single searches, so the question's own search is judged,
//! not the merged list.

mod common;

use std::path::{Path, PathBuf};

use cymatix_core::config::Config;
use cymatix_core::document::Document;
use cymatix_core::know::{decide_for_window, MtimeCache, Verdict};
use cymatix_core::know_own::{known, look_at, Calibration, Look, Rule, Way, SIGNALS};
use cymatix_core::packet::{build_packet, PacketRequest};
use cymatix_core::store::Store;
use cymatix_core::window::{build_window, Window, WindowRequest};
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{build_sidecars, config, TempDir, NOW};

const QUESTION: &str = "How long does the retention period for lifecycle logs last?";
const NOTHING: &str = "zzyzx qwghlm";

fn prepared(dir: &TempDir) -> PathBuf {
    let path = dir.copy_fixture("store");
    let db = Connection::open(&path).unwrap();
    db.execute("UPDATE genes SET supersedes = NULL", [])
        .unwrap();
    drop(db);
    build_sidecars(&path);
    path
}

/// A rule that rates the signals of single searches, with this cut.
fn rule(cut: Option<f64>) -> Rule {
    let look = |at: usize| {
        let x: [f64; SIGNALS] = std::array::from_fn(|i| ((at * (i + 3)) % 17) as f64 / 17.0);
        Look {
            target: x.map(|x| x + 1.0),
            decoy: x,
            second: x,
        }
    };
    let mut rule = Rule::fit(&(0..200).map(look).collect::<Vec<_>>());
    rule.cut = cut;
    rule
}

fn calibrate(path: &Path, config: &Config, context: Rule, packet: Rule) {
    let store = Store::open(path, config).unwrap();
    let reader = store.reader().unwrap();
    let made = Calibration::new(&reader, config, 200, NOW, context, packet).unwrap();
    config.know.own.set(made);
}

fn settings() -> Config {
    let mut config = config();
    config.know.self_calibrate = true;
    config.context.freshness_basis = "source".into();
    config
}

fn window(path: &Path, config: &Config, query: &str, rephrasings: &[&str]) -> (Window, Verdict) {
    let store = Store::open(path, config).unwrap();
    let reader = store.reader().unwrap();
    let rephrasings: Vec<String> = rephrasings.iter().map(|t| t.to_string()).collect();
    let request = WindowRequest {
        query,
        rephrasings: &rephrasings,
        caller_class: "generic",
        ..WindowRequest::default()
    };
    let window = build_window(&reader, &request, config, NOW, None).unwrap();
    let cache = MtimeCache::default();
    let verdict = decide_for_window(&reader, &window, query, None, config, NOW, &cache);
    (window, verdict)
}

fn packet(path: &Path, config: &Config, query: &str, rephrasings: &[&str]) -> Value {
    let store = Store::open(path, config).unwrap();
    let rephrasings: Vec<String> = rephrasings.iter().map(|t| t.to_string()).collect();
    let request = PacketRequest {
        query,
        rephrasings: &rephrasings,
        party: None,
        task: "explain",
        max_genes: 8,
        raw: false,
        max_item_chars: None,
    };
    let cache = MtimeCache::default();
    let reader = store.reader().unwrap();
    json!(build_packet(&reader, &request, config, NOW, &cache, None).unwrap())
}

const OTHERS: [&str; 2] = [
    "cache eviction policy ttl",
    "session token expiry after login",
];

#[test]
fn rephrasings_leave_the_verdict_on_the_question_as_it_is() {
    let dir = TempDir::new("know-merged-same");
    let path = prepared(&dir);
    let config = settings();
    let rate = {
        let store = Store::open(&path, &config).unwrap();
        let reader = store.reader().unwrap();
        let look = look_at(&reader, &config, Way::Context, QUESTION, NOW).unwrap();
        rule(None).rate(&look.unwrap().target)
    };
    for (cut, is_known) in [(rate - 1e-9, true), (rate + 1e-9, false)] {
        calibrate(&path, &config, rule(Some(cut)), rule(None));
        let (alone, plain) = window(&path, &config, QUESTION, &[]);
        let (merged, verdict) = window(&path, &config, QUESTION, &OTHERS);
        assert_ne!(alone.gene_ids, merged.gene_ids, "nothing was merged");
        assert_eq!(matches!(plain, Verdict::Know(_)), is_known);
        assert_eq!(matches!(verdict, Verdict::Know(_)), is_known);
    }
}

#[test]
fn a_question_that_finds_nothing_itself_is_not_known() {
    let dir = TempDir::new("know-merged-nothing");
    let path = prepared(&dir);
    let config = settings();
    calibrate(&path, &config, rule(Some(0.0)), rule(Some(0.0)));
    let (found, verdict) = window(&path, &config, NOTHING, &[QUESTION]);
    assert!(!found.documents.is_empty());
    assert!(matches!(verdict, Verdict::Miss(_)), "{verdict:?}");
    let packet = packet(&path, &config, NOTHING, &[QUESTION]);
    assert!(!packet["delivery"]["delivered_gene_ids"]
        .as_array()
        .unwrap()
        .is_empty());
    assert!(packet["know"].is_null(), "{}", packet["know"]);
}

/// The match that was rated has to be in the answer.
#[test]
fn a_best_match_that_is_not_delivered_is_not_known() {
    let dir = TempDir::new("know-merged-left-out");
    let path = prepared(&dir);
    let config = settings();
    calibrate(&path, &config, rule(Some(0.0)), rule(None));
    let (window, verdict) = window(&path, &config, QUESTION, &OTHERS);
    assert!(matches!(verdict, Verdict::Know(_)));
    let own = window.matched.own.as_ref().expect("its own search");
    let best = own[0].gene_id.clone();
    let store = Store::open(&path, &config).unwrap();
    let reader = store.reader().unwrap();
    let judged =
        |documents: &[&Document]| known(&reader, &config, Way::Context, &window.matched, documents);
    let all: Vec<&Document> = window.documents.iter().collect();
    let without: Vec<&Document> = all.iter().copied().filter(|d| d.gene_id != best).collect();
    assert!(judged(&all).is_some());
    assert!(judged(&without).is_none());
}

/// With rephrasings a packet searches as an answer does, so the rule for
/// answers counts.
#[test]
fn a_packet_with_rephrasings_is_judged_as_an_answer() {
    let dir = TempDir::new("know-merged-packet");
    let path = prepared(&dir);
    let config = settings();
    for (context, of_packet) in [(Some(0.0), None), (None, Some(0.0))] {
        calibrate(&path, &config, rule(context), rule(of_packet));
        let plain = packet(&path, &config, QUESTION, &[]);
        let merged = packet(&path, &config, QUESTION, &OTHERS);
        assert_eq!(plain["know"].is_object(), of_packet.is_some());
        assert_eq!(merged["know"].is_object(), context.is_some());
    }
}

/// From the delivery thread, whose own version of this change searched again
/// with the question alone: for an answer the verdict has to come out the
/// same.
#[test]
fn unrelated_rephrasings_do_not_change_what_is_known() {
    let dir = TempDir::new("know-merged-unrelated");
    let path = prepared(&dir);
    let config = settings();
    let others = ["deploy rollback alert", "invoice budget"];
    let rate = {
        let store = Store::open(&path, &config).unwrap();
        let reader = store.reader().unwrap();
        let look = look_at(&reader, &config, Way::Context, QUESTION, NOW).unwrap();
        rule(None).rate(&look.unwrap().target)
    };
    for (cut, is_known) in [(rate - 1e-9, true), (rate + 1e-9, false)] {
        calibrate(&path, &config, rule(Some(cut)), rule(None));
        for rephrasings in [&[][..], &others] {
            let (_, verdict) = window(&path, &config, QUESTION, rephrasings);
            assert_eq!(matches!(verdict, Verdict::Know(_)), is_known);
        }
    }
}

/// The search inside a filing that a question names joins the others, so what
/// a store learns from has to leave it out as well.
#[test]
fn a_store_learns_from_single_searches_only() {
    let dir = TempDir::new("know-merged-filing");
    let path = dir.copy_fixture("store");
    let mut sql = String::new();
    for year in 2010..2024 {
        for (page, text) in [
            "zzgizmo sales outlook",
            "zzgizmo sales by region",
            "zzgizmo board",
        ]
        .iter()
        .enumerate()
        {
            sql += &format!(
                "INSERT INTO genes (gene_id, source_id, content, chromatin)
                   VALUES ('g{year}{page}', '/f/ZZGIZMO_{year}_10K/page_{page}.txt', '{text}', 0);"
            );
        }
    }
    Connection::open(&path)
        .unwrap()
        .execute_batch(&sql)
        .unwrap();
    build_sidecars(&path);
    let usual = settings();
    let mut looks = settings();
    looks.retrieval.filing_search_enabled = true;
    let query = "zzgizmo sales outlook for FY2012";
    let (without, _) = window(&path, &usual, query, &[]);
    let (with, _) = window(&path, &looks, query, &[]);
    assert_ne!(without.gene_ids, with.gene_ids, "no filing was looked at");
    let store = Store::open(&path, &usual).unwrap();
    let reader = store.reader().unwrap();
    for way in [Way::Context, Way::Packet] {
        let look = |config: &Config| look_at(&reader, config, way, query, NOW).unwrap();
        assert_eq!(look(&looks), look(&usual), "{way:?}");
    }
}
