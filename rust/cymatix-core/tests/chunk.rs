//! How a file is cut into blocks (`scripts/parity/chunk_vectors.py`).

use std::io::Read;
use std::path::Path;

use cymatix_core::chunk::{decode, split, Chunk, Kind, Newlines, BLOCK_CHARS};
use flate2::read::GzDecoder;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

fn vectors(name: &str) -> Vec<Value> {
    let mut text = String::new();
    GzDecoder::new(&include_bytes!("data/chunk_vectors.json.gz")[..])
        .read_to_string(&mut text)
        .unwrap();
    let all: Value = serde_json::from_str(&text).unwrap();
    all[name].as_array().unwrap().clone()
}

/// Blocks as the vectors record them, after checking that they are numbered.
fn recorded(blocks: &[Chunk]) -> Value {
    let row = |(n, block): (usize, &Chunk)| {
        assert_eq!(block.index, n as i64);
        let hash = Sha256::digest(&block.text);
        let hash: String = hash.iter().map(|b| format!("{b:02x}")).collect();
        json!([block.text.chars().count(), block.is_fragment, hash])
    };
    blocks.iter().enumerate().map(row).collect()
}

fn start(text: &str) -> String {
    text.chars().take(60).collect()
}

#[test]
fn text_splits_like_python() {
    for row in vectors("text") {
        let text = row[0].as_str().unwrap();
        let blocks = split(text, Kind::Text, None);
        assert_eq!(recorded(&blocks), row[1], "{:?}", start(text));
    }
}

#[test]
fn code_splits_like_python_without_a_grammar() {
    for row in vectors("patterns") {
        let text = row[0].as_str().unwrap();
        let blocks = split(text, Kind::Code, Some("server.go"));
        assert_eq!(recorded(&blocks), row[1], "{:?}", start(text));
    }
}

#[test]
fn bytes_decode_like_python() {
    for row in vectors("bytes") {
        let bytes: Vec<u8> = serde_json::from_value(row[0].clone()).unwrap();
        assert_eq!(decode(&bytes, Newlines::Translate), row[1], "{bytes:x?}");
        assert_eq!(decode(&bytes, Newlines::Keep), row[2], "{bytes:x?}");
    }
}

#[test]
fn a_hard_cut_keeps_the_untrimmed_text() {
    let line = format!(" {}  ", "a".repeat(BLOCK_CHARS));
    let blocks = split(&line, Kind::Text, None);
    let texts: Vec<_> = blocks
        .iter()
        .map(|b| (b.text.len(), b.is_fragment))
        .collect();
    assert_eq!(texts, [(BLOCK_CHARS, true), (1, false)]);
    assert!(blocks[0].text.starts_with(' '));
}

#[test]
fn content_types_match_the_command() {
    for row in vectors("files") {
        let name = row[0].as_str().unwrap();
        let want = Kind::of_request(row[1].as_str().unwrap());
        assert_eq!(Kind::of_file(Path::new(name)), want, "{name}");
    }
    // Anything but "code" is text, as over HTTP.
    assert_eq!(Kind::of_request("conversation"), Kind::Text);
    assert_eq!(Kind::of_request("Code"), Kind::Text);
}
