//! What kind of source a document comes from, and how fast it goes stale
//! (`identity/provenance.py`).

use std::collections::HashMap;
use std::sync::LazyLock;

use serde::Deserialize;
use serde_json::{Map, Value};

use crate::pytext::{lower, parse_float, strip};
use crate::signals::{is_true, py_str};
use crate::upsert::NewDocument;

/// Python's tables, exported by `scripts/parity/tagger_vectors.py`.
#[derive(Deserialize)]
struct Kinds {
    by_extension: HashMap<String, String>,
    by_content_type: HashMap<String, String>,
    volatility: HashMap<String, String>,
    authority: HashMap<String, String>,
    benchmark_paths: Vec<String>,
    log_paths: Vec<String>,
}

static KINDS: LazyLock<Kinds> = LazyLock::new(|| {
    serde_json::from_str(include_str!("provenance.json")).expect("valid provenance.json")
});

/// `float(value)`, or `None` where Python cannot.
fn number(value: Option<&Value>) -> Option<f64> {
    match value? {
        Value::Bool(b) => Some(f64::from(u8::from(*b))),
        Value::Number(n) => n.as_f64(),
        Value::String(s) => parse_float(s),
        _ => None,
    }
}

/// `str(metadata[name])` when there is something in it.
fn given(metadata: &Map<String, Value>, name: &str) -> Option<String> {
    metadata.get(name).filter(|v| is_true(v)).map(py_str)
}

/// The kind a content type stands for; one that is not known stands for
/// itself.
fn hinted_kind(content_type: &str) -> Option<String> {
    let kind = lower(strip(content_type));
    let known = KINDS.by_content_type.get(&kind).cloned();
    known.or_else(|| (!kind.is_empty()).then_some(kind))
}

/// `infer_source_kind`
fn kind_of(source: Option<&str>, content_type: &str) -> Option<String> {
    let hinted = hinted_kind(content_type);
    // A name without a folder is no path.
    let Some(source) = source.filter(|s| s.contains(['/', '\\'])) else {
        return hinted;
    };
    let path = source.replace('\\', "/");
    let small = lower(&path);
    let holds = |hints: &[String]| hints.iter().any(|hint| small.contains(hint.as_str()));
    if holds(&KINDS.benchmark_paths) {
        return Some("benchmark".into());
    }
    if holds(&KINDS.log_paths) {
        return Some("log".into());
    }
    if hinted.as_ref().is_some_and(|kind| kind != "doc") {
        return hinted;
    }
    let path = path.split(['?', '#']).next().unwrap_or_default();
    let name = path
        .split('/')
        .rfind(|part| !part.is_empty() && *part != ".");
    let suffix = name.and_then(|name| {
        let (stem, _) = name.rsplit_once('.')?;
        (!stem.is_empty()).then(|| lower(&name[stem.len()..]))
    });
    let kind = suffix.and_then(|suffix| KINDS.by_extension.get(&suffix));
    Some(kind.cloned().unwrap_or_else(|| "doc".into()))
}

/// Which part of its source a document is.
fn support_span(new: &NewDocument, metadata: &Map<String, Value>, total: usize) -> Option<String> {
    if let Some(span) = given(metadata, "support_span") {
        return Some(span);
    }
    let value = |name: &str| metadata.get(name).filter(|v| !v.is_null()).map(py_str);
    let range = |label: &str, start: &str, end: &str| {
        Some(format!("{label}:{}-{}", value(start)?, value(end)?))
    };
    let stated = range("lines", "line_start", "line_end")
        .or_else(|| value("page").map(|page| format!("page:{page}")))
        .or_else(|| range("pages", "page_start", "page_end"))
        .or_else(|| range("chars", "char_start", "char_end"))
        .or_else(|| range("bytes", "byte_start", "byte_end"))
        .or_else(|| range("time_ms", "start_ms", "end_ms"))
        .or_else(|| range("time_s", "start_s", "end_s"))
        .or_else(|| range("time", "start_ts", "end_ts"));
    if stated.is_some() {
        return stated;
    }
    let number = new.tags.sequence_index.filter(|index| *index >= 0)? + 1;
    let fragment = if new.is_fragment { ":fragment" } else { "" };
    match total {
        2.. => Some(format!("chunk:{number}/{total}{fragment}")),
        _ => new.is_fragment.then(|| format!("chunk:{number}{fragment}")),
    }
}

/// `apply_metadata_hints`: what the caller says about the source. `total` is
/// how many blocks it was cut into.
pub fn apply_metadata(
    new: &mut NewDocument,
    metadata: &Map<String, Value>,
    content_type: &str,
    total: usize,
) {
    let word = |name: &str| given(metadata, name).map(|s| lower(strip(&s)));
    new.repo_root = given(metadata, "repo_root");
    new.mtime = number(metadata.get("mtime"));
    new.content_hash = given(metadata, "content_hash");
    new.observed_at = number(metadata.get("observed_at"));
    new.last_verified_at = number(metadata.get("last_verified_at"));
    let stated = given(metadata, "source_kind").and_then(|kind| hinted_kind(&kind));
    new.source_kind = stated.or_else(|| hinted_kind(content_type));
    new.volatility_class = word("volatility_class");
    new.authority_class = word("authority_class");
    new.support_span = support_span(new, metadata, total);
}

/// `apply_provenance`: fills in what is still open.
pub fn apply_provenance(new: &mut NewDocument, content_type: &str, now: f64) {
    let source = new.source_id.as_deref().filter(|s| !s.is_empty());
    if source.is_none() && content_type.is_empty() {
        return;
    }
    let seen = new.observed_at.unwrap_or(now);
    if new.source_kind.is_none() {
        new.source_kind = kind_of(source, content_type);
    }
    let kind = new.source_kind.as_deref().unwrap_or_default();
    let by_kind = |table: &HashMap<String, String>, default: &str| {
        table.get(kind).map_or(default, String::as_str).to_string()
    };
    new.volatility_class
        .get_or_insert_with(|| by_kind(&KINDS.volatility, "medium"));
    new.authority_class
        .get_or_insert_with(|| by_kind(&KINDS.authority, "primary"));
    new.observed_at.get_or_insert(seen);
    new.last_verified_at.get_or_insert(seen);
}
