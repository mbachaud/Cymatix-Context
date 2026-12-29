//! The search tiers find what Python's find, with and without the sidecars.

mod common;

use cymatix_core::config::Config;
use cymatix_core::dump::StageDump;
use cymatix_core::retrieve::retrieve;
use cymatix_core::signals;
use cymatix_core::store::Store;
use cymatix_core::tiers::{party_scope, run_tiers, Pool, QueryTerms};
use rusqlite::Connection;
use serde_json::{Map, Value};

use common::{assert_stage, config, config_for, goldens, stages_of, Golden, Stores, TempDir, NOW};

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

/// On a large store most documents share a tag with the query, and only the
/// shortlist can be ranked. The rest is counted but not copied, and that must
/// not show.
#[test]
fn a_large_pool_is_not_copied_and_answers_the_same() {
    large_pool("large", "", None, &[]);
}

/// The asker's own documents get a boost. Those of the shortlist and those
/// that come back as links show it; nobody else's has to be looked up.
#[test]
fn a_large_pool_is_not_copied_for_a_party_with_documents() {
    let owners = "INSERT OR REPLACE INTO gene_attribution (gene_id, party_id, authored_at)
                    SELECT id, 'alice', 0 FROM many WHERE i % 2 = 1;
                  INSERT OR REPLACE INTO gene_attribution (gene_id, party_id, authored_at)
                    SELECT gene_id, 'alice', 0 FROM genes WHERE gene_id NOT LIKE 'linked%' AND rowid % 2 = 0;";
    large_pool("large-own", owners, Some("alice"), &[]);
}

/// With another party in the store the shorter way is still taken, and
/// still nothing of theirs is found.
#[test]
fn a_large_pool_is_not_copied_and_hides_what_others_own() {
    let owners = "INSERT OR REPLACE INTO gene_attribution (gene_id, party_id, authored_at)
                    SELECT id, 'alice', 0 FROM many WHERE i % 4 = 1;
                  INSERT OR REPLACE INTO gene_attribution (gene_id, party_id, authored_at)
                    SELECT id, 'bob', 0 FROM many WHERE i % 4 = 2 OR i < 9;
                  INSERT OR REPLACE INTO gene_attribution (gene_id, party_id, authored_at)
                    SELECT gene_id, 'bob', 0 FROM genes WHERE gene_id NOT LIKE 'linked%' AND rowid % 3 = 0;
                  INSERT OR REPLACE INTO gene_attribution (gene_id, party_id, authored_at)
                    SELECT gene_id, 'alice', 0 FROM genes WHERE gene_id NOT LIKE 'linked%' AND rowid % 3 = 1;";
    large_pool("large-others", owners, Some("alice"), &["bob"]);
    large_pool("large-others-b", owners, Some("bob"), &["alice"]);
}

/// `owners` says who owns what, `party` asks, and nothing the parties of
/// `hidden` own may be found.
fn large_pool(name: &str, owners: &str, party: Option<&str>, hidden: &[&str]) {
    // A party that may not see a quarter of them still has a large pool.
    const MANY: usize = 24_000;
    let mut config = config();
    // Leaves room in the answer for linked documents.
    config.retrieval.bm25_shortlist_size = 10;
    let dir = TempDir::new(name);
    let path = dir.copy_fixture("store");
    let queries = [
        "cache eviction policy",
        "winonly.md cache eviction",
        "how does the cache handle a login token session",
    ];
    let request = |query: &str| common::Retrieval {
        query: Some(query.to_string()),
        domains: cymatix_core::signals::extract(query).0,
        entities: cymatix_core::signals::extract(query).1,
        max_genes: 12,
        party: party.map(str::to_string),
        combinator: Some("eps_band".into()),
    };
    let first = {
        let store = Store::open(&path, &config).unwrap();
        let reader = store.reader().unwrap();
        let found = retrieve(&reader, &request(queries[0]).borrow(), &config, NOW, None);
        found.unwrap().ranked[0].clone()
    };
    // `linked00007` is outside the shortlist and comes back as a link.
    Connection::open(&path)
        .unwrap()
        .execute_batch(&format!(
            "BEGIN;
             CREATE TEMP TABLE many AS WITH RECURSIVE n(i) AS
               (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {MANY})
               SELECT i, printf('linked%05d', i) AS id FROM n;
             INSERT INTO genes (gene_id, content, complement, chromatin, source_id)
               SELECT id, 'nothing of note', '', i % 50 = 0, 'cache/' || id || '.md' FROM many;
             INSERT INTO promoter_index SELECT id, 'domain', 'cache' FROM many;
             INSERT INTO promoter_index SELECT id, 'entity', 'evictions' FROM many WHERE i % 3 = 0;
             INSERT INTO promoter_index SELECT id, 'entity', 'eviction' FROM many WHERE i < 9;
             UPDATE genes SET chromatin = 2 WHERE gene_id IN ('linked00003', 'linked00011');
             UPDATE genes SET epigenetics = '{{\"co_activated_with\": [\"linked00007\"]}}'
               WHERE gene_id = '{first}';
             INSERT OR IGNORE INTO parties (party_id, display_name, created_at)
               VALUES ('alice', 'Alice', 0), ('bob', 'Bob', 0);
             {owners}
             COMMIT;"
        ))
        .unwrap();

    let owned_by = |party: &str| -> std::collections::HashSet<String> {
        let db = Connection::open(&path).unwrap();
        let mut rows = db
            .prepare("SELECT gene_id FROM gene_attribution WHERE party_id = ?")
            .unwrap();
        let ids = rows.query_map([party], |r| r.get(0)).unwrap();
        ids.map(Result::unwrap).collect()
    };
    let own = party.map(owned_by).unwrap_or_default();
    let theirs: std::collections::HashSet<String> =
        hidden.iter().flat_map(|p| owned_by(p)).collect();
    assert_eq!(theirs.is_empty(), hidden.is_empty());

    let (mut linked, mut boosted) = (0, 0);
    for with_sidecars in [false, true] {
        if with_sidecars {
            common::build_sidecars(&path);
        }
        let store = Store::open(&path, &config).unwrap();
        let reader = store.reader().unwrap();
        assert_eq!(
            cymatix_core::sidecars::status(&reader, &config).unwrap(),
            (with_sidecars, with_sidecars)
        );
        for query in queries {
            let request = request(query);
            let run = |stage: &str| {
                let mut dump = StageDump::new(Some(vec![stage.into()]));
                let dump = Some(&mut dump);
                retrieve(&reader, &request.borrow(), &config, NOW, dump).unwrap()
            };
            // Asking for a whole tier needs every document of the pool.
            let (whole, short) = (run("tier.tag_exact"), run("ranked"));
            let all = if hidden.is_empty() { MANY } else { MANY / 2 };
            assert!(whole.contrib.len() > all, "{}", whole.contrib.len());
            assert!(short.contrib.len() < 400, "{}", short.contrib.len());
            assert_eq!(whole.ranked, short.ranked, "{query}");
            assert_eq!(whole.scores, short.scores);
            let ids = |r: &cymatix_core::retrieve::Retrieved| -> Vec<String> {
                r.documents.iter().map(|d| d.gene_id.clone()).collect()
            };
            assert_eq!(ids(&whole), ids(&short));
            for id in ids(&whole) {
                let tiers = |r: &cymatix_core::retrieve::Retrieved| {
                    let tiers = r.contrib.get(&id).cloned().unwrap_or_default();
                    tiers.into_iter().collect::<Vec<_>>()
                };
                assert_eq!(tiers(&whole), tiers(&short), "{query} {id}");
                let is_boosted = tiers(&short).iter().any(|(tier, _)| *tier == "party_attr");
                assert_eq!(is_boosted, own.contains(&id), "{query} {id}");
                boosted += usize::from(is_boosted);
                linked += usize::from(id == "linked00007");
            }
            for found in [&whole, &short] {
                let seen = found.contrib.keys().chain(found.scores.keys());
                let seen: Vec<_> = seen
                    .chain(&found.ranked)
                    .filter(|id| theirs.contains(*id))
                    .collect();
                assert!(seen.is_empty(), "{query}: {seen:?} belong to {hidden:?}");
                assert!(ids(found).iter().all(|id| !theirs.contains(id)), "{query}");
            }
        }
    }
    // `linked00007` belongs to alice in both stores with owners.
    let asks_for_own = party.is_some_and(|p| owned_by(p).contains("linked00007"));
    if party.is_none() || asks_for_own {
        assert!(linked >= 2, "{linked}");
    }
    assert_eq!(boosted > 0, party.is_some(), "{boosted}");
}

/// A store that nobody changed needs no check of every match, and one scan
/// serves both tag searches. The result has to be that of the checked search.
#[test]
fn an_unchanged_store_is_searched_the_same_without_checks() {
    let config = config();
    let dir = TempDir::new("clean");
    let clean = dir.copy_fixture("store");
    Connection::open(&clean)
        .unwrap()
        .execute_batch(
            "UPDATE genes SET chromatin = 2 WHERE rowid % 9 = 0;
             INSERT INTO promoter_index SELECT gene_id, 'x', 'cach' FROM genes WHERE rowid % 5 = 0;
             INSERT INTO promoter_index SELECT gene_id, 'x', 'cache' FROM genes WHERE rowid % 4 = 0;
             INSERT INTO promoter_index SELECT gene_id, 'x', 'caches' FROM genes WHERE rowid % 3 = 0;",
        )
        .unwrap();
    let checked = dir.path("checked.db");
    std::fs::copy(&clean, &checked).unwrap();
    // Without this counter nobody knows whether the store changed.
    Connection::open(&checked)
        .unwrap()
        .execute_batch("DROP TRIGGER trg_tag_gen_genes_ins")
        .unwrap();
    let open = |path| Store::open(path, &config).unwrap();
    let (clean, checked) = (open(&clean), open(&checked));
    let is_clean =
        |store: &Store| cymatix_core::sidecars::is_unchanged(&store.reader().unwrap()).unwrap();
    assert!(is_clean(&clean) && !is_clean(&checked));
    for query in [
        "cache eviction policy",
        "caching caches and the cach",
        "retry_after token session login",
        "zzzz",
        "port 8080 of the gateway",
    ] {
        let (_, want) = search(&checked, &config, query);
        let (_, got) = search(&clean, &config, query);
        assert_eq!(want, got, "{query}");
    }
}

#[test]
fn a_changed_store_is_checked_until_it_was_looked_at_again() {
    let config = config();
    let dir = TempDir::new("moved");
    let path = dir.copy_fixture("store");
    let store = Store::open(&path, &config).unwrap();
    let query = "cache eviction policy";
    let (_, before) = search(&store, &config, query);
    let gone = ids(&before, "tier.tag_exact")[0].clone();
    // A tag without its document, which only the check can see.
    Connection::open(&path)
        .unwrap()
        .execute_batch(&format!(
            "DELETE FROM genes WHERE gene_id = '{gone}';
             UPDATE genes SET chromatin = 2 WHERE gene_id = '{}';",
            ids(&before, "tier.tag_exact")[1]
        ))
        .unwrap();
    for _ in 0..50 {
        let (_, after) = search(&store, &config, query);
        let found = ids(&after, "tier.tag_exact");
        assert!(!found.contains(&gone));
        assert_eq!(found.len() + 2, ids(&before, "tier.tag_exact").len());
    }

    // Repaired: after a while the check is skipped again.
    Connection::open(&path)
        .unwrap()
        .execute_batch(&format!(
            "DELETE FROM promoter_index WHERE gene_id = '{gone}'"
        ))
        .unwrap();
    let is_clean = || cymatix_core::sidecars::is_unchanged(&store.reader().unwrap()).unwrap();
    let wait = std::time::Instant::now();
    while !is_clean() {
        assert!(wait.elapsed().as_secs() < 20, "never looked at again");
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    let (_, after) = search(&store, &config, query);
    assert!(!ids(&after, "tier.tag_exact").contains(&gone));
}
