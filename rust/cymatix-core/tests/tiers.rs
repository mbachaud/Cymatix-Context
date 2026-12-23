//! The search tiers find what Python's find, with and without the sidecars.

mod common;

use cymatix_core::config::Config;
use cymatix_core::dump::StageDump;
use cymatix_core::signals;
use cymatix_core::store::Store;
use cymatix_core::tiers::{party_scope, run_tiers, Pool, QueryTerms};
use rusqlite::Connection;
use serde_json::{Map, Value};

use common::{assert_stage, config, config_for, goldens, stages_of, Golden, Stores, TempDir};

const TIERS: [&str; 5] = [
    "tier.filename_anchor",
    "tier.tag_exact",
    "tier.tag_prefix",
    "tier.fts5",
    "tier.lex_anchor",
];

/// Runs the tiers for a plain query, as `/context` would.
fn search(store: &Store, config: &Config, query: &str) -> (Option<Pool>, Map<String, Value>) {
    let (domains, entities) = signals::extract(query);
    let terms = QueryTerms::new(Some(query), &domains, &entities, 12, config);
    let mut dump = StageDump::new(None);
    let reader = store.reader().unwrap();
    let scope = party_scope(&reader, None).unwrap();
    let pool = run_tiers(&reader, &terms, config, &scope, Some(&mut dump)).unwrap();
    (pool, stages_of(&dump))
}

fn ids(stages: &Map<String, Value>, stage: &str) -> Vec<String> {
    let pairs = stages[stage].as_array().unwrap();
    pairs
        .iter()
        .map(|p| p[0].as_str().unwrap().to_string())
        .collect()
}

fn check(golden: &Golden, stores: &Stores, config: &Config) {
    let query = golden.query();
    let (terms, party) = golden.search(config);
    let store = stores.get(&golden.store);
    let reader = store.reader().unwrap();
    let mut dump = StageDump::new(None);
    let scope = party_scope(&reader, party.as_deref()).unwrap();
    let pool = run_tiers(&reader, &terms, config, &scope, Some(&mut dump)).unwrap();
    let stages = stages_of(&dump);
    for tier in TIERS {
        assert_stage(golden, tier, stages.get(tier));
    }
    let found = golden.stages.contains_key("tier.lex_anchor");
    assert_eq!(pool.is_some(), found, "{} {query:?}", golden.id);
}

#[test]
fn every_tier_matches_the_recorded_answers() {
    for variant in common::VARIANTS {
        let config = config_for(variant);
        let stores = Stores::for_variant(variant, &config);
        let mut checked = 0;
        for golden in goldens(variant) {
            if golden.stages.contains_key("tier.tag_exact") {
                check(&golden, &stores, &config);
                checked += 1;
            }
        }
        assert!(checked >= 35, "{variant}: {checked}");
    }
}

#[test]
fn sidecars_are_used_and_only_full_text_scores_change() {
    let config = config();
    let (plain, indexed) = (
        Stores::for_variant("fts", &config),
        Stores::for_variant("tantivy", &config),
    );
    let query = "cache eviction policy";
    let (_, a) = search(plain.get("store"), &config, query);
    let (_, b) = search(indexed.get("store"), &config, query);
    assert_eq!(a["tier.tag_exact"], b["tier.tag_exact"]);
    assert_eq!(a["tier.tag_prefix"], b["tier.tag_prefix"]);
    assert_eq!(a["tier.lex_anchor"], b["tier.lex_anchor"]);
    assert_ne!(a["tier.fts5"], b["tier.fts5"]);

    let used = |stores: &Stores| {
        let reader = stores.get("store").reader().unwrap();
        cymatix_core::sidecars::status(&reader, &config).unwrap()
    };
    assert_eq!(used(&plain), (false, false));
    assert_eq!(used(&indexed), (true, true));
}

#[test]
fn sidecars_can_be_switched_off() {
    let off = Config::parse(None, &|name| {
        ["CYMATIX_TANTIVY", "CYMATIX_TAGIDX"]
            .contains(&name)
            .then(|| "off".into())
    })
    .unwrap()
    .0;
    let stores = Stores::for_variant("tantivy", &off);
    let reader = stores.get("store").reader().unwrap();
    let used = cymatix_core::sidecars::status(&reader, &off).unwrap();
    assert_eq!(used, (false, false));
}

/// The sidecars do not hold a later write, and answers must.
#[test]
fn a_write_after_the_build_is_seen() {
    let config = config();
    let dir = TempDir::new("stale");
    let path = dir.copy_fixture("store");
    common::build_sidecars(&path);
    let store = Store::open(&path, &config).unwrap();
    let query = "cache eviction policy";
    let (_, before) = search(&store, &config, query);
    let gone = ids(&before, "tier.fts5")[0].clone();

    let writer = Connection::open(&path).unwrap();
    writer
        .execute_batch(&format!(
            "INSERT INTO genes (gene_id, content, complement, chromatin, source_id)
               VALUES ('added', 'cache eviction policy cache eviction policy', '', 0, 'x/added.md');
             INSERT INTO promoter_index (gene_id, tag_type, tag_value) VALUES ('added', 'domain', 'eviction');
             INSERT INTO genes_fts (rowid, gene_id, content, complement)
               SELECT rowid, gene_id, content, complement FROM genes_fts_source WHERE gene_id = 'added';
             INSERT INTO genes_fts (genes_fts, rowid, gene_id, content, complement)
               SELECT 'delete', rowid, gene_id, content, complement FROM genes_fts_source WHERE gene_id = '{gone}';
             DELETE FROM promoter_index WHERE gene_id = '{gone}';
             DELETE FROM genes WHERE gene_id = '{gone}';"
        ))
        .unwrap();
    drop(writer);

    let (_, after) = search(&store, &config, query);
    for tier in ["tier.tag_exact", "tier.tag_prefix", "tier.fts5"] {
        let found = ids(&after, tier);
        assert!(found.contains(&"added".to_string()), "{tier}");
        assert!(!found.contains(&gone), "{tier}");
    }
    let tags = |s: &Map<String, Value>| (s["tier.tag_exact"].clone(), s["tier.tag_prefix"].clone());
    let bare = dir.path("bare.db");
    std::fs::copy(&path, &bare).unwrap();
    let (_, plain) = search(&Store::open(&bare, &config).unwrap(), &config, query);
    assert_eq!(
        tags(&after),
        tags(&plain),
        "the tag tiers must equal a search without sidecars"
    );

    // Without the change log nobody knows what is missing: SQLite answers.
    let writer = Connection::open(&path).unwrap();
    writer
        .execute_batch("DELETE FROM sidecar_delta_state")
        .unwrap();
    drop(writer);
    let (_, unlogged) = search(&store, &config, query);
    let reader = store.reader().unwrap();
    assert!(!cymatix_core::sidecars::status(&reader, &config).unwrap().1);
    assert!(ids(&unlogged, "tier.fts5").contains(&"added".to_string()));
    assert!(!ids(&unlogged, "tier.fts5").contains(&gone));
}

/// A quote breaks the full-text query in Python too: that tier is left out,
/// and the others still answer.
#[test]
fn term_with_quote_is_safe() {
    let config = config();
    let store = Store::open(&common::fixture("store"), &config).unwrap();
    let reader = store.reader().unwrap();
    let domains = ["cache".to_string(), "5\" pipe".to_string()];
    let terms = QueryTerms::new(None, &domains, &[], 8, &config);
    let mut dump = StageDump::new(None);
    let scope = party_scope(&reader, None).unwrap();
    let pool = run_tiers(&reader, &terms, &config, &scope, Some(&mut dump)).unwrap();
    assert!(pool.is_some());
    let stages = stages_of(&dump);
    assert!(!stages.contains_key("tier.fts5"));
    assert!(!ids(&stages, "tier.tag_exact").is_empty());
}

#[test]
fn a_store_without_the_newer_tables_answers() {
    let config = config();
    let dir = TempDir::new("older-tiers");
    let path = dir.copy_fixture("store");
    Connection::open(&path)
        .unwrap()
        .execute_batch(
            "DROP TABLE filename_index; DROP TABLE gene_attribution;
             DROP TRIGGER trg_tag_gen_genes_ins; DROP TABLE sidecar_delta_state;",
        )
        .unwrap();
    let store = Store::open(&path, &config).unwrap();
    let (pool, stages) = search(&store, &config, "cache eviction policy");
    assert!(pool.is_some());
    assert!(ids(&stages, "tier.filename_anchor").is_empty());
    let reader = store.reader().unwrap();
    let scope = party_scope(&reader, Some("anyone")).unwrap();
    assert!(scope.party.is_none() && !scope.filters);
}

#[test]
fn many_terms_stay_within_sqlites_limits() {
    let config = config();
    let store = Store::open(&common::fixture("store"), &config).unwrap();
    let words: Vec<String> = (0..1200).map(|i| format!("word{i:04}")).collect();
    let query = format!("cache {}", words.join(" "));
    let (pool, stages) = search(&store, &config, &query);
    assert!(pool.is_some());
    assert!(!ids(&stages, "tier.tag_prefix").is_empty());
}
