//! The text a model reads: trimmed documents, headers, wrapping, the slate,
//! and the cut to the token budget.

mod common;

use cymatix_core::assemble::*;
use cymatix_core::companions::rank_companions;
use cymatix_core::document::Document;
use cymatix_core::dump::StageDump;
use cymatix_core::window::{build_window, WindowRequest};
use indexmap::IndexMap;
use serde_json::{json, Value};

use common::{assert_stage, config, config_for, goldens, stages_of, Stores, NOW};

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/assemble_vectors.json")).unwrap()
}

fn rows(vectors: &Value, name: &str) -> Vec<Value> {
    vectors[name].as_array().unwrap().clone()
}

fn text(v: &Value) -> &str {
    v.as_str().unwrap()
}

fn number(v: &Value) -> usize {
    v.as_u64().unwrap() as usize
}

fn strings(v: &Value) -> Vec<String> {
    serde_json::from_value(v.clone()).unwrap()
}

/// Where two texts part, with 40 characters around it.
fn difference(want: &str, got: &str) -> String {
    let same = want
        .chars()
        .zip(got.chars())
        .take_while(|(a, b)| a == b)
        .count();
    let around = |s: &str| -> String { s.chars().skip(same.saturating_sub(40)).take(80).collect() };
    format!(
        "at character {same}\n  expected {:?}\n  actual   {:?}",
        around(want),
        around(got)
    )
}

#[test]
fn the_text_matches_every_recorded_answer() {
    for variant in common::VARIANTS {
        let config = config_for(variant);
        let stores = Stores::for_variant(variant, &config);
        let mut checked = 0;
        for golden in goldens(variant).iter().filter(|g| g.is_context()) {
            let reader = stores.get(&golden.store).reader().unwrap();
            let field = |name: &str| golden.request.get(name).and_then(Value::as_str);
            let party = field("party_id")
                .unwrap_or("parity-caller")
                .trim()
                .to_lowercase();
            let request = WindowRequest {
                query: golden.query(),
                session_context: golden.request.get("session_context"),
                party: Some(&party),
                caller_class: field("caller_model_class").unwrap_or("generic"),
                decoder: field("decoder_mode"),
                model: field("model"),
            };
            let mut dump = StageDump::new(None);
            let window = build_window(&reader, &request, &config, NOW, Some(&mut dump)).unwrap();
            let stages = stages_of(&dump);
            for stage in ["classify", "signals", "refined", "budget", "spliced"] {
                assert_stage(golden, stage, stages.get(stage));
            }
            let want = golden.body["content"].as_str().unwrap();
            assert!(
                want == window.text,
                "{} {}",
                golden.id,
                difference(want, &window.text)
            );
            assert_stage(golden, "packet", stages.get("packet"));
            let health = serde_json::to_value(&window.health).unwrap();
            let health = match golden.canonical {
                true => cymatix_core::wire::to_canonical(health).unwrap(),
                false => health,
            };
            let found = common::first_difference(&golden.body["context_health"], &health, "");
            assert!(found.is_none(), "{} health {found:?}", golden.id);
            checked += 1;
        }
        assert!(checked >= 25, "{variant}: {checked}");
    }
}

#[test]
fn trimming_matches_python() {
    for row in rows(&vectors(), "trims") {
        let got = compress_text(text(&row[0]), number(&row[1]), &strings(&row[2]));
        assert!(
            got == text(&row[3]),
            "{row}: {}",
            difference(text(&row[3]), &got)
        );
    }
}

#[test]
fn emoji_at_the_cut() {
    // A family is five characters; the cut falls between them, not inside one.
    let family = "👩‍👩‍👧";
    assert_eq!(
        compress_text(&family.repeat(3), 7, &[]),
        format!("{family}👩\u{200d}")
    );
}

#[test]
fn forged_tag_is_escaped() {
    for row in rows(&vectors(), "markup") {
        assert_eq!(
            neutralize_markup(text(&row[0])),
            text(&row[1]),
            "{}",
            row[0]
        );
    }
}

#[test]
fn source_paths_are_shortened_like_python() {
    let anchors = ["sources".to_string(), "Projects".to_string()];
    for row in rows(&vectors(), "paths") {
        assert_eq!(
            shorten_path(text(&row[0]), &anchors),
            text(&row[1]),
            "{}",
            row[0]
        );
    }
}

#[test]
fn slates_match_python() {
    for row in rows(&vectors(), "slates") {
        let got = small_model_slate(&strings(&row[0]), number(&row[1]));
        assert_eq!(got, text(&row[2]), "{row}");
    }
    for row in rows(&vectors(), "slate_models") {
        assert_eq!(
            wants_slate(text(&row[0])),
            row[1].as_bool().unwrap(),
            "{row}"
        );
    }
}

#[test]
fn headers_match_python() {
    for row in rows(&vectors(), "headers") {
        let scores: Vec<f64> = serde_json::from_value(row["scores"].clone()).unwrap();
        let names = ["tag_exact", "fts5", "harmonic", "authority", "lex_anchor"];
        let tiers: IndexMap<&'static str, f64> = row["tiers"]
            .as_array()
            .unwrap()
            .iter()
            .map(|t| {
                let name = names.into_iter().find(|n| t[0] == **n).unwrap();
                (name, t[1].as_f64().unwrap())
            })
            .collect();
        let got = Header {
            id: text(&row["id"]),
            raw_chars: number(&row["raw"]),
            final_chars: number(&row["cut"]),
            score: row["score"].as_f64().unwrap(),
            tiers: Some(&tiers),
            canonical: row["wire"] == "canonical",
        }
        .render(score_stats(&scores));
        assert_eq!(got, text(&row["want"]), "{row}");
    }
}

#[test]
fn companions_match_python() {
    for row in rows(&vectors(), "companions") {
        let documents: Vec<Document> = row["docs"]
            .as_array()
            .unwrap()
            .iter()
            .map(|d| Document {
                gene_id: text(&d["id"]).into(),
                content: text(&d["content"]).into(),
                source_id: d["source"].as_str().map(String::from),
                sequence_index: d["at"].as_i64(),
                ..Document::default()
            })
            .collect();
        let seeds: Vec<&Document> = strings(&row["seeds"])
            .iter()
            .map(|id| documents.iter().find(|d| d.gene_id == *id).unwrap())
            .collect();
        let got = rank_companions(
            text(&row["query"]),
            &seeds,
            documents.clone(),
            number(&row["max"]),
            |d| row["refuse"] != d.gene_id.as_str(),
        );
        let got: Vec<_> = got.iter().map(|d| d.gene_id.clone()).collect();
        assert_eq!(got, strings(&row["want"]), "{row}");
    }
}

#[test]
fn splice_targets_match_python() {
    for row in rows(&vectors(), "splice_targets") {
        let [fixed, tokens, count] = [0, 1, 2].map(|i| row[i].as_i64().unwrap());
        assert_eq!(
            splice_target(fixed, tokens, count as usize),
            number(&row[3]),
            "{row}"
        );
    }
}

/// The recorded answers show no prompt, only its size, so both sets are
/// compared as text with the file `assemble_vectors.py` exports.
#[test]
fn prompts_match_python() {
    let exported: Value = serde_json::from_str(include_str!("../src/prompts.json")).unwrap();
    for (canonical, set) in [(false, "legacy"), (true, "canonical")] {
        let prompts = exported[set].as_object().unwrap();
        assert_eq!(prompts.len(), 7);
        for (mode, want) in prompts {
            assert_eq!(
                decoder_prompt(mode, canonical),
                Some(text(want)),
                "{set} {mode}"
            );
        }
        assert!(!text(&prompts["full"]).contains('\r'));
    }
    assert_eq!(decoder_prompt("bogus", false), None);
}

#[test]
fn a_question_without_a_match_says_so() {
    let config = config();
    let store = cymatix_core::store::Store::open(&common::fixture("store"), &config).unwrap();
    let reader = store.reader().unwrap();
    let request = WindowRequest {
        query: "zzzz qqqq",
        session_context: None,
        party: None,
        caller_class: "generic",
        decoder: None,
        model: None,
    };
    let window = build_window(&reader, &request, &config, NOW, None).unwrap();
    assert_eq!(
        window.text,
        r#"<cymatix:no_match reason="denatured" do_not_answer="true"/>"#
    );
    assert!(window.gene_ids.is_empty() && window.delivery.is_none());
    assert_eq!(json!(window.health)["freshness_min"], Value::Null);
}
