//! Storing one document, on both kinds of full-text index
//! (`scripts/parity/upsert_vectors.py`).

mod common;

use std::path::Path;
use std::sync::Arc;

use cymatix_core::clock::FixedClock;
use cymatix_core::config::Config;
use cymatix_core::document::{Signals, Tags};
use cymatix_core::engine::{Access, Engine};
use cymatix_core::upsert::{density_gate, filename_stem, upsert, Gate, GateRules, NewDocument};
use rusqlite::types::Value as Sql;
use rusqlite::{params_from_iter, Connection};
use serde_json::{json, Value};

use common::{build_sidecars, config, first_difference, TempDir, NOW};

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/upsert_vectors.json")).unwrap()
}

fn document(step: &Value) -> NewDocument {
    let text = |name: &str| step[name].as_str().map(String::from);
    let list = |name: &str| -> Vec<String> {
        serde_json::from_value(step[name].clone()).unwrap_or_default()
    };
    NewDocument {
        gene_id: text("gene_id"),
        content: text("content").unwrap(),
        complement: text("complement").unwrap_or_default(),
        codons: list("codons"),
        tags: Tags {
            domains: list("domains"),
            entities: list("entities"),
            intent: text("intent").unwrap_or_default(),
            summary: text("summary").unwrap_or_default(),
            sequence_index: step["sequence_index"].as_i64(),
            ..Tags::default()
        },
        signals: Signals::parse(step["epigenetics"].as_str().unwrap(), NOW).unwrap(),
        key_values: list("key_values"),
        chromatin: step["chromatin"].as_i64().unwrap_or(0),
        is_fragment: step["is_fragment"].as_bool().unwrap_or(false),
        embedding: serde_json::from_value(step["embedding"].clone()).unwrap(),
        source_id: text("source_id"),
        repo_root: text("repo_root"),
        source_kind: text("source_kind"),
        observed_at: step["observed_at"].as_f64(),
        mtime: step["mtime"].as_f64(),
        content_hash: text("content_hash"),
        volatility_class: text("volatility_class"),
        authority_class: text("authority_class"),
        support_span: text("support_span"),
        last_verified_at: step["last_verified_at"].as_f64(),
        version: step["version"].as_i64(),
        supersedes: text("supersedes"),
    }
}

fn open(path: &Path) -> Connection {
    let db = Connection::open(path).unwrap();
    db.pragma_update(None, "foreign_keys", "OFF").unwrap();
    db
}

fn store(db: &mut Connection, new: NewDocument, gate: Gate) -> String {
    let config = config();
    let tx = db.transaction().unwrap();
    let rules = GateRules::new(&config).unwrap();
    let id = upsert(&tx, new, gate, &rules, &config, NOW).unwrap();
    tx.commit().unwrap();
    id
}

fn rows(db: &Connection, sql: &str, args: &[String]) -> Value {
    let marks = vec!["?"; args.len()].join(",");
    let mut find = db
        .prepare(&sql.replace("(IDS)", &format!("({marks})")))
        .unwrap();
    let width = find.column_count();
    let rows = find.query_map(params_from_iter(args), |row| {
        let cells = (0..width).map(|at| {
            Ok(match row.get::<_, Sql>(at)? {
                Sql::Null => Value::Null,
                Sql::Integer(i) => json!(i),
                Sql::Real(x) => json!(x),
                Sql::Text(s) => json!(s),
                Sql::Blob(b) => {
                    let hex: String = b.iter().map(|b| format!("{b:02x}")).collect();
                    json!({ "hex": hex })
                }
            })
        });
        cells.collect::<rusqlite::Result<Vec<_>>>()
    });
    json!(rows.unwrap().collect::<Result<Vec<_>, _>>().unwrap())
}

const TABLES: [(&str, &str); 5] = [
    (
        "genes",
        "SELECT gene_id, content, complement, codons, promoter, epigenetics, chromatin, \
         is_fragment, embedding, source_id, repo_root, source_kind, observed_at, mtime, \
         content_hash, volatility_class, authority_class, support_span, last_verified_at, version, \
         supersedes, key_values, compression_tier, last_seen, live_truth_score FROM genes \
         WHERE gene_id IN (IDS) ORDER BY rowid",
    ),
    (
        "promoter_index",
        "SELECT gene_id, tag_type, tag_value FROM promoter_index WHERE gene_id IN (IDS) \
         ORDER BY rowid",
    ),
    (
        "entity_graph",
        "SELECT entity, gene_id FROM entity_graph WHERE gene_id IN (IDS) ORDER BY 2, 1",
    ),
    (
        "filename_index",
        "SELECT filename_stem, gene_id FROM filename_index WHERE gene_id IN (IDS) ORDER BY 2",
    ),
    (
        "gene_relations",
        "SELECT gene_id_a, gene_id_b, relation, confidence, updated_at FROM gene_relations \
         WHERE gene_id_a IN (IDS) ORDER BY 1, 2",
    ),
];

#[test]
fn tables_equal_pythons_on_both_kinds_of_index() {
    let vectors = vectors();
    let steps = vectors["steps"].as_array().unwrap();
    for kind in ["current", "older"] {
        let dir = TempDir::new("upsert");
        let mut db = open(&dir.copy_fixture("store"));
        if kind == "older" {
            db.execute_batch(vectors["older_index"].as_str().unwrap())
                .unwrap();
        }
        let ids: Vec<String> = steps
            .iter()
            .map(|step| {
                let gate = match step["gate"] == json!(false) {
                    true => Gate::Bypass,
                    false => Gate::Apply,
                };
                store(&mut db, document(step), gate)
            })
            .collect();
        assert_eq!(json!(ids), vectors["ids"]);

        let want = &vectors[&format!("{kind}_tables")];
        let mut unique = ids.clone();
        unique.sort();
        unique.dedup();
        for (table, sql) in TABLES {
            let found = first_difference(&want[table], &rows(&db, sql, &unique), "");
            assert!(found.is_none(), "{kind} {table}{}", found.unwrap());
        }
        let state = "SELECT gen, dirty, (SELECT n FROM tag_clean_gen), \
                     (SELECT COUNT(*) FROM genes), (SELECT COUNT(*) FROM genes_fts_docsize) \
                     FROM tagidx_state";
        assert_eq!(rows(&db, state, &[]), want["state"], "{kind}");
        for row in want["found"].as_array().unwrap() {
            let term = row[0].as_str().unwrap();
            let term = match term.ends_with('*') {
                true => term.to_string(),
                false => format!("\"{term}\""),
            };
            let sql = "SELECT gene_id FROM genes_fts WHERE genes_fts MATCH ? ORDER BY gene_id";
            let got = rows(&db, sql, &[term]);
            let got: Vec<_> = got.as_array().unwrap().iter().map(|r| &r[0]).collect();
            assert_eq!(json!(got), row[1], "{kind} {}", row[0]);
        }
        let check = "INSERT INTO genes_fts(genes_fts, rank) VALUES ('integrity-check', 1)";
        db.execute(check, []).unwrap();
    }
}

#[test]
fn the_gate_decides_as_pythons() {
    let vectors = vectors();
    let rules = GateRules::new(&config()).unwrap();
    let steps = vectors["steps"].as_array().unwrap();
    for (step, want) in steps.iter().zip(vectors["gate"].as_array().unwrap()) {
        let (chromatin, reason) = density_gate(&document(step), &rules, NOW);
        assert_eq!(json!([chromatin, reason]), *want, "{}", step["content"]);
    }
    for row in vectors["denied"].as_array().unwrap() {
        assert_eq!(
            json!(rules.denies(row[0].as_str().unwrap())),
            row[1],
            "{}",
            row[0]
        );
    }
    for row in vectors["stems"].as_array().unwrap() {
        assert_eq!(
            json!(filename_stem(row[0].as_str().unwrap())),
            row[1],
            "{}",
            row[0]
        );
    }
}

#[test]
fn a_store_can_have_its_own_deny_rules() {
    let mut own: Config = config();
    own.ingestion.deny_list_extra = vec!["[\\\\/]private[\\\\/](?!ok)".into()];
    own.ingestion.locale_demotion_enabled = false;
    let rules = GateRules::new(&own).unwrap();
    assert!(rules.denies("/x/PRIVATE/y") && !rules.denies("/x/private/ok"));
    assert!(!rules.denies("/x/locale/de/x.po"));
    own.ingestion.deny_list_extra = vec!["(".into()];
    let error = GateRules::new(&own).err().unwrap().to_string();
    assert!(error.contains("deny_list_extra"), "{error}");
}

#[test]
fn a_failed_upsert_leaves_nothing() {
    let dir = TempDir::new("upsert");
    let mut db = open(&dir.copy_fixture("store"));
    // The last table to be written refuses.
    db.execute_batch(
        "CREATE TRIGGER broken BEFORE INSERT ON filename_index BEGIN SELECT RAISE(ABORT, 'no'); END",
    )
    .unwrap();
    let before = common::sha256(format!("{}", rows(&db, "SELECT * FROM genes", &[])).as_bytes());
    let config = config();
    let rules = GateRules::new(&config).unwrap();
    let new = document(&vectors()["steps"][0]);
    let tx = db.transaction().unwrap();
    assert!(upsert(&tx, new, Gate::Apply, &rules, &config, NOW).is_err());
    drop(tx);
    let after = common::sha256(format!("{}", rows(&db, "SELECT * FROM genes", &[])).as_bytes());
    assert_eq!(before, after);
    let quokka = "SELECT COUNT(*) FROM genes_fts WHERE genes_fts MATCH 'quokka'";
    assert_eq!(rows(&db, quokka, &[]), json!([[0]]));
}

#[test]
fn a_new_document_is_found_by_the_next_query() {
    for has_sidecars in [false, true] {
        let dir = TempDir::new("upsert");
        let path = dir.copy_fixture("store");
        if has_sidecars {
            build_sidecars(&path);
        }
        let clock = Arc::new(FixedClock(NOW));
        let engine = Engine::open(&path, config(), Access::ReadWrite, clock, &|_| None).unwrap();
        let ids = || {
            let request = json!({"query": "quokka scheduler deadline"});
            let answer = engine.context(request.as_object().unwrap(), false).unwrap();
            answer.body[0]["delivery"]["delivered_gene_ids"].clone()
        };
        let before = ids();
        let new = document(&vectors()["steps"][0]);
        let id = engine.store_document(new, Gate::Apply).unwrap();
        assert!(!before.to_string().contains(&id));
        assert!(ids().to_string().contains(&id), "sidecars: {has_sidecars}");
    }
}
