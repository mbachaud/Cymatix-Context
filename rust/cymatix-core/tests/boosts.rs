//! What is added on top of the searches: authority, the asking party's own
//! documents, recent use, and links between candidates.

mod common;

use cymatix_core::boosts::{add_boosts, authority_slow_path, RECENT_S};
use cymatix_core::clock;
use cymatix_core::dump::StageDump;
use cymatix_core::kernels::authority::{row_boost, Col};
use cymatix_core::store::Store;
use cymatix_core::tiers::{harmonic_tier, party_scope, run_tiers, Pool};
use rusqlite::Connection;
use serde_json::Value;

use common::{assert_stage, config, config_for, goldens, stages_of, Stores, TempDir, NOW};

#[test]
fn boosts_match_the_recorded_answers() {
    let mut seen = [0; 4];
    for variant in common::VARIANTS {
        let config = config_for(variant);
        let stores = Stores::for_variant(variant, &config);
        for golden in goldens(variant) {
            if !golden.stages.contains_key("tier.lex_anchor") {
                continue;
            }
            let (terms, party) = golden.search(&config);
            let reader = stores.get(&golden.store).reader().unwrap();
            let scope = party_scope(&reader, party.as_deref()).unwrap();
            let mut pool = run_tiers(&reader, &terms, &config, &scope, None)
                .unwrap()
                .unwrap();
            let mut dump = StageDump::new(None);
            let boosts = add_boosts(
                &reader,
                &mut pool,
                &terms,
                &scope,
                &config,
                NOW,
                Some(&mut dump),
            )
            .unwrap();
            assert_stage(
                &golden,
                "tier.harmonic",
                stages_of(&dump).get("tier.harmonic"),
            );
            for (class, count) in ["authority", "party_attr", "access_rate"]
                .into_iter()
                .zip(&mut seen)
            {
                let got = boosts.by_class.get(class).map(|members| {
                    let mut pairs: Vec<_> = members.iter().collect();
                    pairs.sort_by_key(|(id, _)| id.as_str());
                    serde_json::to_value(pairs).unwrap()
                });
                *count += got.is_some() as i32;
                assert_stage(&golden, &format!("add.{class}"), got.as_ref());
            }
            seen[3] += (golden.stages["tier.harmonic"] != Value::Array(vec![])) as i32;
        }
    }
    assert!(seen.iter().all(|n| *n >= 10), "{seen:?}");
}

#[test]
fn slow_path_agrees_with_the_kernel_on_every_fixture_row() {
    let terms: Vec<String> = ["cache", "policy", "handbook", "port", "deploy", "é"]
        .map(String::from)
        .into();
    let (mut decided, mut positive) = (0, 0);
    for name in ["store", "store-parties"] {
        let db = Connection::open(common::fixture(name)).unwrap();
        let mut statement = db
            .prepare("SELECT source_id, promoter, epigenetics FROM genes")
            .unwrap();
        let mut rows = statement.query([]).unwrap();
        while let Some(row) = rows.next().unwrap() {
            let texts: [Option<String>; 3] = [0, 1, 2].map(|i| row.get(i).unwrap());
            let [source, promoter, epigenetics] = texts.each_ref().map(|t| t.as_deref());
            let slow = authority_slow_path(source, promoter, epigenetics, &terms, NOW);
            let fast = row_boost(
                col(source),
                col(promoter),
                col(epigenetics),
                &terms,
                NOW,
                RECENT_S,
            );
            if let Some(fast) = fast {
                assert_eq!(fast, slow, "{source:?} {promoter:?}");
                decided += 1;
                positive += (slow > 0.0) as i32;
            }
        }
    }
    assert!(decided > 250 && positive > 20, "{decided}, {positive}");
}

#[test]
fn slow_path_reads_what_the_kernel_leaves() {
    let terms = ["café".to_string(), "straße".to_string(), "c]d".to_string()];
    let boost = |source, promoter, epigenetics| {
        authority_slow_path(source, promoter, epigenetics, &terms, NOW)
    };
    assert_eq!(boost(Some("docs/CAFÉ.md"), None, None), 2.0);
    assert_eq!(boost(None, Some(r#"{"domains":["Caf\u00e9"]}"#), None), 1.5);
    assert_eq!(
        boost(None, Some(r#"{"domains":["a","b","c","café"]}"#), None),
        0.0
    );
    // A bracket inside a tag ends Python's quick look too early: a miss.
    assert_eq!(boost(None, Some(r#"{"domains":["c]d"]}"#), None), 0.0);
    assert_eq!(
        boost(
            None,
            Some(r#"{ "entities": [], "domains": ["café"] }"#),
            None
        ),
        1.5
    );
    assert_eq!(boost(None, Some(r#"{"domains":["café"]"#), None), 1.5);
    assert_eq!(boost(None, Some(r#"{"x": ["café"]"#), None), 0.0);
    let hour_ago = format!(r#"{{ "created_at": {} }}"#, NOW - 3600.0);
    assert_eq!(boost(None, None, Some(&hour_ago)), 0.5);
    let long_ago = format!(r#"{{ "created_at": {} }}"#, NOW - 3.0 * 86400.0);
    assert_eq!(boost(None, None, Some(&long_ago)), 0.0);
    // Without a date the document counts as made this instant: no age, no boost.
    assert_eq!(boost(None, None, Some("{ }")), 0.0);
    assert_eq!(boost(None, None, Some("{broken")), 0.0);
}

/// `2 * pool` values would be bound; SQLite's limit decides in Python, and a
/// constant here, so that every build gives the same answers.
#[test]
fn harmonic_skipped_above_limit() {
    let config = config();
    let dir = TempDir::new("harmonic");
    let path = dir.copy_fixture("store");
    Connection::open(&path)
        .unwrap()
        .execute_batch(
            "INSERT INTO harmonic_links (gene_id_a, gene_id_b, weight, updated_at)
             VALUES ('n00000', 'n00001', 1.0, 0), ('n00000', 'elsewhere', 1.0, 0)",
        )
        .unwrap();
    let store = Store::open(&path, &config).unwrap();
    let reader = store.reader().unwrap();
    for (size, runs) in [(16_383, true), (16_384, false)] {
        let mut pool = Pool::empty(&config);
        for i in 0..size {
            pool.scores.insert(format!("n{i:05}"), 1.0);
        }
        let mut dump = StageDump::new(None);
        harmonic_tier(&reader, &mut pool, &config, Some(&mut dump)).unwrap();
        let stages = stages_of(&dump);
        let found = stages
            .get("tier.harmonic")
            .map(|t| t.as_array().unwrap().len());
        assert_eq!(found, runs.then_some(2), "{size} candidates");
        assert_eq!(pool.scores["n00001"], if runs { 2.0 } else { 1.0 });
        assert!(!pool.scores.contains_key("elsewhere"));
    }
}

#[test]
fn the_clock_can_be_frozen_for_comparisons() {
    let at = |value: Option<&str>| clock::from_env(&|_| value.map(String::from)).now();
    assert_eq!(at(Some("1798000000")), NOW);
    let real = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs_f64();
    for ignored in [
        None,
        Some(""),
        Some("tomorrow"),
        Some("nan"),
        Some("inf"),
        Some("-5"),
    ] {
        assert!((at(ignored) - real).abs() < 60.0, "{ignored:?}");
    }
}

fn col(text: Option<&str>) -> Col<'_> {
    text.map_or(Col::Missing, Col::Text)
}
