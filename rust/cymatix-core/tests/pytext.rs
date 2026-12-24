//! Python's text, number and random functions, repeated exactly.
//!
//! The expected values come from `scripts/parity/text_vectors.py`.

use std::sync::OnceLock;

use cymatix_core::pyrandom::PyRandom;
use cymatix_core::pytext::*;
use serde_json::{Map, Value};

fn vectors() -> &'static Map<String, Value> {
    static VECTORS: OnceLock<Map<String, Value>> = OnceLock::new();
    VECTORS.get_or_init(|| serde_json::from_str(include_str!("data/text_vectors.json")).unwrap())
}

fn rows(name: &str) -> impl Iterator<Item = &'static Vec<Value>> {
    vectors()[name]
        .as_array()
        .unwrap()
        .iter()
        .map(|r| r.as_array().unwrap())
}

fn text(v: &'static Value) -> &'static str {
    v.as_str().unwrap()
}

fn float(v: &Value) -> f64 {
    v.as_str().unwrap().parse().unwrap()
}

fn strings(v: &'static Value) -> Vec<&'static str> {
    v.as_array().unwrap().iter().map(text).collect()
}

/// `float.hex()`, so the input reaches the test without a decimal parser.
fn from_hex(s: &str) -> f64 {
    let (negative, s) = match s.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, s),
    };
    let (mantissa, exponent) = s.strip_prefix("0x").unwrap().split_once('p').unwrap();
    let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    let digits = u64::from_str_radix(&format!("{whole}{fraction}"), 16).unwrap();
    let shift = exponent.parse::<i32>().unwrap() - 4 * fraction.len() as i32;
    // Two steps: 2^shift alone can be below the smallest double.
    let half = shift / 2;
    let x = digits as f64 * 2f64.powi(half) * 2f64.powi(shift - half);
    if negative {
        -x
    } else {
        x
    }
}

macro_rules! same_for_every_text {
    ($($name:ident: $expect:expr;)*) => {$(
        #[test]
        fn $name() {
            for row in rows(stringify!($name)) {
                let input = text(&row[0]);
                assert_eq!(cymatix_core::pytext::$name(input), $expect(&row[1]), "input {input:?}");
            }
        }
    )*};
}

same_for_every_text! {
    lower: text;
    strip: text;
    rstrip: text;
    html_escape: text;
    split_ws: strings;
    splitlines: strings;
    splitlines_keep: strings;
    char_len: |v: &Value| v.as_u64().unwrap() as usize;
    estimate_tokens: |v: &Value| v.as_i64().unwrap();
}

#[test]
fn is_space_matches() {
    for row in rows("is_space") {
        let c = text(&row[0]).chars().next().unwrap();
        assert_eq!(is_space(c), row[1].as_bool().unwrap(), "{c:?}");
    }
}

#[test]
fn strip_chars_matches() {
    for row in rows("strip_chars") {
        let (input, chars) = (text(&row[0]), text(&row[1]));
        assert_eq!(strip_chars(input, chars), text(&row[2]), "input {input:?}");
    }
}

#[test]
fn char_prefix_matches() {
    for row in rows("char_prefix") {
        let (input, n) = (text(&row[0]), row[1].as_u64().unwrap() as usize);
        assert_eq!(char_prefix(input, n), text(&row[2]), "{input:?}[:{n}]");
    }
}

#[test]
fn round_to_matches() {
    for row in rows("round_to") {
        let (x, digits) = (float(&row[0]), row[1].as_u64().unwrap() as usize);
        let (got, want) = (round_to(x, digits), float(&row[2]));
        assert_eq!(got.to_bits(), want.to_bits(), "round({x}, {digits})");
    }
}

#[test]
fn fmt_fixed_matches() {
    for row in rows("fmt_fixed") {
        let (x, digits) = (float(&row[0]), row[1].as_u64().unwrap() as usize);
        assert_eq!(fmt_fixed(x, digits), text(&row[2]), "{x} to {digits}");
    }
}

#[test]
fn repr_f64_matches() {
    for row in rows("repr_f64") {
        assert_eq!(repr_f64(from_hex(text(&row[0]))), text(&row[1]));
    }
}

#[test]
fn py_sum_matches() {
    for row in rows("py_sum") {
        let xs: Vec<f64> = row[0].as_array().unwrap().iter().map(float).collect();
        let want = float(&row[1]);
        assert_eq!(
            py_sum(xs.iter().copied()).to_bits(),
            want.to_bits(),
            "sum({xs:?})"
        );
    }
}

#[test]
fn choice_matches() {
    for row in rows("choice") {
        let mut rng = PyRandom::new(row[0].as_u64().unwrap());
        let lengths = row[1].as_array().unwrap();
        for (i, want) in row[2].as_array().unwrap().iter().enumerate() {
            let len = lengths[i % lengths.len()].as_u64().unwrap() as usize;
            let got = rng.choice_index(len);
            assert_eq!(
                got as u64,
                want.as_u64().unwrap(),
                "draw {i} of {len}, seed {}",
                row[0]
            );
        }
    }
}

#[test]
fn char_prefix_never_splits_a_character() {
    assert_eq!(char_prefix("añ😀b", 3), "añ😀");
    assert_eq!(char_prefix("añ", 10), "añ");
}

#[test]
fn vectors_are_not_empty() {
    assert_eq!(vectors().len(), 17);
    for (name, rows) in vectors() {
        assert!(rows.as_array().unwrap().len() >= 40, "{name}");
    }
}
