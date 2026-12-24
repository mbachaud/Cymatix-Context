//! The topic a session is on (`scripts/parity/tcm_vectors.py`).

mod common;

use cymatix_core::document::Document;
use cymatix_core::tcm::{topic_of, Sessions};
use serde_json::{json, Value};

use common::first_difference;

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/tcm_vectors.json")).unwrap()
}

fn document(row: &Value) -> Document {
    let list = |name: &str| serde_json::from_value(row[name].clone()).unwrap();
    Document {
        gene_id: row["gene_id"].as_str().unwrap().into(),
        domains: list("domains"),
        entities: list("entities"),
        codons: list("codons"),
        embedding: serde_json::from_value(row["embedding"].clone()).unwrap(),
        ..Document::default()
    }
}

fn tagged(tag: &str) -> Document {
    Document {
        domains: vec![tag.into()],
        ..Document::default()
    }
}

#[test]
fn a_session_drifts_as_in_python() {
    let sessions = Sessions::default();
    let vectors = vectors();
    for (n, step) in vectors["steps"].as_array().unwrap().iter().enumerate() {
        sessions.drift("s", &[topic_of(&document(step))]);
        let now = sessions.context(Some("s")).unwrap();
        let found = first_difference(&step["after"], &json!(now.topic()), "");
        assert!(found.is_none(), "step {n}: {}", found.unwrap());
    }
    let now = sessions.context(Some("s")).unwrap();
    for row in vectors["bonuses"].as_array().unwrap() {
        let bonus = json!(now.bonus(&document(row)));
        let found = first_difference(&row["bonus"], &bonus, "");
        assert!(found.is_none(), "{}: {}", row["gene_id"], found.unwrap());
    }
}

#[test]
fn many_documents_at_once_are_the_same_as_one_by_one() {
    let sessions = Sessions::default();
    let vectors = vectors();
    let steps = vectors["steps"].as_array().unwrap();
    let topics: Vec<_> = steps.iter().map(|s| topic_of(&document(s))).collect();
    sessions.drift("s", &topics);
    let now = sessions.context(Some("s")).unwrap();
    let last = &steps.last().unwrap()["after"];
    assert!(first_difference(last, &json!(now.topic()), "").is_none());
}

#[test]
fn the_257th_session_drops_the_oldest_used() {
    let sessions = Sessions::default();
    for n in 0..256 {
        sessions.drift(&n.to_string(), &[topic_of(&tagged("a"))]);
    }
    // Asking about a session counts as using it.
    assert!(sessions.context(Some("0")).is_some());
    sessions.drift("new", &[topic_of(&tagged("a"))]);
    assert!(sessions.context(Some("0")).is_some());
    assert!(sessions.context(Some("1")).is_none());
    assert!(sessions.context(Some("2")).is_some());
}

#[test]
fn clean_resets_one_session() {
    let sessions = Sessions::default();
    for name in ["a", "b"] {
        sessions.drift(name, &[topic_of(&tagged("x"))]);
    }
    sessions.reset(Some("a"));
    assert!(sessions.context(Some("a")).is_none());
    assert!(sessions.context(Some("b")).is_some());
}

#[test]
fn clean_without_a_session_resets_all() {
    let sessions = Sessions::default();
    for name in ["a", "b"] {
        sessions.drift(name, &[topic_of(&tagged("x"))]);
    }
    sessions.reset(None);
    assert!(sessions.context(Some("a")).is_none());
    assert!(sessions.context(Some("b")).is_none());
}

#[test]
fn no_session_has_no_topic() {
    assert!(Sessions::default().context(None).is_none());
    assert!(Sessions::default().context(Some("unknown")).is_none());
}
