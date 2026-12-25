//! What the tagger reads in a text (`scripts/parity/tagger_vectors.py`).

mod common;

use std::io::Read;

use cymatix_core::chunk::Chunk;
use cymatix_core::tagger::rules::{ExtraWords, Reading, Rules};
use cymatix_core::tagger::{Origin, Tagger};
use cymatix_core::upsert::{gene_id, NewDocument};
use flate2::read::GzDecoder;
use serde_json::{json, Value};

use common::{config, first_difference, NOW};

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

/// A document under Python's field names, without its text.
fn fields(new: &NewDocument) -> Value {
    json!({
        "gene_id": gene_id(&new.content),
        "complement": new.complement,
        "codons": new.codons,
        "promoter": new.tags,
        "epigenetics": new.signals,
        "key_values": new.key_values,
        "chromatin": new.chromatin,
        "is_fragment": new.is_fragment,
        "embedding": new.embedding,
        "source_id": new.source_id,
        "repo_root": new.repo_root,
        "source_kind": new.source_kind,
        "observed_at": new.observed_at,
        "mtime": new.mtime,
        "content_hash": new.content_hash,
        "volatility_class": new.volatility_class,
        "authority_class": new.authority_class,
        "support_span": new.support_span,
        "last_verified_at": new.last_verified_at,
        "version": new.version,
        "supersedes": new.supersedes,
    })
}

#[test]
fn documents_match() {
    let mut config = config();
    config.synonym_map = serde_json::from_value(vectors("synonyms")).unwrap();
    let tagger = Tagger::new(&config, &|_| None);
    let rows = vectors("documents");
    assert!(rows.as_array().unwrap().len() > 2_000);
    let mut differences = Vec::new();
    for row in rows.as_array().unwrap() {
        let asked = &row[0];
        let chunk = Chunk {
            text: asked[0].as_str().unwrap().to_string(),
            index: asked[4].as_i64().unwrap(),
            is_fragment: asked[5].as_bool().unwrap(),
        };
        let origin = Origin {
            content_type: asked[1].as_str().unwrap(),
            source: asked[2].as_str(),
            metadata: asked[3].as_object(),
            total: asked[6].as_u64().unwrap() as usize,
        };
        let difference = match tagger.document(&chunk, &origin, NOW) {
            Ok(new) => first_difference(&row[1], &fields(&new), ""),
            Err(reason) => (!row[1].is_string()).then_some(reason),
        };
        differences.extend(difference.map(|d| {
            let start: String = asked.to_string().chars().take(300).collect();
            format!("{start}\n  {d}")
        }));
    }
    let shown = differences[..differences.len().min(8)].join("\n");
    assert!(differences.is_empty(), "{}:\n{shown}", differences.len());
}
