//! What a query is taken to mean: its class, its keywords, its search terms.

mod common;

use cymatix_core::paths::{file_tokens, path_tokens};
use cymatix_core::pytext::is_word;
use cymatix_core::signals::*;
use serde_json::{json, Value};

use common::{assert_stage, config_for, goldens, VARIANTS};

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/signal_vectors.json")).unwrap()
}

fn rows(vectors: &Value, name: &str) -> Vec<Value> {
    vectors[name].as_array().unwrap().clone()
}

fn strings(v: &Value) -> Vec<String> {
    serde_json::from_value(v.clone()).unwrap()
}

#[test]
fn every_recorded_question_gives_pythons_terms() {
    for variant in VARIANTS {
        let config = config_for(variant);
        let (mut contexts, mut packets) = (0, 0);
        for golden in goldens(variant).iter().filter(|g| g.status == 200) {
            let query = golden.query();
            let (domains, entities) = if golden.is_context() {
                contexts += 1;
                let c = classify(query);
                let actual = json!({"cls": c.cls, "cap": c.cap, "decoder": c.decoder});
                assert_stage(golden, "classify", Some(&actual));
                let (domains, entities) = extract(query);
                let hint = golden.request.get("session_context");
                (domains, with_session_context(entities, hint))
            } else {
                packets += 1;
                extract_for_packet(query)
            };
            let actual = json!({"domains": domains, "entities": entities});
            assert_stage(golden, "signals", Some(&actual));

            let mut query_terms = expand_terms(&domains, &config.synonym_map);
            query_terms.extend(expand_terms(&entities, &config.synonym_map));
            assert_stage(golden, "query_terms", Some(&json!(query_terms)));

            // The store stops here when there is nothing to search for.
            if golden.stages.contains_key("fts_terms") {
                let text = golden.is_context().then_some(query);
                let fts = fts_terms(text, &query_terms);
                assert_stage(golden, "fts_terms", Some(&json!(fts)));
                let min = config.retrieval.query_title_min_terms;
                let title = title_terms(text.unwrap_or_default(), &fts, min);
                assert_stage(golden, "title_terms", Some(&json!(title)));
            } else {
                assert!(query_terms.is_empty(), "{}", golden.id);
            }
        }
        let least = if variant == "canonical" || variant == "fulltext" {
            25
        } else {
            100
        };
        assert!(
            contexts >= least && packets >= 5,
            "{variant}: {contexts}, {packets}"
        );
    }
}

#[test]
fn edge_wording_is_understood_like_python() {
    let vectors = vectors();
    for row in rows(&vectors, "queries") {
        let query = row["query"].as_str().unwrap();
        let c = classify(query);
        let (domains, entities) = extract(query);
        let terms = search_terms(query);
        let title = title_terms(query, &terms, 24);
        let actual = json!({
            "query": query, "cls": c.cls, "cap": c.cap, "decoder": c.decoder, "signals": c.signals,
            "reason": null, "domains": domains, "entities": entities,
            "search_terms": terms, "title_terms": title,
        });
        assert_eq!(actual, row);
    }
}

#[test]
fn paths_split_like_python() {
    let vectors = vectors();
    for row in rows(&vectors, "paths") {
        let path = row[0].as_str().unwrap();
        let sorted =
            |tokens: std::collections::BTreeSet<String>| tokens.into_iter().collect::<Vec<_>>();
        assert_eq!(
            sorted(path_tokens(path)),
            strings(&row[1]),
            "path_tokens {path:?}"
        );
        assert_eq!(
            sorted(file_tokens(path)),
            strings(&row[2]),
            "file_tokens {path:?}"
        );
    }
}

#[test]
fn session_hints_add_terms_and_odd_ones_are_ignored() {
    let vectors = vectors();
    for row in rows(&vectors, "session_hints") {
        let (_, entities) = extract("deploy steps");
        let actual = with_session_context(entities, Some(&row[0]));
        assert_eq!(actual, strings(&row[1]), "{}", row[0]);
    }
}

#[test]
fn decoder_modes_match_pythons_table() {
    let vectors = vectors();
    let rows = rows(&vectors, "decoder_modes");
    assert_eq!(rows.len(), 24);
    for row in rows {
        let (class, caller) = (row[0].as_str().unwrap(), row[1].as_str().unwrap());
        assert_eq!(
            decoder_mode(class, caller),
            row[2].as_str(),
            "{class}, {caller}"
        );
    }
}

#[test]
fn word_characters_are_pythons() {
    let vectors = vectors();
    let edges: Vec<u32> = serde_json::from_value(vectors["word_edges"][0].clone()).unwrap();
    // Between the first edge and the second is a run of word characters.
    let mut differ = Vec::new();
    let mut words = 0;
    for run in edges.chunks(2) {
        words += (run[0]..run[1]).len();
        differ.extend(
            (run[0]..run[1])
                .filter_map(char::from_u32)
                .filter(|c| !is_word(*c)),
        );
    }
    assert!(words > 100_000);
    assert_eq!(
        differ,
        Vec::<char>::new(),
        "Python calls these word characters"
    );
    for c in [' ', '-', '.', '\u{301}', '\u{200d}', '😀', '’', '·'] {
        assert!(!is_word(c), "{c:?}");
    }
}

#[test]
fn a_fiscal_year_brings_its_plain_year() {
    for (query, want) in [
        ("3M's FY2018 capex?", "3M's FY2018 2018 capex?"),
        ("capex in FY'18", "capex in FY'18 2018"),
        ("capex in FY\u{2019}18.", "capex in FY\u{2019}18 2018."),
        ("FY22 and FY 23", "FY22 2022 and FY 23 2023"),
        ("(FY2018)-FY2019", "(FY2018 2018)-FY2019 2019"),
        (
            "\u{e9}t\u{e9} FY2020 \u{20ac}",
            "\u{e9}t\u{e9} FY2020 2020 \u{20ac}",
        ),
        // Has the plain year already, is no year, or may be a name.
        ("capex in FY 2018", "capex in FY 2018"),
        (
            "AMPLIFY2018 fy2018 FY123456 FY1 FY",
            "AMPLIFY2018 fy2018 FY123456 FY1 FY",
        ),
        ("", ""),
    ] {
        assert_eq!(with_fiscal_years(query), want);
    }
}
