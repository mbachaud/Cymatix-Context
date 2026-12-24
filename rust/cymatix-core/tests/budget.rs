//! How many documents an answer gets.

mod common;

use cymatix_core::budget::{apply_budget, Budgeted, Kept};
use cymatix_core::config::Config;
use cymatix_core::document::Document;
use cymatix_core::refine::refine;
use cymatix_core::retrieve::retrieve;
use cymatix_core::signals::{classify, Classified};
use indexmap::IndexMap;
use serde_json::{json, Value};

use common::{assert_stage, config, config_for, first_difference, goldens, Stores, NOW};

fn document(id: &str, chars: usize, links: Vec<String>) -> Document {
    Document {
        gene_id: id.into(),
        content: "é".repeat(chars),
        co_activated_with: links,
        ..Document::default()
    }
}

/// `count` documents whose scores fall slowly from 1.
fn even(count: usize) -> (Vec<Document>, IndexMap<String, f64>) {
    let ids: Vec<String> = (0..count).map(|i| format!("g{i:02}")).collect();
    let scores = ids
        .iter()
        .zip(0..)
        .map(|(id, i)| (id.clone(), 1.0 - 0.02 * i as f64));
    let documents = ids.iter().map(|id| document(id, 100, vec![])).collect();
    (documents, scores.collect())
}

fn class(cls: &'static str, cap: Option<usize>) -> Classified {
    Classified {
        cls,
        cap,
        decoder: None,
        signals: vec![],
    }
}

fn kept(result: Budgeted) -> Kept {
    match result {
        Budgeted::Keep(kept) => kept,
        Budgeted::Abstain { top_score, ratio } => panic!("abstained: {top_score}, {ratio}"),
    }
}

#[test]
fn budget_matches_the_recorded_answers() {
    let mut tiers: Vec<String> = Vec::new();
    for variant in common::VARIANTS {
        let config = config_for(variant);
        let stores = Stores::for_variant(variant, &config);
        for golden in goldens(variant) {
            if !golden.stages.contains_key("budget") {
                continue;
            }
            let reader = stores.get(&golden.store).reader().unwrap();
            let request = golden.retrieval(&config);
            let query = golden.query();
            let mut found = retrieve(&reader, &request.borrow(), &config, NOW, None).unwrap();
            let documents = refine(
                &reader,
                query,
                found.documents,
                &mut found.scores,
                request.max_genes,
                &config,
            )
            .unwrap();
            let caller = golden
                .request
                .get("caller_model_class")
                .and_then(Value::as_str);
            let actual = match apply_budget(
                documents,
                &found.scores,
                Some(&classify(query)),
                caller.unwrap_or("generic"),
                &config,
            ) {
                Budgeted::Abstain { .. } => {
                    json!({"tier": "abstain", "abstain": true, "gene_ids": []})
                }
                Budgeted::Keep(kept) => {
                    let ids: Vec<_> = kept.documents.iter().map(|d| &d.gene_id).collect();
                    json!({"tier": kept.tier, "abstain": false, "gene_ids": ids})
                }
            };
            tiers.push(actual["tier"].as_str().unwrap().into());
            assert_stage(&golden, "budget", Some(&actual));
        }
    }
    for tier in ["abstain", "tight", "focused", "broad"] {
        assert!(tiers.iter().filter(|t| *t == tier).count() >= 5, "{tier}");
    }
}

#[test]
fn tiers_match_python_on_made_up_lists() {
    let rows: Vec<Value> = serde_json::from_str(include_str!("data/budget_vectors.json")).unwrap();
    for (i, row) in rows.iter().enumerate() {
        let knobs = &row["knobs"];
        let number = |key: &str| knobs[key].as_f64().unwrap();
        let mut config = Config::default();
        let b = &mut config.budget;
        b.abstain_enabled = knobs["abstain_enabled"].as_bool().unwrap();
        b.tier_tight_ratio = number("tight_ratio");
        b.tier_focused_ratio = number("focused_ratio");
        b.tier_hard_floor_frac = number("hard_floor_frac");
        b.tier_lagrange_frac = number("lagrange_frac");
        b.min_delivered_docs = number("min_seats") as i64;
        b.tier_tight_chars = number("tight_chars") as i64;
        b.tier_focused_chars = number("focused_chars") as i64;
        config.abstain.ratio_threshold_rrf_norm = number("abstain_ratio_threshold_rrf_norm");
        let documents = row["docs"].as_array().unwrap().iter().map(|d| {
            let links = serde_json::from_value(d["links"].clone()).unwrap();
            let chars = d["chars"].as_u64().unwrap() as usize;
            document(d["id"].as_str().unwrap(), chars, links)
        });
        let scores = serde_json::from_value(row["scores"].clone()).unwrap();
        let got = match apply_budget(documents.collect(), &scores, None, "generic", &config) {
            Budgeted::Abstain { top_score, ratio } => {
                json!({"abstain": true, "top": top_score, "ratio": ratio})
            }
            Budgeted::Keep(kept) => {
                let ids: Vec<_> = kept.documents.iter().map(|d| &d.gene_id).collect();
                json!({"abstain": false, "tier": kept.tier, "tokens": kept.tokens_est, "ids": ids})
            }
        };
        let difference = first_difference(&row["want"], &got, "");
        assert!(difference.is_none(), "case {i} {knobs}: {difference:?}");
    }
}

#[test]
fn seat_floor_lifts_the_class_cap() {
    let mut config = config();
    config.budget.abstain_enabled = false;
    let run = |config: &Config| {
        let (documents, scores) = even(20);
        kept(apply_budget(
            documents,
            &scores,
            Some(&class("factual", Some(5))),
            "generic",
            config,
        ))
    };
    let result = run(&config);
    assert_eq!(result.documents.len(), 12);
    assert_eq!((result.pool_size, result.applied_cap), (20, Some(12)));
    config.budget.min_delivered_docs = 0;
    assert_eq!(run(&config).documents.len(), 5);
    // As characters: 5 seats of 200 characters hold ten documents of 100.
    config.budget.classifier_cap_ref_chars = 200;
    assert_eq!(run(&config).documents.len(), 10);
}

#[test]
fn the_calling_model_limits_too() {
    let mut config = config();
    config.budget.abstain_enabled = false;
    let run = |class: &Classified, caller: &str| {
        let (documents, scores) = even(20);
        let result = kept(apply_budget(
            documents,
            &scores,
            Some(class),
            caller,
            &config,
        ));
        (result.documents.len(), result.applied_cap)
    };
    let (factual, default) = (class("factual", Some(5)), class("default", None));
    assert_eq!(run(&factual, "small_moe"), (4, Some(4)));
    assert_eq!(run(&default, "small_moe"), (4, Some(4)));
    assert_eq!(run(&default, "frontier"), (12, Some(12)));
    assert_eq!(run(&factual, "frontier"), (12, Some(12)));
    assert_eq!(run(&default, "generic"), (20, None));
}

#[test]
fn abstaining_can_be_switched_off_from_outside() {
    let equal = || {
        let (documents, mut scores) = even(8);
        scores.values_mut().for_each(|s| *s = 0.5);
        (documents, scores)
    };
    let run = |config: &Config| {
        let (documents, scores) = equal();
        let result = apply_budget(documents, &scores, None, "generic", config);
        matches!(result, Budgeted::Abstain { .. })
    };
    assert!(run(&config()));
    let env = |name: &str| (name == "CYMATIX_ABSTAIN_DISABLE").then(|| "1".to_string());
    assert!(!run(&Config::parse(None, &env).unwrap().0));
}
