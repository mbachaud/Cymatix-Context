//! Ingesting texts one after another (`scripts/parity/ingest_vectors.py`).

mod common;

use std::io::Read;

use cymatix_core::config::Config;
use cymatix_core::ingest::{prepare, store, Item};
use cymatix_core::ownership::Owner;
use cymatix_core::schema;
use cymatix_core::store::StoreError;
use cymatix_core::tagger::Tagger;
use cymatix_core::upsert::GateRules;
use flate2::read::GzDecoder;
use rusqlite::types::Value as Sql;
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{config, first_difference, NOW};

fn vectors(name: &str) -> Value {
    let mut text = String::new();
    GzDecoder::new(&include_bytes!("data/ingest_vectors.json.gz")[..])
        .read_to_string(&mut text)
        .unwrap();
    let mut all: Value = serde_json::from_str(&text).unwrap();
    all[name].take()
}

struct Bench {
    db: Connection,
    config: Config,
    tagger: Tagger,
    rules: GateRules,
}

impl Bench {
    fn new() -> Bench {
        let config = config();
        let mut db = Connection::open_in_memory().unwrap();
        db.pragma_update(None, "foreign_keys", "OFF").unwrap();
        schema::prepare(&mut db, schema::Options::default(), NOW).unwrap();
        Bench {
            db,
            tagger: Tagger::new(&config, &|_| None),
            rules: GateRules::new(&config).unwrap(),
            config,
        }
    }

    fn ingest(&mut self, step: &Value, now: f64) -> Result<Vec<String>, StoreError> {
        let item = Item {
            text: step["text"].as_str().unwrap(),
            content_type: step["content_type"].as_str().unwrap(),
            metadata: step["metadata"].as_object(),
        };
        let owner = step["owner"].as_array().map(|owner| Owner {
            party: owner[0].as_str().unwrap().into(),
            org: owner[1].as_str().map(String::from),
            reads_unowned: owner[2].as_bool().unwrap(),
        });
        let tagged = prepare(&item, &self.tagger, now).unwrap();
        let tx = self.db.transaction().unwrap();
        let ids = store(&tx, tagged, owner.as_ref(), &self.rules, &self.config, now)?;
        tx.commit().unwrap();
        Ok(ids)
    }

    fn rows(&self, sql: &str) -> Value {
        let mut find = self.db.prepare(sql).unwrap();
        let width = find.column_count();
        let row = |row: &rusqlite::Row<'_>| {
            let cell = |at| match row.get::<_, Sql>(at).unwrap() {
                Sql::Null => Value::Null,
                Sql::Integer(i) => json!(i),
                Sql::Real(x) => json!(x),
                Sql::Text(s) => json!(s),
                Sql::Blob(_) => panic!("ingest stores no blobs"),
            };
            Ok((0..width).map(cell).collect::<Value>())
        };
        let rows = find.query_map([], row).unwrap();
        rows.collect::<Result<_, _>>().unwrap()
    }

    fn check_text_index(&self) {
        let check = "INSERT INTO genes_fts(genes_fts, rank) VALUES ('integrity-check', 0)";
        self.db.execute(check, []).unwrap();
    }
}

/// Runs a recorded sequence; the store must end up as Python's.
fn replay(name: &str) {
    let recorded = vectors(name);
    let mut bench = Bench::new();
    let mut ids = Vec::new();
    for (n, step) in recorded["steps"].as_array().unwrap().iter().enumerate() {
        match step["sql"].as_str() {
            Some(sql) => bench.db.execute_batch(sql).unwrap(),
            None => ids.push(bench.ingest(step, NOW + n as f64).unwrap()),
        }
    }
    assert_eq!(json!(ids), recorded["ids"]);
    let tables = recorded["tables"].as_object().unwrap();
    assert!(tables.len() > 10);
    for (table, want) in tables {
        let order = if table == "entity_graph" {
            "1, 2"
        } else {
            "rowid"
        };
        let found = match table.as_str() {
            "words" => bench.rows(
                "SELECT doc, col, COUNT(*), GROUP_CONCAT(term, ' ') FROM \
                 (SELECT * FROM genes_fts_vocab ORDER BY doc, col, offset) \
                 GROUP BY doc, col ORDER BY doc, col",
            ),
            table => bench.rows(&format!("SELECT * FROM {table} ORDER BY {order}")),
        };
        let difference = first_difference(want, &found, "");
        assert!(
            difference.is_none(),
            "{name}: {table}{}",
            difference.unwrap()
        );
    }
    bench.check_text_index();
}

#[test]
fn files_become_the_same_rows() {
    replay("files");
}

#[test]
fn ingesting_again_replaces() {
    replay("again");
}

#[test]
fn a_shrunk_document_keeps_its_words_until_it_is_replaced() {
    replay("shrunk");
}

#[test]
fn each_party_gets_its_own_copy() {
    replay("owners");
}

#[test]
fn what_nobody_owns_stays_shared_unless_it_is_archived() {
    replay("shared");
}

#[test]
fn a_party_keeps_the_plain_ids_it_already_has() {
    replay("old owners");
}

/// The fourth step of "again": a file of four blocks.
fn long_file() -> Value {
    vectors("again")["steps"][3].clone()
}

const COUNTS: &str = "SELECT (SELECT COUNT(*) FROM genes), (SELECT COUNT(*) FROM promoter_index), \
                      (SELECT COUNT(*) FROM genes_fts_docsize), \
                      (SELECT COUNT(*) FROM gene_relations WHERE relation = 100)";

#[test]
fn an_error_in_the_third_block_stores_nothing() {
    let mut bench = Bench::new();
    bench
        .db
        .execute_batch(
            "CREATE TRIGGER broken BEFORE INSERT ON genes
             WHEN NEW.promoter LIKE '%\"sequence_index\":2,%'
             BEGIN SELECT RAISE(ABORT, 'no'); END",
        )
        .unwrap();
    assert!(bench.ingest(&long_file(), NOW).is_err());
    assert_eq!(bench.rows(COUNTS), json!([[0, 0, 0, 0]]));
    bench.db.execute_batch("DROP TRIGGER broken").unwrap();
    assert_eq!(bench.ingest(&long_file(), NOW).unwrap().len(), 4);
    assert_eq!(bench.rows(COUNTS)[0][3], 4);
}

#[test]
fn a_failed_parent_keeps_the_blocks() {
    let mut bench = Bench::new();
    bench
        .db
        .execute_batch(
            "CREATE TRIGGER broken BEFORE INSERT ON gene_relations WHEN NEW.relation = 100
             BEGIN SELECT RAISE(ABORT, 'no'); END",
        )
        .unwrap();
    assert_eq!(bench.ingest(&long_file(), NOW).unwrap().len(), 4);
    let counts = bench.rows(COUNTS);
    assert_eq!(
        (&counts[0][0], &counts[0][2], &counts[0][3]),
        (&json!(4), &json!(4), &json!(0))
    );
    bench.check_text_index();
}

#[test]
fn metadata_python_cannot_use_is_refused() {
    let tagger = Tagger::new(&config(), &|_| None);
    for (metadata, named) in [
        (json!({"path": 5}), "path"),
        (json!({"path": "", "source_id": ["a"]}), "source_id"),
        (json!({"domains": 5}), "domains"),
    ] {
        let item = Item {
            text: "Some text.",
            content_type: "text",
            metadata: metadata.as_object(),
        };
        let refused = prepare(&item, &tagger, NOW).unwrap_err();
        assert!(refused.contains(named), "{refused}");
    }
}
