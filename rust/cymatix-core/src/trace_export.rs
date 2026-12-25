//! Packet traces that may leave this computer (`telemetry/trace_export.py`).
//!
//! Every hash and id is hashed again under a key that is made for one export
//! and kept nowhere, so two exports cannot be brought together. Raw texts are
//! refused, and what looks like a secret stops the export.

use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

use hmac::{Hmac, Mac};
use regex::Regex;
use serde_json::{json, Map, Value};
use sha2::Sha256;

use crate::signals::is_true;
use crate::trace::SCHEMA_VERSION;

const RECORDS: &str = "packets.jsonl";
const CHUNK_IDS: [&str; 5] = ["content_hash", "chunk_id", "doc_id", "gene_id", "parent_id"];

#[derive(Debug)]
pub enum ExportError {
    /// What was found is not for others, or nothing was found.
    Refused(String),
    Failed(String),
}

impl fmt::Display for ExportError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Refused(why) | Self::Failed(why) => f.write_str(why),
        }
    }
}

fn failed(e: impl fmt::Display) -> ExportError {
    ExportError::Failed(e.to_string())
}

/// Exports a folder of traces or one file, and returns how many records.
/// `write` turns a value into JSON on one line.
pub fn export(
    from: &Path,
    to: &Path,
    write: &dyn Fn(&Value) -> String,
) -> Result<usize, ExportError> {
    let files = sources(from)?;
    let mut key = [0; 32];
    getrandom::fill(&mut key).map_err(failed)?;
    let mut lines = Vec::new();
    for file in &files {
        let text = std::fs::read_to_string(file).map_err(failed)?;
        let name = name_of(file);
        for (at, line) in text.lines().enumerate() {
            if line.trim().is_empty() {
                continue;
            }
            let at = at + 1;
            let record = serde_json::from_str(line);
            let Value::Object(record) =
                record.map_err(|e| ExportError::Failed(format!("{name}:{at}: {e}")))?
            else {
                return Err(ExportError::Failed(format!("{name}:{at} is no record")));
            };
            if record.get("level").and_then(Value::as_str) != Some("metadata") {
                return Err(ExportError::Refused(format!(
                    "{name}:{at} is a full-level record; only metadata-level traces can be exported"
                )));
            }
            lines.push(write(&rekeyed(record, &key)));
        }
    }
    let found: Vec<&str> = lines.iter().flat_map(|line| secrets(line)).collect();
    if !found.is_empty() {
        let count = found.len();
        let kinds: std::collections::BTreeSet<_> = found.into_iter().collect();
        let kinds = Vec::from_iter(kinds).join(", ");
        // Python makes the folder before it looks.
        std::fs::create_dir_all(to).map_err(failed)?;
        return Err(ExportError::Refused(format!(
            "secret scan found {count} finding(s) ({kinds}); export aborted and no output written"
        )));
    }

    std::fs::create_dir_all(to).map_err(failed)?;
    let half = to.join(format!("{RECORDS}.tmp"));
    let text: String = lines.iter().flat_map(|line| [line, "\n"]).collect();
    let written = std::fs::write(&half, text);
    if let Err(e) = written.and_then(|()| std::fs::rename(&half, to.join(RECORDS))) {
        let _ = std::fs::remove_file(&half);
        return Err(failed(e));
    }
    let files: Vec<String> = files.iter().map(|file| name_of(file)).collect();
    let manifest = manifest(lines.len(), files);
    let manifest = serde_json::to_string_pretty(&manifest).map_err(failed)?;
    std::fs::write(to.join("manifest.json"), manifest + "\n").map_err(failed)?;
    Ok(lines.len())
}

fn name_of(file: &Path) -> String {
    let name = file.file_name().unwrap_or_default();
    name.to_string_lossy().into_owned()
}

/// The full files first, then the one still written to.
fn sources(from: &Path) -> Result<Vec<PathBuf>, ExportError> {
    if from.is_file() {
        return Ok(vec![from.to_path_buf()]);
    }
    let shown = from.display();
    if !from.is_dir() {
        let problem = format!("trace input not found: {shown}");
        return Err(ExportError::Refused(problem));
    }
    let entries = std::fs::read_dir(from).map_err(failed)?;
    let mut files: Vec<PathBuf> = entries
        .filter_map(|entry| Some(entry.ok()?.path()))
        .filter(|file| {
            let name = name_of(file);
            name.starts_with("packets-") && name.ends_with(".jsonl")
        })
        .collect();
    files.sort();
    files.extend(Some(from.join(RECORDS)).filter(|file| file.exists()));
    match files.is_empty() {
        true => Err(ExportError::Refused(format!(
            "no packets*.jsonl under {shown}"
        ))),
        false => Ok(files),
    }
}

// -- One record --------------------------------------------------------------

fn rekey(fields: &mut Map<String, Value>, names: &[&str], key: &[u8]) {
    for name in names {
        if let Some(Value::String(old)) = fields.get_mut(*name) {
            let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("any length is a key");
            mac.update(old.as_bytes());
            *old = format!("{:x}", mac.finalize().into_bytes());
        }
    }
}

fn rekeyed(mut record: Map<String, Value>, key: &[u8]) -> Value {
    record.shift_remove("prev_hash");
    record.shift_remove("query");
    record.shift_remove("args");
    let hashes = ["query_hash", "args_hash", "org_id", "session_id"];
    rekey(&mut record, &hashes, key);
    let mut chunks = record.get_mut("chunks").map(Value::take);
    for chunk in chunks.iter_mut().filter_map(Value::as_array_mut).flatten() {
        if let Some(chunk) = chunk.as_object_mut() {
            chunk.shift_remove("text");
            rekey(chunk, &CHUNK_IDS, key);
        }
    }
    let chunks = chunks.filter(is_true).unwrap_or_else(|| json!([]));
    record.insert("chunks".into(), chunks);
    if let Some(replay) = record.get_mut("replay").and_then(Value::as_object_mut) {
        for name in ["config_hash", "index_fingerprint"] {
            // An empty one stays empty.
            if replay.get(name).is_some_and(is_true) {
                rekey(replay, &[name], key);
            }
        }
    }
    if let Some(trace) = record.get_mut("trace").and_then(Value::as_object_mut) {
        rekey(trace, &["trace_id", "parent_span_id"], key);
    }
    record.into()
}

// -- Secrets -----------------------------------------------------------------

/// In Python's order: a kind and how it looks.
static SECRETS: LazyLock<Vec<(&str, Regex)>> = LazyLock::new(|| {
    let kinds = [
        ("aws_access_key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        (
            "github_token",
            r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b",
        ),
        (
            "generic_api_key",
            r#"(?i)\b(?:api[_-]?key|secret|token|passwd|password)\s*[=:]\s*['"]?[A-Za-z0-9_\-/+]{8,}"#,
        ),
        ("private_key", "-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        (
            "email",
            r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
        ),
        (
            "ipv4",
            r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b",
        ),
        ("url", r#"(?i)\b(?:https?|ftp|ssh)://[^\s"']+"#),
        (
            "hostname",
            r"(?i)\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|dev|co|ai|app|cloud|local|internal|corp|lan|edu|gov|info|biz|xyz)\b",
        ),
    ];
    kinds
        .map(|(kind, look)| (kind, Regex::new(look).expect("the patterns are fixed")))
        .into()
});

/// The kinds of what looks like a secret or an address in a text.
pub(crate) fn secrets(line: &str) -> Vec<&'static str> {
    let found = SECRETS.iter().flat_map(|(kind, look)| {
        let count = look.find_iter(line).count();
        std::iter::repeat_n(*kind, count)
    });
    found.collect()
}

// -- What was done -----------------------------------------------------------

fn manifest(count: usize, files: Vec<String>) -> Value {
    let decisions = [
        ("schema_version", "keep"),
        ("event", "keep"),
        ("level", "keep"),
        ("packet_id", "keep"),
        ("pipeline_request_id", "keep"),
        ("session_id", "rekey"),
        ("ts", "keep"),
        ("orphan", "keep"),
        ("tool_name", "keep"),
        ("args_hash", "rekey"),
        ("args_keys", "keep"),
        ("args", "drop"),
        ("org_id", "rekey"),
        ("query_hash", "rekey"),
        ("query_len_terms", "keep"),
        ("query", "drop"),
        ("replay.config_hash", "rekey"),
        ("replay.index_fingerprint", "rekey"),
        ("replay.doc_count", "keep"),
        ("replay.cymatix_version", "keep"),
        ("replay.git_sha", "keep"),
        ("chunks[].chunk_id", "rekey"),
        ("chunks[].doc_id", "rekey"),
        ("chunks[].gene_id", "rekey"),
        ("chunks[].parent_id", "rekey"),
        ("chunks[].content_hash", "rekey"),
        ("chunks[].text", "drop"),
        ("chunks[].rank", "keep"),
        ("chunks[].score", "keep"),
        ("chunks[].source_kind", "keep"),
        ("chunks[].lane_contribs", "keep"),
        ("chunks[].ingested_at", "keep"),
        ("verdict", "keep"),
        ("timing_ms", "keep"),
        ("timing_ms.stages", "keep"),
        ("timing_ms.signals", "keep"),
        ("pool", "keep"),
        ("trace.trace_id", "rekey"),
        ("trace.parent_span_id", "rekey"),
        ("trace.trace_flags", "keep"),
        ("prev_hash", "drop"),
    ];
    let decisions = decisions.map(|(field, what)| (field.to_string(), what.into()));
    json!({
        "schema_version": SCHEMA_VERSION,
        "record_count": count,
        "source_files": files,
        "rehashed_fields": [
            "query_hash", "args_hash", "org_id", "chunks[].content_hash", "session_id", "chunks[].chunk_id",
            "chunks[].doc_id", "chunks[].gene_id", "chunks[].parent_id", "trace.trace_id",
            "trace.parent_span_id", "replay.config_hash", "replay.index_fingerprint",
        ],
        "stripped_fields": ["query", "args", "chunks[].text"],
        "dropped_fields": ["prev_hash"],
        "field_decisions": Map::from_iter(decisions),
        "notes": [
            "hash chain dropped: not meaningful after re-keying",
            "hashes re-keyed under a one-time export key that is not stored",
        ],
        "outputs": [RECORDS],
        "parquet": PARQUET,
        "consent": CONSENT,
    })
}

pub const PARQUET: &str = "skipped (only the Python version writes it)";
pub const CONSENT: &str = "not_shareable";
