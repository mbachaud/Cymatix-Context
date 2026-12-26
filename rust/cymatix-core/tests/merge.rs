//! A question asked together with rephrasings of it: one search each, merged
//! by rank.

mod common;

use std::collections::HashMap;

use cymatix_core::config::Config;
use cymatix_core::dump::StageDump;
use cymatix_core::know::MtimeCache;
use cymatix_core::merge::by_rank;
use cymatix_core::packet::{build_packet, PacketRequest};
use cymatix_core::retrieve::{retrieve, RetrieveRequest};
use cymatix_core::signals;
use cymatix_core::store::{Reader, Store};
use cymatix_core::tiers::Links;
use cymatix_core::window::{build_window, Window, WindowRequest};
use rusqlite::Connection;
use serde_json::{json, Map, Value};

use common::{config, stages_of, Stores, TempDir, NOW};

const QUERY: &str = "how does the cache eviction policy work";
const OTHERS: [&str; 3] = [
    "least recently used entries are removed from the store",
    "session token expiry auth middleware",
    "The database connection pool closes idle connections.",
];

fn texts(texts: &[&str]) -> Vec<String> {
    texts.iter().map(|t| t.to_string()).collect()
}

fn ask(
    reader: &Reader<'_>,
    query: &str,
    rephrasings: &[String],
    party: Option<&str>,
    config: &Config,
) -> (Window, Map<String, Value>) {
    let request = WindowRequest {
        query,
        rephrasings,
        party,
        caller_class: "generic",
        ..WindowRequest::default()
    };
    let mut dump = StageDump::new(None);
    let window = build_window(reader, &request, config, NOW, Some(&mut dump)).unwrap();
    (window, stages_of(&dump))
}

/// What one search puts in which order: its reranked head, then the rest by
/// score.
fn order_of(reader: &Reader<'_>, query: &str, config: &Config) -> Vec<String> {
    let (domains, entities) = signals::extract(query);
    let class = signals::classify(query).cls;
    let request = RetrieveRequest {
        query: Some(query),
        domains: &domains,
        entities: &entities,
        max_genes: config.budget.max_genes_per_turn as usize,
        party: None,
        combinator: config
            .retrieval
            .rerank_combinator_by_class
            .get(class)
            .map(String::as_str),
        rerank: None,
        links: Links::Direct,
    };
    let mut dump = StageDump::new(None);
    retrieve(reader, &request, config, NOW, Some(&mut dump)).unwrap();
    let stages = stages_of(&dump);
    let mut order: Vec<String> = serde_json::from_value(stages["ranked"].clone()).unwrap();
    for pair in stages["combined"].as_array().unwrap() {
        let id = pair[0].as_str().unwrap();
        if !order.iter().any(|seen| seen == id) {
            order.push(id.into());
        }
    }
    order
}

#[test]
fn places_in_every_list_add_up() {
    let lists = [texts(&["a", "b", "c"]), texts(&["b", "d"]), texts(&["d"])];
    let merged = by_rank(&lists);
    let ids: Vec<&str> = merged.iter().map(|(id, _)| id.as_str()).collect();
    assert_eq!(ids, ["b", "d", "a", "c"]);
    assert_eq!(merged[0].1, 1.0 / 6.0 + 1.0 / 5.0);
    // Equal scores go by id, and only the first hundred of a list count.
    let ids = |list: Vec<(String, f64)>| list.into_iter().map(|(id, _)| id).collect::<Vec<_>>();
    assert_eq!(ids(by_rank(&[texts(&["z"]), texts(&["y"])])), ["y", "z"]);
    let long: Vec<String> = (0..150).map(|i| format!("{i:03}")).collect();
    assert_eq!(by_rank(&[long]).len(), 100);
}

#[test]
fn the_merge_is_that_of_separate_searches() {
    for variant in ["fts", "tantivy"] {
        let shipped = config();
        let stores = Stores::for_variant(variant, &shipped);
        let reader = stores.get("store").reader().unwrap();
        let mut deep = shipped.clone();
        deep.retrieval.bm25_shortlist_size = 200;
        // Rephrasings are searched for in the text alone.
        let mut text_only = deep.clone();
        text_only.retrieval.filename_anchor_enabled = false;
        text_only.retrieval.tag_exact_weight = 0.0;
        text_only.retrieval.tag_prefix_weight = 0.0;
        text_only.retrieval.lex_anchor_weight = 0.0;
        text_only.retrieval.fts5_candidate_depth = 200;
        let mut score: HashMap<String, f64> = HashMap::new();
        for text in [QUERY].iter().chain(&OTHERS) {
            let config = if *text == QUERY { &deep } else { &text_only };
            for (at, id) in order_of(&reader, text, config).iter().take(100).enumerate() {
                *score.entry(id.clone()).or_insert(0.0) += 1.0 / (5 + at) as f64;
            }
        }
        let mut want: Vec<_> = score.into_iter().collect();
        want.sort_by(|a, b| b.1.total_cmp(&a.1).then_with(|| a.0.cmp(&b.0)));

        let (window, stages) = ask(&reader, QUERY, &texts(&OTHERS), None, &shipped);
        let difference = common::first_difference(&json!(want), &stages["merged"], "");
        assert!(difference.is_none(), "{variant}: {difference:?}");
        assert!(!window.gene_ids.is_empty());
        let first: Vec<&String> = want.iter().take(24).map(|(id, _)| id).collect();
        let late = window.gene_ids.iter().filter(|id| !first.contains(id));
        assert_eq!(late.count(), 0, "{variant}");
    }
}

/// Two yearly reports of one company, which say the same in the same words.
#[test]
fn a_question_that_names_a_filing_looks_inside_it() {
    let shipped = config();
    let mut looks = shipped.clone();
    looks.retrieval.filing_search_enabled = true;
    let dir = TempDir::new("filings");
    let path = dir.copy_fixture("store-parties");
    let mut sql = String::from(
        "INSERT OR IGNORE INTO parties (party_id, display_name, created_at) VALUES ('party-b', 'b', 0);",
    );
    for year in 2010..2024 {
        for page in 0..3 {
            let text = [
                "zzgizmo sales outlook",
                "zzgizmo sales by region",
                "zzgizmo board",
            ][page];
            sql += &format!(
                "INSERT INTO genes (gene_id, source_id, content, chromatin)
                   VALUES ('g{year}{page}', '/f/ZZGIZMO_{year}_10K/page_{page}.txt', '{text}', 0);"
            );
        }
    }
    sql += "INSERT INTO gene_attribution (gene_id, party_id, authored_at) VALUES ('g20120', 'party-b', 0);";
    Connection::open(&path)
        .unwrap()
        .execute_batch(&sql)
        .unwrap();
    let store = Store::open(&path, &shipped).unwrap();
    let reader = store.reader().unwrap();
    let first = |query: &str, rephrasings: &[String], party, config: &Config| {
        ask(&reader, query, rephrasings, Some(party), config)
            .0
            .gene_ids[0]
            .clone()
    };
    let query = "zzgizmo sales outlook for FY2012";
    assert_eq!(first(query, &[], "party-b", &looks), "g20120");
    assert_eq!(
        first(query, &texts(&["zzgizmo sales"]), "party-b", &looks),
        "g20120"
    );
    // Not to somebody who may not see it: the next best of the same report.
    assert_eq!(first(query, &[], "stranger", &looks), "g20121");
    // No name or no year: the answer is the usual one.
    for query in ["zzgizmo sales outlook", "sales outlook in 2012", QUERY] {
        let (usual, stages) = ask(&reader, query, &[], None, &shipped);
        let (window, with) = ask(&reader, query, &[], None, &looks);
        assert_eq!((window.text, with), (usual.text, stages), "{query}");
    }
}

/// A report that comes later is found as well.
#[test]
fn folders_are_read_again_when_the_store_changes() {
    let mut config = config();
    config.retrieval.filing_search_enabled = true;
    let dir = TempDir::new("new-filings");
    let path = dir.copy_fixture("store");
    let store = Store::open(&path, &config).unwrap();
    let query = "zzgizmo sales in 2012";
    let ids = || {
        let reader = store.reader().unwrap();
        ask(&reader, query, &[], None, &config).0.gene_ids
    };
    assert!(!ids().contains(&"late".to_string()));
    Connection::open(&path)
        .unwrap()
        .execute(
            "INSERT INTO genes (gene_id, source_id, content, chromatin)
               VALUES ('late', '/f/ZZGIZMO_2012/a.txt', 'sales', 0)",
            [],
        )
        .unwrap();
    assert!(ids().contains(&"late".to_string()));
}

/// A packet otherwise searches for a few keywords only, which is not what a
/// rephrasing was written for.
#[test]
fn a_packet_searches_rephrasings_as_an_answer_does() {
    let config = config();
    let stores = Stores::for_variant("fts", &config);
    let reader = stores.get("store").reader().unwrap();
    let rephrasings = texts(&OTHERS);
    let (_, stages) = ask(&reader, QUERY, &rephrasings, None, &config);
    let request = PacketRequest {
        query: QUERY,
        rephrasings: &rephrasings,
        party: None,
        task: "explain",
        max_genes: 12,
        raw: false,
        max_item_chars: None,
    };
    let mut dump = StageDump::new(None);
    let cache = MtimeCache::default();
    build_packet(&reader, &request, &config, NOW, &cache, Some(&mut dump)).unwrap();
    let difference = common::first_difference(&stages["merged"], &stages_of(&dump)["merged"], "");
    assert!(difference.is_none(), "{difference:?}");
}

#[test]
fn nothing_changes_without_rephrasings() {
    let config = config();
    let stores = Stores::for_variant("fts", &config);
    let reader = stores.get("store").reader().unwrap();
    let (plain, stages) = ask(&reader, QUERY, &[], None, &config);
    assert!(!stages.contains_key("merged"));
    // Empty ones, and the question again, say nothing new.
    for same in [texts(&["", "  "]), texts(&[QUERY])] {
        let (window, with) = ask(&reader, QUERY, &same, None, &config);
        assert_eq!(window.text, plain.text);
        assert_eq!(with, stages);
    }
}

#[test]
fn a_rephrasing_finds_what_the_question_does_not() {
    let config = config();
    let dir = TempDir::new("rephrased");
    let path = dir.copy_fixture("store-parties");
    Connection::open(&path)
        .unwrap()
        .execute_batch(
            "INSERT INTO genes (gene_id, content, chromatin) VALUES
               ('free', 'zzgizmo assembly notes', 0), ('theirs', 'zzgizmo secret notes', 0);
             INSERT INTO promoter_index (gene_id, tag_type, tag_value)
               VALUES ('free', 'domain', 'zzgizmo'), ('theirs', 'domain', 'zzgizmo');
             INSERT OR IGNORE INTO parties (party_id, display_name, created_at) VALUES ('party-b', 'b', 0);
             INSERT INTO gene_attribution (gene_id, party_id, authored_at) VALUES ('theirs', 'party-b', 0);",
        )
        .unwrap();
    let store = Store::open(&path, &config).unwrap();
    let reader = store.reader().unwrap();
    let found = |rephrasings: &[String], party| {
        let (window, _) = ask(&reader, QUERY, rephrasings, Some(party), &config);
        let has = |id: &str| window.gene_ids.iter().any(|g| g == id);
        (has("free"), has("theirs"))
    };
    let gizmo = texts(&["zzgizmo"]);
    assert_eq!(found(&[], "stranger"), (false, false));
    assert_eq!(found(&gizmo, "stranger"), (true, false));
    assert_eq!(found(&gizmo, "party-b"), (true, true));
    // Also when the question alone finds nothing at all.
    let (window, _) = ask(&reader, "?", &gizmo, Some("stranger"), &config);
    assert!(window.gene_ids.contains(&"free".to_string()));
}
