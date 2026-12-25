//! What a bug report says that may be shown to anybody.
//!
//! Nothing here blacks out private parts of a text. A value gets in only as a
//! number, as yes or no, as a word this file lists, or as a version, a commit,
//! a time or a packet id that looks exactly like one. Everything else becomes
//! a name such as `document-3`, which is the same wherever the same thing
//! occurs, or is left out. So a field nobody thought of is missing here, and
//! not given away.

use std::collections::{BTreeMap, HashMap};
use std::path::Path;
use std::sync::LazyLock;

use regex::Regex;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Map, Value};

use crate::bed;
use crate::config::{Config, ConfigError, COMBINATORS, QUERY_CLASSES};
use crate::pytext::round_to;
use crate::schema;
use crate::sidecars;
use crate::store::{Store, StoreError};
use crate::trace_export::secrets;

// -- Words -------------------------------------------------------------------

const TIERS: &[&str] = &[
    "tag_exact",
    "tag_prefix",
    "fts5",
    "lex_anchor",
    "filename_anchor",
    "harmonic",
    "sr",
    "entity_graph",
    "authority",
    "access_rate",
    "party_attr",
    "cymatics",
    "harmonic_bin",
    "ray_trace",
    "pki",
    "splade",
    "dense",
    "sema_boost",
    "sema_cold",
];

/// The parts of an answer that are timed, in both versions.
const STAGES: &[&str] = &[
    "classify",
    "extract",
    "express",
    "rerank",
    "splice",
    "assemble",
    "persist",
    "tail_writes",
    "delivery_lookup",
    "delivery_log",
    "cwola",
];

/// The parts of a search that are timed and are no tier.
const SIGNALS: &[&str] = &[
    "publish_scores",
    "tier_telemetry",
    "coverage_tiebreak",
    "fusion_prep",
    "rerank_combine",
    "rrf_telemetry",
    "xenc_passes",
    "xenc_rerank",
    "hebbian",
    "body_fetch",
    "coact_expand",
    "pool_total",
];

const REASONS: &[&str] = &[
    "abstain",
    "denatured",
    "no_promoter_match",
    "sparse",
    "superseded",
    "stale",
    "unverified",
    "cold",
    "none",
];

/// A document's kind can also be whatever a caller made up.
const KINDS: &[&str] = &[
    "code",
    "config",
    "doc",
    "log",
    "db",
    "benchmark",
    "tool_output",
    "session_note",
    "user_assertion",
    "html",
    "pdf",
    "office",
    "spreadsheet",
    "image",
    "audio",
    "video",
    "transcript",
];

const LABELS: &[&str] = &[
    "indirect_prompt_injection",
    "control_tag_forgery",
    "rbac_leak",
    "corpus_poisoning",
    "data_exfiltration",
    "benign",
];

const HEALTH: &[&str] = &["aligned", "sparse", "denatured", "stale", "abstain"];

/// Settings that are one of a few words. Of every other text the report says
/// only whether it was changed.
const CHOICES: &[(&str, &[&str])] = &[
    (
        "ribosome.backend",
        &["none", "litellm", "deberta", "ollama", "claude"],
    ),
    ("ribosome.device", &["auto", "cuda", "cpu", "mps", "rocm"]),
    (
        "budget.decoder_mode",
        &["full", "condensed", "minimal", "none", "moe"],
    ),
    ("budget.wire_format", &["legacy", "canonical"]),
    (
        "genome.synchronous",
        &["OFF", "NORMAL", "FULL", "EXTRA", "off", "normal", "full"],
    ),
    ("ingestion.backend", &["cpu", "ollama", "hybrid"]),
    ("ingestion.tagger_impl", &["rules", "spacy"]),
    (
        "context.fingerprint_mode_profile",
        &["fast", "balanced", "quality"],
    ),
    ("context.freshness_basis", &["clock", "source"]),
    ("cymatics.distance_metric", &["cosine", "w1"]),
    ("retrieval.fusion_mode", &["rrf", "additive"]),
    ("retrieval.rerank_combinator", &COMBINATORS),
    ("retrieval.rerank_combinator_by_class", &COMBINATORS),
    ("retrieval.blend_mode", &["scale_relative", "off", "legacy"]),
    (
        "retrieval.doc_type_boost_mode",
        &["additive", "rank", "off"],
    ),
    (
        "retrieval.rerank_model",
        &["coverage", "cross-encoder/ms-marco-MiniLM-L-6-v2"],
    ),
    ("retrieval.rerank_pair_text", &["summary", "query_window"]),
    ("retrieval.tantivy_schema", &["v1", "v2"]),
    ("abstain.mode", &["global", "per_class"]),
    ("know.model", &["legacy", "lanes"]),
    ("trace.level", &["off", "metadata", "full"]),
    (
        "telemetry.logs_level",
        &["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    ),
];

/// Variables that change what Cymatix does. The report names those that are
/// set, and never says to what.
const VARIABLES: &[&str] = &[
    "CYMATIX_ABSTAIN_DISABLE",
    "CYMATIX_ADMIN_TOKEN",
    "CYMATIX_AGENT",
    "CYMATIX_AGENT_KIND",
    "CYMATIX_BUDGET_ZONE",
    "CYMATIX_BUILD_SIDECARS",
    "CYMATIX_CALLER_MODEL_CLASS",
    "CYMATIX_CONFIG",
    "CYMATIX_DEFER_INDEXES",
    "CYMATIX_DEVICE",
    "CYMATIX_DISABLE_LEARN",
    "CYMATIX_ENCODER_URL",
    "CYMATIX_EXPANSION_RANK",
    "CYMATIX_FILING_SCOPE",
    "CYMATIX_FTS_DF_CAP",
    "CYMATIX_GENOME_PATH",
    "CYMATIX_LANE",
    "CYMATIX_LAUNCHER_URL",
    "CYMATIX_LAYERED_FINGERPRINTS",
    "CYMATIX_LEAN_INDEXES",
    "CYMATIX_MCP_FULL",
    "CYMATIX_MCP_HTTP_TOKEN",
    "CYMATIX_MCP_TIMEOUT",
    "CYMATIX_MCP_URL",
    "CYMATIX_ORG",
    "CYMATIX_OTEL_ENABLED",
    "CYMATIX_OTEL_ENDPOINT",
    "CYMATIX_PARTY",
    "CYMATIX_PARTY_ID",
    "CYMATIX_PIPELINE_RING",
    "CYMATIX_SERVER_MAX_REQUEST_BYTES",
    "CYMATIX_SERVER_PORT",
    "CYMATIX_SERVER_RATE_LIMIT_RPM",
    "CYMATIX_SERVER_REQUIRE_AUTH",
    "CYMATIX_SERVER_UPSTREAM",
    "CYMATIX_SQLITE_CACHE_SIZE",
    "CYMATIX_SQLITE_MMAP_SIZE",
    "CYMATIX_STAGE_DUMP",
    "CYMATIX_STATUS_URL",
    "CYMATIX_STORE_PATH",
    "CYMATIX_TAGGER_IMPL",
    "CYMATIX_TAGIDX",
    "CYMATIX_TAG_CLEAN_FASTPATH",
    "CYMATIX_TANTIVY",
    "CYMATIX_TEST_NOW",
    "CYMATIX_TIGHT_PACKET",
    "CYMATIX_TRACE_ENABLED",
    "CYMATIX_TRACE_LEVEL",
    "CYMATIX_TRACE_PATH",
    "CYMATIX_USER",
    "CYMATIX_WALKING_TIEBREAK",
    "TYPESAFE_API_KEY",
];

/// What logs are searched for. A line of a log is a free text, so the report
/// has these words of ours and how often they occur, never a line.
const KNOWN: &[&str] = &[
    // SQLite and the system.
    "database is locked",
    "database table is locked",
    "database disk image is malformed",
    "file is not a database",
    "disk I/O error",
    "database or disk is full",
    "attempt to write a readonly database",
    "unable to open database file",
    "no such table",
    "no such column",
    "UNIQUE constraint failed",
    "FOREIGN KEY constraint failed",
    "too many SQL variables",
    "No space left on device",
    "Permission denied",
    "Access is denied",
    "Too many open files",
    "Address already in use",
    "Only one usage of each socket address",
    "Connection refused",
    "actively refused",
    "timed out",
    "out of memory",
    // This version.
    "a question crashed",
    "a question failed",
    "a write crashed; nothing of it was stored",
    "a write in the background failed",
    "a write in the background was dropped",
    "a chat could not be written",
    "finding context for a chat failed",
    "reading the settings again crashed",
    "the settings stay as they were",
    "an ingest failed",
    "could not ingest",
    "full-text index failed, searching with SQLite",
    "full-text search failed",
    "tag index not used, searching with SQL",
    "was not built",
    "is missing until the store is opened again",
    "the folder sync failed",
    "the folder sync is off",
    "the model server failed",
    "the model server broke off its reply",
    "the store was not swapped",
    "the old store is still in use by a request",
    "the upkeep of the store failed",
    "a checkpoint failed",
    "closing the store took too long",
    "stopped before every open request was answered",
    "could not count the documents",
    "a packet was not traced",
    "a trace was not written",
    "traces come in faster than they are written",
    "ignoring the store settings",
    "could not be started again",
    "does not answer yet",
    "panicked at",
    // Python.
    "Exception in ASGI application",
    "Admin reload complete",
    "VACUUM failed",
    "genome stats failed",
    "packet trace emit failed",
    "trace write failed",
    "tantivy sidecar build failed",
    "tagidx sidecar build failed",
    "sync: ingest failed",
    "swap-db failed",
    "OperationalError",
    "DatabaseError",
    "IntegrityError",
    "MemoryError",
    "RecursionError",
    "KeyError",
    "TypeError",
    "ValueError",
    "AttributeError",
    "ModuleNotFoundError",
    "UnicodeDecodeError",
];

/// The word as this file has it, if it is one of them.
fn word(value: &Value, known: &[&'static str]) -> Option<&'static str> {
    let text = value.as_str()?;
    known.iter().find(|word| **word == text).copied()
}

fn word_or_other(value: &Value, known: &[&'static str]) -> Value {
    match value {
        Value::Null => Value::Null,
        value => word(value, known).unwrap_or("other").into(),
    }
}

fn number(value: &Value) -> Value {
    match value {
        Value::Number(_) => value.clone(),
        _ => Value::Null,
    }
}

fn looks(value: &Value, how: &LazyLock<Regex>) -> Value {
    match value.as_str().filter(|text| how.is_match(text)) {
        Some(_) => value.clone(),
        None => Value::Null,
    }
}

static VERSION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:rs-)?\d{1,5}\.\d{1,5}\.\d{1,7}(?:(?:\.dev|\.post|-?rc|a|b)\d{1,4})?$")
        .expect("a fixed pattern")
});
static COMMIT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("^[0-9a-f]{7,40}$").expect("a fixed pattern"));
static PACKET_ID: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("^[0-7][0-9A-HJKMNP-TV-Z]{25}$").expect("a fixed pattern"));
static TIME: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)?$")
        .expect("a fixed pattern")
});

pub fn version(value: &Value) -> Value {
    looks(value, &VERSION)
}

/// Only numbers, and only under these names.
fn numbers(value: &Value, names: &[&[&'static str]]) -> Map<String, Value> {
    let fields = value.as_object().into_iter().flatten();
    let known = fields.filter_map(|(name, value)| {
        let mut all = names.iter().copied().flatten();
        let name = all.find(|known| *known == name)?;
        value.is_number().then(|| (name.to_string(), value.clone()))
    });
    known.collect()
}

/// Which of our known problems this is about.
pub fn known_problem(text: &str) -> &'static str {
    let found = KNOWN.iter().find(|known| text.contains(**known));
    found.unwrap_or(&"another problem")
}

// -- The computer and the settings -------------------------------------------

/// The versions as the system tells them, such as `11` and `26300`.
pub fn system(os_version: Option<String>, kernel: Option<String>) -> Value {
    let cpus = std::thread::available_parallelism();
    // Some Linux systems put a name of their own behind the number.
    let number = |text: String| {
        let is_part = |c: char| c.is_ascii_digit() || c == '.';
        let end = text.find(|c| !is_part(c)).unwrap_or(text.len());
        let parts: Vec<&str> = text[..end].split('.').take(3).collect();
        parts.join(".")
    };
    json!({
        "os": std::env::consts::OS,
        "os_version": os_version.map(number),
        "kernel": kernel.map(number),
        "arch": std::env::consts::ARCH,
        "cpus": cpus.map(|n| n.get()).ok(),
    })
}

pub fn program() -> Value {
    json!({
        "name": "cymatix-rs",
        "version": env!("CARGO_PKG_VERSION"),
        "commit": option_env!("CYMATIX_BUILD_COMMIT"),
    })
}

pub fn variables(env: &dyn Fn(&str) -> Option<String>) -> Vec<&'static str> {
    let is_set = |name: &&str| env(name).is_some_and(|value| !value.is_empty());
    VARIABLES.iter().copied().filter(is_set).collect()
}

/// What is wrong with settings that cannot be loaded. The message itself can
/// quote them.
pub fn settings_problem(error: &ConfigError) -> &'static str {
    match error {
        ConfigError::Unsupported(_) => "a setting this version does not have",
        ConfigError::Invalid(text) if text.contains("is not valid TOML") => "not valid TOML",
        ConfigError::Invalid(text) if text.starts_with("cannot read") => "cannot be read",
        ConfigError::Invalid(_) => "a setting with a wrong value",
    }
}

/// The settings of this program or of a running server, as
/// [`Config::shown`] gives them.
pub fn settings(config: &Value) -> Value {
    let usual = json!(Config::default());
    let mut out = Map::new();
    for (section, usual) in usual.as_object().into_iter().flatten() {
        let Some(value) = config.get(section) else {
            continue;
        };
        let shown = match section.as_str() {
            "lanes" => lanes(value),
            "synonym_map" | "retrieval_profiles" => entries(value),
            _ => setting(section, value, usual),
        };
        out.insert(section.clone(), shown);
    }
    out.into()
}

fn entries(value: &Value) -> Value {
    let count = match value {
        Value::Array(items) => items.len(),
        Value::Object(fields) => fields.len(),
        _ => 0,
    };
    match count {
        1 => "1 entry".into(),
        n => format!("{n} entries").into(),
    }
}

fn setting(path: &str, value: &Value, usual: &Value) -> Value {
    match value {
        Value::Null | Value::Bool(_) | Value::Number(_) => value.clone(),
        Value::String(text) => {
            let choices = CHOICES.iter().find(|(name, _)| *name == path);
            match choices.and_then(|(_, words)| word(value, words)) {
                Some(word) => word.into(),
                None if value == usual => "(default)".into(),
                None if text.is_empty() => "(empty)".into(),
                None => "(changed)".into(),
            }
        }
        Value::Array(items) if items.iter().all(Value::is_number) => value.clone(),
        value if value.is_array() && value == usual => "(default)".into(),
        Value::Array(_) => entries(value),
        Value::Object(fields) if path.ends_with("_by_class") || path.ends_with("per_class") => {
            let known = fields.iter().filter_map(|(name, value)| {
                let class = QUERY_CLASSES.iter().find(|class| *class == name)?;
                Some((class.to_string(), class_setting(path, value)))
            });
            let mut known: Map<String, Value> = known.collect();
            let others = fields.len() - known.len();
            if others > 0 {
                known.insert("(others)".into(), others.into());
            }
            known.into()
        }
        // Of these the names are free as well.
        Value::Object(_) if path == "budget.decoder_mode_overrides" => entries(value),
        Value::Object(fields) => {
            let usual = usual.as_object().into_iter().flatten();
            let known = usual.filter_map(|(name, usual)| {
                let shown = setting(&format!("{path}.{name}"), fields.get(name)?, usual);
                Some((name.clone(), shown))
            });
            known.collect::<Map<_, _>>().into()
        }
    }
}

fn class_setting(path: &str, value: &Value) -> Value {
    const FLOORS: [&str; 4] = ["abstain_top", "focused_top", "tight_top", "foveated_alpha"];
    match value {
        Value::Object(_) => numbers(value, &[&FLOORS]).into(),
        value => setting(path, value, &Value::Null),
    }
}

fn lanes(value: &Value) -> Value {
    let lanes = value.as_array().map_or(&[][..], Vec::as_slice);
    let shown = lanes.iter().enumerate().map(|(n, lane)| {
        let is_set = |name: &str| lane[name].as_str().is_some_and(|text| !text.is_empty());
        let runs = match () {
            () if is_set("python_executable") || is_set("engine_path") => "python",
            () if is_set("program") => "another program",
            () => "this program",
        };
        json!({
            "lane": format!("lane-{}", n + 1),
            "port": number(&lane["port"]),
            "autostart": lane["autostart"].as_bool(),
            "runs": runs,
        })
    });
    shown.collect()
}

/// The names of the settings that are not the same in both.
pub fn differences(a: &Value, b: &Value) -> Vec<String> {
    let mut found = Vec::new();
    for (section, a) in a.as_object().into_iter().flatten() {
        let Some(b) = b.get(section) else { continue };
        match (a.as_object(), b.as_object()) {
            (Some(fields), Some(others)) => {
                for (name, value) in fields {
                    if others.get(name).is_some_and(|other| other != value) {
                        found.push(format!("{section}.{name}"));
                    }
                }
            }
            _ if a != b => found.push(section.clone()),
            _ => {}
        }
    }
    found
}

// -- The store ---------------------------------------------------------------

/// How large the store is, whether it is whole, and how it was made. Reads
/// only, and never creates one.
pub fn store(path: &Path, config: &Config) -> Value {
    if !path.is_file() {
        return json!({ "problem": "there is no store" });
    }
    look_at(path, config).unwrap_or_else(|e| {
        let text = e.to_string();
        json!({ "problem": known_problem(&text) })
    })
}

fn look_at(path: &Path, config: &Config) -> Result<Value, StoreError> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(path, flags)?;
    conn.busy_timeout(std::time::Duration::from_secs(5))?;
    let missing = schema::missing(&conn)?;
    let count = |sql: &str| conn.query_row(sql, [], |row| row.get::<_, i64>(0)).ok();
    let size = |ending: &str| {
        let mut name = path.as_os_str().to_owned();
        name.push(ending);
        std::fs::metadata(name).map(|file| file.len()).ok()
    };
    let journal: String = conn.query_row("PRAGMA journal_mode", [], |row| row.get(0))?;
    let mut out = json!({
        "bytes": size(""),
        "bytes_not_yet_moved_in": size("-wal"),
        "documents": count("SELECT COUNT(*) FROM genes"),
        "by_tier": {
            "open": count("SELECT COUNT(*) FROM genes WHERE chromatin = 0"),
            "normal": count("SELECT COUNT(*) FROM genes WHERE chromatin = 1"),
            "compacted": count("SELECT COUNT(*) FROM genes WHERE chromatin = 2"),
        },
        "missing_tables": missing.tables,
        "missing_indexes": missing.others,
        "sqlite": rusqlite::version(),
        "journal_mode": word_or_other(&journal.into(), &["wal", "delete", "truncate", "memory", "off", "persist"]),
        "page_size": count("PRAGMA page_size"),
        "pages": count("PRAGMA page_count"),
        "free_pages": count("PRAGMA freelist_count"),
    });
    out["answers_so_far"] = answers(&conn).unwrap_or_default().into();
    drop(conn);
    let bed = bed::describe(path, false)?;
    out["documents_in_the_text_index"] = number(&bed["live_fts_count"]);
    let events = bed["events"].as_array().map_or(&[][..], Vec::as_slice);
    let last = events[events.len().saturating_sub(10)..].iter();
    out["history"] = last.map(event).collect();
    // Whether the searches use the fast indexes beside the store.
    match Store::open(path, config).and_then(|store| sidecars::status(&store.reader()?, config)) {
        Ok((tags, text)) => out["fast_indexes"] = json!({"tags": tags, "text": text}),
        Err(e) => out["fast_indexes"] = json!({"problem": known_problem(&e.to_string())}),
    }
    Ok(out)
}

fn event(event: &Value) -> Value {
    const EVENTS: [&str; 6] = ["build", "ingest", "migrate", "compact", "backfill", "stamp"];
    json!({
        "event": word_or_other(&event["event"], &EVENTS),
        "at": looks(&event["at_utc"], &TIME),
        "version": version(&event["cymatix_version"]),
        "commit": looks(&event["git_sha"], &COMMIT),
        "documents": number(&event["gene_count"]),
        "ingest_c": number(&event["ingest_c"]),
    })
}

/// How well the answers so far were grounded, by the store's own log.
fn answers(conn: &Connection) -> rusqlite::Result<Map<String, Value>> {
    let mut found = conn.prepare("SELECT status, COUNT(*) FROM health_log GROUP BY status")?;
    let mut rows = found.query([])?;
    let mut counts: BTreeMap<&str, i64> = BTreeMap::new();
    while let Some(row) = rows.next()? {
        let status: Option<String> = row.get(0)?;
        let status = word(&json!(status), HEALTH).unwrap_or("other");
        *counts.entry(status).or_default() += row.get::<_, i64>(1)?;
    }
    let counts = counts.into_iter();
    Ok(counts.map(|(name, n)| (name.into(), n.into())).collect())
}

// -- Traces ------------------------------------------------------------------

/// Gives everything that must not be told a name, always the same one.
#[derive(Default)]
pub struct Names {
    given: HashMap<(&'static str, String), usize>,
    counts: HashMap<&'static str, usize>,
}

impl Names {
    fn name(&mut self, kind: &'static str, value: &Value) -> Value {
        let text = match value {
            Value::Null => return Value::Null,
            Value::String(text) if text.is_empty() => return Value::Null,
            Value::String(text) => text.clone(),
            other => other.to_string(),
        };
        let count = self.counts.entry(kind).or_default();
        let n = *self.given.entry((kind, text)).or_insert_with(|| {
            *count += 1;
            *count
        });
        format!("{kind}-{n}").into()
    }

    fn knows(&self, kind: &'static str, value: &Value) -> bool {
        let text = value.as_str().unwrap_or_default();
        self.given.contains_key(&(kind, text.to_string()))
    }
}

/// Records of either version, the oldest first.
pub fn records<'a>(records: impl IntoIterator<Item = &'a Value>) -> Vec<Value> {
    let mut names = Names::default();
    records
        .into_iter()
        .map(|one| record(one, &mut names))
        .collect()
}

fn record(from: &Value, names: &mut Names) -> Value {
    let event = word_or_other(&from["event"], &["packet", "action", "label"]);
    let mut out = json!({
        "event": event,
        "packet_id": null,
        "at": number(&from["ts"]),
        "level": word_or_other(&from["level"], &["metadata", "full"]),
        "session": names.name("session", &from["session_id"]),
    });
    if event == "packet" {
        // The server made this one.
        out["packet_id"] = looks(&from["packet_id"], &PACKET_ID);
        names.name("packet", &from["packet_id"]);
        packet(from, &mut out, names);
        return out;
    }
    // Here it can be what a caller sent.
    if names.knows("packet", &from["packet_id"]) {
        out["packet_id"] = looks(&from["packet_id"], &PACKET_ID);
    }
    if event == "action" {
        out["tool"] = names.name("tool", &from["tool_name"]);
        out["arguments"] = from["args_keys"].as_array().map(Vec::len).into();
        out["belongs_to_no_packet"] = from["orphan"].as_bool().into();
    } else if event == "label" {
        let labels = from["labels"].as_array().into_iter().flatten();
        out["labels"] = labels.map(|label| word_or_other(label, LABELS)).collect();
        out["confidence"] = number(&from["confidence"]);
    }
    out
}

fn packet(from: &Value, out: &mut Value, names: &mut Names) {
    out["question"] = names.name("question", &from["query_hash"]);
    out["words_in_the_question"] = number(&from["query_len_terms"]);
    if let Some(org) = from.get("org_id") {
        out["org"] = names.name("org", org);
    }
    let chunks = from["chunks"].as_array().into_iter().flatten();
    let documents = chunks.map(|chunk| {
        json!({
            "rank": number(&chunk["rank"]),
            "document": names.name("document", &chunk["chunk_id"]),
            "text": names.name("text", &chunk["content_hash"]),
            "score": number(&chunk["score"]),
            "kind": word_or_other(&chunk["source_kind"], KINDS),
            "tiers": numbers(&chunk["lane_contribs"], &[TIERS]),
        })
    });
    out["documents"] = documents.collect();
    let verdict = &from["verdict"];
    out["verdict"] = json!({
        "kind": word_or_other(&verdict["kind"], &["know", "miss", "abstain"]),
        "reason": word_or_other(&verdict["reason"], REASONS),
        "confidence": number(&verdict["confidence"]),
    });
    let timing = &from["timing_ms"];
    out["ms"] = json!({
        "total": number(&timing["total"]),
        "stages": numbers(&timing["stages"], &[STAGES]),
        "searches": numbers(&timing["signals"], &[TIERS, SIGNALS]),
    });
    out["found_by"] = numbers(&from["pool"], &[TIERS, SIGNALS]).into();
    let replay = &from["replay"];
    out["store"] = json!({
        "state": names.name("state", &replay["index_fingerprint"]),
        "documents": number(&replay["doc_count"]),
    });
    out["settings"] = names.name("settings", &replay["config_hash"]);
    out["version"] = version(&replay["cymatix_version"]);
    out["commit"] = looks(&replay["git_sha"], &COMMIT);
}

/// How many packets there were, how long they took and how they ended.
pub fn packets(records: &[Value]) -> Value {
    let packets = records.iter().filter(|record| record["event"] == "packet");
    let (mut count, mut took) = (0, Vec::new());
    let mut verdicts: BTreeMap<String, i64> = BTreeMap::new();
    for packet in packets {
        count += 1;
        took.extend(packet["timing_ms"]["total"].as_f64());
        let verdict = &packet["verdict"];
        let kind = word(&verdict["kind"], &["know", "miss", "abstain"]).unwrap_or("other");
        let name = match word(&verdict["reason"], REASONS) {
            Some(reason) => format!("{kind}: {reason}"),
            None => kind.into(),
        };
        *verdicts.entry(name).or_default() += 1;
    }
    json!({"count": count, "total_ms": spread(took), "verdicts": verdicts})
}

fn spread(mut all: Vec<f64>) -> Value {
    all.sort_by(f64::total_cmp);
    let Some(most) = all.last() else {
        return Value::Null;
    };
    let share = |part: f64| {
        let at = (all.len() as f64 * part).ceil() as usize;
        round_to(all[at.clamp(1, all.len()) - 1], 2)
    };
    json!({"median": share(0.5), "p95": share(0.95), "max": round_to(*most, 2)})
}

/// The last timed parts, as `/debug/pipeline/recent` gives them.
pub fn stages(events: &Value) -> Value {
    let mut took: BTreeMap<&str, Vec<f64>> = BTreeMap::new();
    for event in events.as_array().into_iter().flatten() {
        if let (Some(stage), Some(ms)) = (word(&event["stage"], STAGES), event["ms"].as_f64()) {
            took.entry(stage).or_default().push(ms);
        }
    }
    let took = took.into_iter();
    let shown: Map<String, Value> = took
        .map(|(stage, all)| (stage.into(), spread(all)))
        .collect();
    shown.into()
}

// -- Logs --------------------------------------------------------------------

/// How often known problems occur in a log, and how many errors and warnings
/// it has.
pub fn log(text: &str) -> Value {
    static START: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"^\[?(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)[\d,.]*Z?\]?\s+(?:(ERROR|WARN|CRITICAL)|[\w.:]+\s+(ERROR|WARN|CRITICAL))?",
        )
        .expect("a fixed pattern")
    });
    let mut levels = json!({"error": 0, "warning": 0});
    let mut found: BTreeMap<usize, (i64, Option<String>)> = BTreeMap::new();
    let mut time = None;
    for line in text.lines() {
        let start = START.captures(line);
        if let Some(start) = &start {
            time = Some(format!("{} {}", &start[1], &start[2]));
        }
        let level = start.as_ref().and_then(|s| s.get(3).or(s.get(4)));
        let level = level.map_or(line, |level| level.as_str());
        if level.starts_with("ERROR") || level.starts_with("CRITICAL") {
            levels["error"] = (levels["error"].as_i64().unwrap_or(0) + 1).into();
        } else if level.starts_with("WARN") {
            levels["warning"] = (levels["warning"].as_i64().unwrap_or(0) + 1).into();
        }
        for (at, known) in KNOWN.iter().enumerate() {
            if line.contains(known) {
                let seen = found.entry(at).or_default();
                *seen = (seen.0 + 1, time.clone());
            }
        }
    }
    let known = found.into_iter().map(|(at, (times, last))| {
        // `None` when the log has no times.
        json!({"what": KNOWN[at], "times": times, "last": last})
    });
    json!({
        "bytes_read": text.len(),
        "levels": levels,
        "known": known.collect::<Vec<_>>(),
    })
}

// -- The last look -----------------------------------------------------------

/// Looks over a finished report for what an address or a key looks like. There
/// can be none by the rules of this file, so a report that has one is wrong
/// and must not be written.
pub fn check(text: &str) -> Result<(), String> {
    let found = secrets(text);
    match found.first() {
        None => Ok(()),
        Some(kind) => Err(format!(
            "the report would hold what looks like a private value ({kind}), so it was not written; \
             please tell us that this happened"
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_record_of_python_is_told_without_its_texts() {
        // Every free text is one that must not come through.
        let packet = json!({
            "schema_version": "0", "event": "packet", "packet_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
            "pipeline_request_id": "PRIVATE-1", "session_id": "PRIVATE-2", "ts": 1.5, "level": "full",
            "query": "PRIVATE-3", "query_hash": "PRIVATE-4", "query_len_terms": 3, "org_id": "PRIVATE-5",
            "replay": {"index_fingerprint": "PRIVATE-6", "doc_count": 9, "config_hash": "PRIVATE-7",
                       "cymatix_version": "0.15.0", "git_sha": "PRIVATE-8"},
            "chunks": [{"chunk_id": "PRIVATE-9", "doc_id": "PRIVATE-9", "content_hash": "PRIVATE-10",
                        "rank": 1, "score": 2.5, "source_kind": "PRIVATE-11", "text": "PRIVATE-12",
                        "lane_contribs": {"fts5": 1.5, "PRIVATE-13": 1.0, "tag_exact": "PRIVATE-14"}}],
            "verdict": {"kind": "miss", "reason": "PRIVATE-15"},
            "timing_ms": {"total": 12.5, "stages": {"classify": 0.5, "PRIVATE-16": 1},
                          "signals": {"fts5": 5.0, "body_fetch": 1.0}},
            "pool": {"fts5": 190, "pool_total": 205, "PRIVATE-17": 3},
            "trace": {"trace_id": "PRIVATE-18"}, "prev_hash": "PRIVATE-19", "extra": "PRIVATE-20",
        });
        let action = json!({
            "event": "action", "packet_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "session_id": "PRIVATE-2",
            "tool_name": "PRIVATE-21", "args_keys": ["PRIVATE-22"], "args": "PRIVATE-23", "orphan": false,
        });
        // A caller can send any packet id, also one that only looks like one.
        let stranger = json!({"event": "action", "packet_id": "0PR1VATEPR1VATEPR1VATEPR1V"});
        let label = json!({
            "event": "label", "packet_id": "PRIVATE-24", "labels": ["benign", "PRIVATE-25"],
            "evidence": {"reason": "PRIVATE-26"}, "label_source": "PRIVATE-27", "confidence": 0.5,
        });
        let odd =
            json!({"event": "PRIVATE-28", "session_id": {"PRIVATE-29": 1}, "ts": "PRIVATE-30"});
        let shown = records([&packet, &action, &stranger, &label, &odd]);
        let text = json!(shown).to_string();
        assert!(
            !text.contains("PRIVATE") && !text.contains("PR1VATE"),
            "{text}"
        );
        assert_eq!(shown[0]["documents"][0]["tiers"], json!({"fts5": 1.5}));
        assert_eq!(shown[0]["documents"][0]["kind"], "other");
        assert_eq!(shown[0]["ms"]["stages"], json!({"classify": 0.5}));
        assert_eq!(
            shown[0]["ms"]["searches"],
            json!({"fts5": 5.0, "body_fetch": 1.0})
        );
        assert_eq!(
            shown[0]["found_by"],
            json!({"fts5": 190, "pool_total": 205})
        );
        assert_eq!(shown[0]["version"], "0.15.0");
        assert_eq!(shown[1]["session"], shown[0]["session"]);
        assert_eq!(shown[1]["packet_id"], shown[0]["packet_id"]);
        assert_eq!(shown[2]["packet_id"], Value::Null);
        assert_eq!(shown[3]["labels"], json!(["benign", "other"]));
    }

    /// Puts a private text wherever the settings have a text, and private
    /// names where names are free.
    fn spoiled(value: &Value) -> Value {
        match value {
            Value::String(_) => "PRIVATE".into(),
            Value::Array(items) if items.iter().any(Value::is_number) => value.clone(),
            Value::Array(_) => json!(["PRIVATE", {"PRIVATE": "PRIVATE"}]),
            Value::Object(fields) => {
                let mut fields: Map<String, Value> = fields
                    .iter()
                    .map(|(name, value)| (name.clone(), spoiled(value)))
                    .collect();
                fields.insert("PRIVATE".into(), "PRIVATE".into());
                fields.into()
            }
            other => other.clone(),
        }
    }

    #[test]
    fn no_setting_gives_its_text_away() {
        let usual = json!(Config::default());
        let shown = settings(&spoiled(&usual));
        assert!(!shown.to_string().contains("PRIVATE"), "{shown}");
        assert_eq!(shown["server"]["admin_token"], "(changed)");
        assert_eq!(shown["retrieval"]["rrf_k"], 20);
        assert_eq!(shown["retrieval"]["fusion_mode"], "(changed)");

        let shown = settings(&usual);
        assert_eq!(shown["server"]["upstream"], "(default)");
        assert_eq!(shown["budget"]["wire_format"], "legacy");
        let by_class = &shown["retrieval"]["rerank_combinator_by_class"];
        assert_eq!(by_class["factual"], "eps_band", "{by_class}");
        assert_eq!(differences(&shown, &shown), Vec::<String>::new());
        let mut other = usual.clone();
        other["retrieval"]["rrf_k"] = 60.into();
        assert_eq!(differences(&shown, &settings(&other)), ["retrieval.rrf_k"]);
        check(&shown.to_string()).unwrap();
    }

    #[test]
    fn a_version_is_only_what_looks_like_one() {
        for good in ["0.15.0", "rs-0.15.0", "0.14.0rc1", "1.0.0.dev3"] {
            assert_eq!(version(&good.into()), good);
        }
        for bad in ["0.15.0+jane", "jane", "", "0.15.0 jane", "1.2.3.4"] {
            assert_eq!(version(&bad.into()), Value::Null, "{bad}");
        }
        let linux = system(Some("jane".into()), Some("6.8.0-41-janes-kernel".into()));
        assert_eq!(linux["os_version"], "");
        assert_eq!(linux["kernel"], "6.8.0");
    }

    #[test]
    fn a_report_with_an_address_is_refused() {
        assert!(check("{\"a\": \"http://example.org/x\"}").is_err());
        assert!(check("{\"a\": \"jane@example.org\"}").is_err());
        check(&json!({"known": KNOWN, "variables": VARIABLES}).to_string()).unwrap();
    }
}
