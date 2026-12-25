//! Scopes let a caller see what they do in Python:
//! `scripts/parity/scope_vectors.py`.

mod common;

use std::collections::BTreeSet;
use std::sync::Arc;

use cymatix_core::config::Config;
use cymatix_core::scope::Scope;
use cymatix_core::store::Store;
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{TempDir, NOW};

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/scope_vectors.json")).unwrap()
}

fn scope(value: &Value) -> Scope {
    Scope::read(value).unwrap()
}

fn store(documents: &Value) -> (Connection, Vec<String>) {
    let db = Connection::open_in_memory().unwrap();
    db.execute_batch(
        "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_kind TEXT, promoter TEXT);
         CREATE TABLE gene_attribution (gene_id TEXT, org_id TEXT, party_id TEXT, participant_id TEXT)",
    )
    .unwrap();
    let mut ids = Vec::new();
    for (at, document) in documents.as_array().unwrap().iter().enumerate() {
        let id = format!("d{at:02}");
        let text = |value: &Value| value.as_str().map(String::from);
        db.execute(
            "INSERT INTO genes VALUES (?, ?, ?)",
            (
                &id,
                text(&document["source_kind"]),
                text(&document["promoter"]),
            ),
        )
        .unwrap();
        if let Some(owner) = document["owner"].as_array() {
            db.execute(
                "INSERT INTO gene_attribution VALUES (?, ?, ?, ?)",
                (&id, text(&owner[0]), text(&owner[1]), text(&owner[2])),
            )
            .unwrap();
        }
        ids.push(id);
    }
    ids.push("not-there".into());
    (db, ids)
}

#[test]
fn a_scope_sees_what_it_does_in_python() {
    let vectors = vectors();
    let (db, ids) = store(&vectors["documents"]);
    let sees = |scope: &Scope| -> Value {
        let seen: BTreeSet<String> = scope
            .visible(&db, true, &ids)
            .unwrap()
            .into_iter()
            .collect();
        json!(seen)
    };
    for case in vectors["scopes"].as_array().unwrap() {
        let one = scope(&case["scope"]);
        assert_eq!(
            json!(one.is_unrestricted()),
            case["is_unrestricted"],
            "{case}"
        );
        assert_eq!(sees(&one), case["sees"], "{case}");
    }
    let both = vectors["both"].as_array().unwrap();
    assert!(both.len() > 200);
    for case in both {
        let [a, b] = [0, 1].map(|at| scope(&case["scopes"][at]));
        let narrowed = a.intersect(&b);
        assert_eq!(narrowed, scope(&case["is"]), "{case}");
        assert_eq!(sees(&narrowed), case["sees"], "{case}");
    }
}

#[test]
fn without_a_record_of_owners_nobody_owns_anything() {
    let vectors = vectors();
    let (db, ids) = store(&vectors["documents"]);
    let seen = |limits: Value| scope(&limits).visible(&db, false, &ids).unwrap().len();
    assert_eq!(seen(json!({"party_id": "ann"})), ids.len());
    assert_eq!(
        seen(json!({"party_id": "ann", "allow_unattributed": false})),
        0
    );
}

#[test]
fn a_scope_that_is_not_understood_is_no_scope() {
    for wrong in [
        json!({"party": "ann"}),
        json!({"party_id": 7}),
        json!({"allowed_acl_tags": "red"}),
        json!({"allowed_acl_tags": [1]}),
        json!({"deny_all": "yes"}),
        json!({"denied_source_kinds": null}),
        json!([]),
        json!("all"),
    ] {
        assert!(Scope::read(&wrong).is_err(), "{wrong}");
    }
    assert!(scope(&json!({"party_id": null, "allowed_acl_tags": null})).is_unrestricted());
}

/// Whoever reads documents through a limited reader cannot forget the limit.
#[test]
fn a_reader_with_a_scope_gives_no_other_document() {
    let dir = TempDir::new("scope");
    let path = dir.copy_fixture("store-parties");
    let db = Connection::open(&path).unwrap();
    let all: Vec<String> = db
        .prepare("SELECT gene_id FROM genes ORDER BY gene_id")
        .unwrap()
        .query_map([], |r| r.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    let party: String = db
        .query_row("SELECT party_id FROM gene_attribution LIMIT 1", [], |r| {
            r.get(0)
        })
        .unwrap();
    let own: i64 = db
        .query_row(
            "SELECT COUNT(*) FROM gene_attribution WHERE party_id = ?",
            [&party],
            |r| r.get(0),
        )
        .unwrap();
    drop(db);
    let store = Store::open(&path, &Config::default()).unwrap();
    let count = |limits: Option<Value>| {
        let limits = limits.map(|limits| Arc::new(scope(&limits)));
        let reader = store.reader_for(limits).unwrap();
        reader.documents(&all, NOW).unwrap().len()
    };
    assert_eq!(count(None), all.len());
    assert_eq!(
        count(Some(
            json!({"party_id": party, "allow_unattributed": false})
        )),
        own as usize
    );
    assert!(own > 0 && (own as usize) < all.len());
    assert_eq!(count(Some(json!({"deny_all": true}))), 0);
}
