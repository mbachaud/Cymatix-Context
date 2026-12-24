//! The two refiners that reorder what retrieval returned: the frequency
//! spectrum and the random walk over used-together links.

mod common;

use cymatix_core::config::Config;
use cymatix_core::refine::{refine, spectrum_bin, spectrum_keywords, walk_boosts};
use cymatix_core::retrieve::retrieve;
use cymatix_core::store::Store;
use serde_json::{json, Value};

use common::{assert_stage, config, config_for, first_difference, goldens, Stores, NOW};

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/refine_vectors.json")).unwrap()
}

fn strings(v: &Value) -> Vec<String> {
    serde_json::from_value(v.clone()).unwrap()
}

#[test]
fn refined_order_and_scores_match_the_recorded_answers() {
    for variant in common::VARIANTS {
        let config = config_for(variant);
        let stores = Stores::for_variant(variant, &config);
        let mut checked = 0;
        for golden in goldens(variant) {
            if !golden.stages.contains_key("refined") {
                continue;
            }
            let reader = stores.get(&golden.store).reader().unwrap();
            let request = golden.retrieval(&config);
            let mut found = retrieve(&reader, &request.borrow(), &config, NOW, None).unwrap();
            let documents = refine(
                &reader,
                golden.query(),
                found.documents,
                &mut found.scores,
                request.max_genes,
                &config,
            )
            .unwrap();
            let refined: Vec<Value> = documents
                .iter()
                .map(|d| json!([d.gene_id, found.scores.get(&d.gene_id).unwrap_or(&0.0)]))
                .collect();
            assert_stage(&golden, "refined", Some(&json!(refined)));
            checked += 1;
        }
        assert!(checked >= 25, "{variant}: {checked}");
    }
}

#[test]
fn walk_matches_python() {
    let store = Store::open(&common::fixture("store"), &config()).unwrap();
    let reader = store.reader().unwrap();
    let vectors = vectors();
    let rows = vectors["walks"].as_array().unwrap();
    assert!(rows.len() >= 30);
    for row in rows {
        let mut boosts: Vec<_> = walk_boosts(&reader, &strings(&row[0]))
            .unwrap()
            .into_iter()
            .collect();
        boosts.sort_by(|a, b| a.0.cmp(&b.0));
        let difference = first_difference(&row[1], &json!(boosts), "");
        assert!(difference.is_none(), "{}: {difference:?}", row[0]);
    }
}

#[test]
fn spectrum_has_its_own_keywords_and_bins() {
    let vectors = vectors();
    for row in vectors["keywords"].as_array().unwrap() {
        let mut want = strings(&row[1]);
        want.extend(strings(&row[2]));
        assert_eq!(
            spectrum_keywords(row[0].as_str().unwrap()),
            want,
            "{}",
            row[0]
        );
    }
    for row in vectors["bins"].as_array().unwrap() {
        let bin = spectrum_bin(row[0].as_str().unwrap());
        assert_eq!(bin as u64, row[1].as_u64().unwrap(), "{}", row[0]);
    }
}

/// Refines what a real question retrieved, cut to `keep` documents first.
fn refined(config: &Config, keep: usize, max: usize) -> (Vec<String>, Vec<String>, bool) {
    let store = Store::open(&common::fixture("store"), config).unwrap();
    let reader = store.reader().unwrap();
    let all = goldens("fts");
    let golden = all
        .iter()
        .find(|g| {
            g.stages
                .get("retrieved")
                .is_some_and(|r| r.as_array().unwrap().len() > 14)
        })
        .unwrap();
    let request = golden.retrieval(config);
    let mut found = retrieve(&reader, &request.borrow(), config, NOW, None).unwrap();
    found.documents.truncate(keep);
    let ids = |d: &[cymatix_core::document::Document]| -> Vec<String> {
        d.iter().map(|d| d.gene_id.clone()).collect()
    };
    let before = (ids(&found.documents), found.scores.clone());
    let after = refine(
        &reader,
        golden.query(),
        found.documents,
        &mut found.scores,
        max,
        config,
    )
    .unwrap();
    (before.0, ids(&after), before.1 == found.scores)
}

#[test]
fn blend_off_only_truncates() {
    let mut config = config();
    config.retrieval.blend_mode = "off".into();
    let (before, after, same_scores) = refined(&config, 14, 12);
    assert_eq!(after, before[..12]);
    assert!(same_scores);
}

#[test]
fn two_candidates_skip_the_walk() {
    let mut config = config();
    config.cymatics.enabled = false;
    let (before, after, same_scores) = refined(&config, 2, 12);
    assert_eq!(after, before);
    assert!(
        same_scores,
        "with the spectrum off, only the walk could change them"
    );
    let (_, _, same_scores) = refined(&config, 3, 12);
    assert!(!same_scores, "three candidates do walk");
}
