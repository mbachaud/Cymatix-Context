//! Fusing, reranking and returning documents: the end of retrieval.

mod common;

use std::collections::HashMap;

use cymatix_core::config::Config;
use cymatix_core::dump::StageDump;
use cymatix_core::rank::{combine, Combine};
use cymatix_core::retrieve::{retrieve, RetrieveRequest, Retrieved};
use cymatix_core::signals;
use cymatix_core::store::{Reader, Store, StoreError};
use cymatix_core::symbols::centrality;
use cymatix_core::tiers::{party_scope, Links};
use indexmap::IndexMap;
use rusqlite::Connection;
use serde_json::{json, Map, Value};

use common::{
    assert_stage, config, config_for, first_difference, goldens, stages_of, Golden, Stores,
    TempDir, NOW,
};

const STAGES: [&str; 14] = [
    "query_terms",
    "fts_terms",
    "title_terms",
    "tier.tag_exact",
    "tier.fts5",
    "tier.lex_anchor",
    "tier.harmonic",
    "add.authority",
    "shortlist",
    "fused",
    "combined",
    "ranked",
    "retrieved",
    "add.party_attr",
];

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/rank_vectors.json")).unwrap()
}

/// Retrieval as the request behind a recorded answer runs it.
fn run(golden: &Golden, reader: &Reader<'_>, config: &Config) -> (Retrieved, Map<String, Value>) {
    let request = golden.retrieval(config);
    let mut dump = StageDump::new(None);
    let found = retrieve(reader, &request.borrow(), config, NOW, Some(&mut dump)).unwrap();
    (found, stages_of(&dump))
}

fn ids(found: &Retrieved) -> Vec<String> {
    found.documents.iter().map(|d| d.gene_id.clone()).collect()
}

#[test]
fn every_stage_of_retrieval_matches_the_recorded_answers() {
    for variant in common::VARIANTS {
        let config = config_for(variant);
        let stores = Stores::for_variant(variant, &config);
        let mut checked = 0;
        for golden in goldens(variant).iter().filter(|g| g.status == 200) {
            let reader = stores.get(&golden.store).reader().unwrap();
            let (found, stages) = run(golden, &reader, &config);
            for stage in STAGES {
                assert_stage(golden, stage, stages.get(stage));
            }
            let retrieved = golden.stages.get("retrieved").cloned();
            assert_eq!(
                json!(ids(&found)),
                retrieved.unwrap_or(json!([])),
                "{}",
                golden.id
            );
            checked += 1;
        }
        assert!(checked >= 35, "{variant}: {checked}");
    }
}

/// The answer's `fired=` list is built from these, so what a document got
/// must match for every delivered one, also in order.
#[test]
fn delivered_documents_carry_every_contribution() {
    let config = config();
    let stores = Stores::for_variant("fts", &config);
    let mut pulled_in = 0;
    for golden in goldens("fts")
        .iter()
        .filter(|g| g.stages.contains_key("retrieved"))
    {
        let reader = stores.get(&golden.store).reader().unwrap();
        let (found, _) = run(golden, &reader, &config);
        let shortlist: Vec<String> =
            serde_json::from_value(golden.stages["shortlist"].clone()).unwrap_or_default();
        for id in ids(&found) {
            let Some(tiers) = found.contrib.get(&id) else {
                continue; // only linked to, never found
            };
            let order: Vec<&str> = tiers.keys().copied().collect();
            let place = |tier| order.iter().position(|t| *t == tier);
            if let (Some(authority), Some(harmonic)) = (place("authority"), place("harmonic")) {
                assert!(authority < harmonic, "{} {id} {order:?}", golden.id);
            }
            pulled_in += (!shortlist.contains(&id)) as i32;
        }
    }
    assert!(pulled_in > 0, "no document came from outside the shortlist");
}

#[test]
fn no_terms_returns_empty() {
    let config = config();
    let store = Store::open(&common::fixture("store"), &config).unwrap();
    let reader = store.reader().unwrap();
    let request = RetrieveRequest {
        query: Some("?"),
        domains: &[],
        entities: &[],
        max_genes: 12,
        party: None,
        combinator: None,
        rerank: None,
        links: Links::Direct,
    };
    let mut dump = StageDump::new(None);
    let found = retrieve(&reader, &request, &config, NOW, Some(&mut dump)).unwrap();
    assert!(found.documents.is_empty() && found.scores.is_empty() && found.ranked.is_empty());
    assert_eq!(dump.as_json()["order"], json!(["query_terms"]));
}

#[test]
fn rerank_keeps_the_count() {
    let config = config();
    let store = Store::open(&common::fixture("store"), &config).unwrap();
    let reader = store.reader().unwrap();
    let query = "cache eviction policy for the session token";
    let (domains, entities) = signals::extract(query);
    let run = |rerank| {
        let request = RetrieveRequest {
            query: Some(query),
            domains: &domains,
            entities: &entities,
            max_genes: 12,
            party: None,
            combinator: Some("eps_band"),
            rerank: Some(rerank),
            links: Links::Direct,
        };
        retrieve(&reader, &request, &config, NOW, None).unwrap()
    };
    let (on, off) = (run(true), run(false));
    assert_eq!(on.documents.len(), off.documents.len());
    assert_ne!(on.ranked, off.ranked, "this query is meant to be reordered");
    // The rerank moves the scores to other documents and changes none.
    let values = |r: &Retrieved| {
        let mut values: Vec<_> = r.scores.values().map(|v| v.to_bits()).collect();
        values.sort_unstable();
        values
    };
    assert_eq!(values(&on), values(&off));
}

#[test]
fn every_combinator_matches_python() {
    let vectors = vectors();
    let mut checked = 0;
    for row in vectors["combine"].as_array().unwrap() {
        let map =
            |v: &Value| -> IndexMap<String, f64> { serde_json::from_value(v.clone()).unwrap() };
        let by_class: IndexMap<String, IndexMap<String, f64>> =
            serde_json::from_value(row["by_class"].clone()).unwrap();
        let by_class = by_class
            .into_iter()
            .map(|(class, members)| -> (&'static str, _) {
                let names = ["authority", "party_attr", "access_rate"];
                (names.into_iter().find(|n| *n == class).unwrap(), members)
            })
            .collect();
        let fused: Vec<(String, f64)> = map(&row["fused"]).into_iter().collect();
        let total: HashMap<String, f64> = map(&row["total"]).into_iter().collect();
        let coverage: HashMap<String, f64> = map(&row["coverage"]).into_iter().collect();
        for (name, want) in row["want"].as_object().unwrap() {
            let settings = Combine {
                combinator: name,
                k: row["k"].as_f64().unwrap(),
                tier_weight: row["tier_weight"].as_f64().unwrap(),
                band_delta: row["delta"].as_f64().unwrap(),
                coverage: (name == "eps_band_coverage").then_some(&coverage),
            };
            let (scores, mut ranked) = combine(&fused, &total, &by_class, &settings);
            let limit = row["limit"].as_u64().unwrap() as usize;
            if limit > 0 {
                ranked.truncate(limit);
            }
            let mut scores: Vec<_> = scores.into_iter().collect();
            scores.sort_by(|a, b| a.0.cmp(&b.0));
            let got = json!({"final": scores, "ranked": ranked});
            let difference = first_difference(want, &got, "");
            assert!(
                difference.is_none(),
                "case {} {name}: {difference:?}",
                row["case"]
            );
            checked += 1;
        }
    }
    assert_eq!(checked, 24 * 5);
}

#[test]
fn symbol_centrality_matches_python() {
    let vectors = vectors();
    for row in vectors["symbols"].as_array().unwrap() {
        let list = |v: &Value| -> Vec<String> { serde_json::from_value(v.clone()).unwrap() };
        let edges: Vec<(String, String)> = serde_json::from_value(row["edges"].clone()).unwrap();
        let got = centrality(&list(&row["wanted"]), &edges, &list(&row["callers"]));
        let difference = first_difference(&row["rank"], &json!(got), "");
        assert!(difference.is_none(), "case {}: {difference:?}", row["case"]);
    }
}

/// A chunk of code brings the definitions it refers to, the most central ones
/// first, and never more than the cap.
#[test]
fn referenced_definitions_come_along_up_to_the_cap() {
    let dir = TempDir::new("symbols");
    let path = dir.copy_fixture("store");
    let db = Connection::open(&path).unwrap();
    let mut sql = String::from(
        "INSERT INTO genes (gene_id, content, chromatin) VALUES ('caller', 'zzgizmo zzgizmo call', 0);
         INSERT INTO promoter_index (gene_id, tag_type, tag_value) VALUES ('caller', 'domain', 'zzgizmo');",
    );
    for i in 0..12 {
        sql += &format!(
            "INSERT INTO genes (gene_id, content, chromatin) VALUES ('def{i:02}', 'definition {i}', 0);
             INSERT INTO gene_relations (gene_id_a, gene_id_b, relation, confidence)
               VALUES ('caller', 'def{i:02}', 101, 1.0);"
        );
    }
    db.execute_batch(&sql).unwrap();
    drop(db);

    let definitions = |cap: i64| {
        let mut config = config();
        config.retrieval.symbol_expansion_cap = cap;
        let store = Store::open(&path, &config).unwrap();
        let reader = store.reader().unwrap();
        let (domains, entities) = signals::extract("zzgizmo");
        let request = RetrieveRequest {
            query: Some("zzgizmo"),
            domains: &domains,
            entities: &entities,
            max_genes: 12,
            party: None,
            combinator: None,
            rerank: None,
            links: Links::Direct,
        };
        let found = retrieve(&reader, &request, &config, NOW, None).unwrap();
        assert_eq!(ids(&found)[0], "caller");
        ids(&found)
            .iter()
            .filter(|id| id.starts_with("def"))
            .count()
    };
    assert_eq!(definitions(8), 8);
    assert_eq!(definitions(0), 0);
    assert_eq!(definitions(-1), 12);
}

/// A link must not carry a document past its owner. The searches leave out
/// other parties' documents, and so does everything added after them.
#[test]
fn links_do_not_reach_another_partys_documents() {
    let config = config();
    let gene = "INSERT INTO genes (gene_id, content, chromatin, epigenetics) VALUES";
    let links = [
        (
            "used together",
            format!("{gene} ('shared', 'zzgizmo', 0, '{{\"co_activated_with\": [\"theirs\", \"free\"]}}');"),
        ),
        (
            "typed",
            format!(
                "{gene} ('shared', 'zzgizmo', 0, '{{\"typed_co_activated\": \
                 [{{\"gene_id\": \"theirs\", \"relation\": 0}}, {{\"gene_id\": \"free\", \"relation\": 0}}]}}');"
            ),
        ),
        (
            "symbol",
            format!(
                "{gene} ('shared', 'zzgizmo', 0, NULL);
                 INSERT INTO gene_relations (gene_id_a, gene_id_b, relation, confidence)
                   VALUES ('shared', 'theirs', 101, 1.0), ('shared', 'free', 101, 1.0);"
            ),
        ),
    ];
    for (kind, sql) in links {
        let dir = TempDir::new("party-links");
        let path = dir.copy_fixture("store-parties");
        Connection::open(&path)
            .unwrap()
            .execute_batch(&format!(
                "{sql}
                 INSERT INTO promoter_index (gene_id, tag_type, tag_value)
                   VALUES ('shared', 'domain', 'zzgizmo');
                 {gene} ('theirs', 'secret', 0, NULL), ('free', 'open', 0, NULL);
                 INSERT OR IGNORE INTO parties (party_id, display_name, created_at) VALUES ('party-b', 'b', 0);
                 INSERT INTO gene_attribution (gene_id, party_id, authored_at)
                   VALUES ('theirs', 'party-b', 0);"
            ))
            .unwrap();
        let store = Store::open(&path, &config).unwrap();
        let reader = store.reader().unwrap();
        let terms = ["zzgizmo".to_string()];
        let found_by = |party: &str| {
            let request = RetrieveRequest {
                query: Some("zzgizmo"),
                domains: &terms,
                entities: &[],
                max_genes: 12,
                party: Some(party),
                combinator: None,
                rerank: None,
                links: Links::Direct,
            };
            ids(&retrieve(&reader, &request, &config, NOW, None).unwrap())
        };
        assert_eq!(found_by("stranger"), ["shared", "free"], "{kind}");
        assert_eq!(found_by("party-b"), ["shared", "free", "theirs"], "{kind}");
    }
}

/// The Python version took "database is locked" for "nobody owns anything" and
/// left the party filter out. Not knowing the owners has to fail the question.
#[test]
fn a_locked_store_does_not_switch_off_the_party_filter() {
    let config = config();
    let dir = TempDir::new("locked");
    let path = dir.copy_fixture("store-parties");
    let store = Store::open(&path, &config).unwrap();
    let query = "cache eviction policy";
    let (domains, entities) = signals::extract(query);
    let request = common::Retrieval {
        query: Some(query.to_string()),
        domains,
        entities,
        max_genes: 12,
        party: Some("party-b".into()),
        combinator: None,
    };
    let ask = |reader: &Reader<'_>| retrieve(reader, &request.borrow(), &config, NOW, None);

    let reader = store.reader().unwrap();
    // Let go of the state the reader holds: the store can be locked from now on.
    let conn = reader.connection();
    conn.execute_batch("ROLLBACK").unwrap();
    conn.busy_timeout(std::time::Duration::ZERO).unwrap();
    let other = Connection::open(&path).unwrap();
    other.execute_batch("BEGIN EXCLUSIVE").unwrap();
    let is_locked = |e: StoreError| e.to_string().contains("database is locked");
    assert!(party_scope(&reader, Some("party-b")).is_err_and(is_locked));
    assert!(ask(&reader).is_err_and(is_locked));

    other.execute_batch("ROLLBACK").unwrap();
    conn.execute_batch("BEGIN").unwrap();
    let scope = party_scope(&reader, Some("party-b")).unwrap();
    assert!(scope.filters);
    let found = ids(&ask(&reader).unwrap());
    assert!(!found.is_empty());
    let sql = "SELECT 1 FROM gene_attribution WHERE gene_id = ? AND party_id != 'party-b'";
    let mut is_hidden = conn.prepare(sql).unwrap();
    assert!(!found.iter().any(|id| is_hidden.exists([id]).unwrap()));
}
