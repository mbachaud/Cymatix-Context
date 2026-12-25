//! What the tagger reads in a text (`scripts/parity/tagger_vectors.py`).

use std::io::Read;

use cymatix_core::tagger::rules::{ExtraWords, Reading, Rules};
use flate2::read::GzDecoder;
use serde_json::{json, Value};

fn vectors(name: &str) -> Value {
    let mut text = String::new();
    GzDecoder::new(&include_bytes!("data/tagger_vectors.json.gz")[..])
        .read_to_string(&mut text)
        .unwrap();
    let mut all: Value = serde_json::from_str(&text).unwrap();
    all[name].take()
}

/// Sentences, names and phrases as recorded, with Python's character positions.
fn recorded(text: &str, reading: &Reading) -> [Value; 3] {
    let at = |byte: usize| text[..byte].chars().count();
    let sentences = reading.sentences.iter();
    let entities = reading.entities.iter();
    let phrases = reading.phrases.iter();
    [
        sentences
            .map(|s| json!([s.text, at(s.start), at(s.start + s.text.len())]))
            .collect(),
        entities
            .map(|e| json!([e.text, e.label, at(e.start), at(e.end)]))
            .collect(),
        phrases.map(|p| json!([p.text, p.root])).collect(),
    ]
}

fn check(rules: &Rules, rows: &Value, part: usize) {
    for row in rows.as_array().unwrap() {
        let text = row[0].as_str().unwrap();
        let found = recorded(text, &rules.read(text));
        assert_eq!(found[part], row[part + 1], "{text:?}");
    }
}

#[test]
fn sentences_match() {
    check(&Rules::new(&ExtraWords::default()), &vectors("plain"), 0);
}

#[test]
fn entities_match() {
    check(&Rules::new(&ExtraWords::default()), &vectors("plain"), 1);
}

#[test]
fn phrases_match() {
    check(&Rules::new(&ExtraWords::default()), &vectors("plain"), 2);
}

#[test]
fn extra_words_are_read() {
    let extra = vectors("extra");
    let words = ExtraWords::from_env(&|name| match name {
        "CYMATIX_TAGGER_EXTRA_ENTITIES" => extra["entities"].as_str().map(str::to_string),
        "CYMATIX_TAGGER_EXTRA_TERMS" => Some(" AcmeApp,,Zeta ,".to_string()),
        _ => None,
    });
    assert_eq!(words.terms, ["acmeapp", "zeta"]);
    let rules = Rules::new(&words);
    for part in 0..3 {
        check(&rules, &extra["rows"], part);
    }
}
