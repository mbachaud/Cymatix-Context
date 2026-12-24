//! One stored document, read from its row the way `_row_to_gene` reads it.

use rusqlite::types::ValueRef;
use rusqlite::Row;
use serde::Serialize;
use serde_json::{json, Map, Value};

use crate::pytext;

/// A link to another document with a natural-logic relation (0 to 6).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct TypedLink {
    pub gene_id: String,
    pub relation: i64,
    pub confidence: f64,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct Document {
    pub gene_id: String,
    pub content: String,
    /// The dense summary.
    pub complement: String,
    pub codons: Vec<String>,
    pub key_values: Vec<String>,
    /// Only old stores have them; nothing makes new ones.
    pub embedding: Option<Vec<f64>>,

    // From the `promoter` column.
    pub domains: Vec<String>,
    pub entities: Vec<String>,
    pub summary: String,
    pub sequence_index: Option<i64>,
    /// `metadata["path"]`, whatever it is.
    pub path: Value,

    // From the `epigenetics` column.
    pub created_at: f64,
    pub decay_score: f64,
    pub co_activated_with: Vec<String>,
    pub typed_co_activated: Vec<TypedLink>,
    pub recent_accesses: Vec<f64>,

    /// 0 open, 1 normal, 2 compacted.
    pub chromatin: i64,
    pub source_id: Option<String>,
    pub repo_root: Option<String>,
    pub source_kind: Option<String>,
    pub observed_at: Option<f64>,
    pub mtime: Option<f64>,
    pub volatility_class: Option<String>,
    pub authority_class: Option<String>,
    pub support_span: Option<String>,
    pub last_verified_at: Option<f64>,
    pub supersedes: Option<String>,
}

/// The row cannot be read; Python raises and its callers skip the document.
#[derive(Debug)]
pub struct Unreadable(pub String);

impl From<rusqlite::Error> for Unreadable {
    fn from(e: rusqlite::Error) -> Self {
        Self(e.to_string())
    }
}

const INTENT_CLASSES: [&str; 8] = [
    "unknown",
    "mechanism",
    "config_knob",
    "data_structure",
    "process_step",
    "trigger_condition",
    "fact",
    "relationship",
];

impl Document {
    /// `now` dates a document whose signals do not say when it was created.
    pub fn from_row(row: &Row<'_>, now: f64) -> Result<Self, Unreadable> {
        let (tags, signals) = tags_and_signals(row, now)?;
        // These two have no fallback in Python: a broken list costs the row.
        // A store from before `key_values` existed has none.
        let codons = string_list(row, "codons")?;
        let key_values = if has_column(row, "key_values") {
            string_list(row, "key_values")?
        } else {
            Vec::new()
        };
        let embedding = embedding(row)?;
        if let ValueRef::Text(_) = row.get_ref("version")? {
            return Err(Unreadable("version is not a number".into()));
        }

        Ok(Self {
            gene_id: text(row, "gene_id")?.ok_or_else(|| Unreadable("gene_id is NULL".into()))?,
            content: text(row, "content")?.unwrap_or_default(),
            complement: text(row, "complement")?.unwrap_or_default(),
            codons,
            key_values,
            embedding,
            domains: tags.domains,
            entities: tags.entities,
            summary: tags.summary,
            sequence_index: tags.sequence_index,
            path: tags.metadata.get("path").cloned().unwrap_or_default(),
            created_at: signals.created_at,
            decay_score: signals.decay_score,
            co_activated_with: signals.co_activated_with,
            typed_co_activated: signals.typed_co_activated,
            recent_accesses: signals.recent_accesses,
            chromatin: match row.get_ref("chromatin")? {
                ValueRef::Integer(tier @ 0..=2) => tier,
                _ => 0,
            },
            source_id: text(row, "source_id")?,
            repo_root: newer(row, "repo_root", text)?,
            source_kind: newer(row, "source_kind", text)?,
            observed_at: newer(row, "observed_at", number)?,
            mtime: newer(row, "mtime", number)?,
            volatility_class: newer(row, "volatility_class", text)?,
            authority_class: newer(row, "authority_class", text)?,
            support_span: newer(row, "support_span", text)?,
            last_verified_at: newer(row, "last_verified_at", number)?,
            supersedes: text(row, "supersedes")?,
        })
    }
}

/// Everything about a document under the names Python gives its fields
/// (`GET /genes/{id}`).
pub fn whole_document(row: &Row<'_>, now: f64) -> Result<Value, Unreadable> {
    let d = Document::from_row(row, now)?;
    let (tags, signals) = tags_and_signals(row, now)?;
    let is_fragment = match row.get_ref("is_fragment")? {
        ValueRef::Integer(i) => i != 0,
        ValueRef::Real(x) => x != 0.0,
        ValueRef::Text(bytes) | ValueRef::Blob(bytes) => !bytes.is_empty(),
        ValueRef::Null => false,
    };
    Ok(json!({
        "gene_id": d.gene_id,
        "content": d.content,
        "complement": d.complement,
        "codons": d.codons,
        "promoter": tags,
        "epigenetics": signals,
        "key_values": d.key_values,
        "chromatin": d.chromatin,
        "is_fragment": is_fragment,
        "embedding": d.embedding,
        "source_id": d.source_id,
        "repo_root": d.repo_root,
        "source_kind": d.source_kind,
        "observed_at": d.observed_at,
        "mtime": d.mtime,
        "content_hash": newer(row, "content_hash", text)?,
        "volatility_class": d.volatility_class,
        "authority_class": d.authority_class,
        "support_span": d.support_span,
        "last_verified_at": d.last_verified_at,
        "version": number(row, "version")?.map_or(1, |v| v as i64),
        "supersedes": d.supersedes,
    }))
}

// -- Columns ----------------------------------------------------------------

/// The two JSON columns. One that is missing or broken counts as empty.
fn tags_and_signals(row: &Row<'_>, now: f64) -> Result<(Tags, Signals), Unreadable> {
    let tags = json_column(row, "promoter")?.and_then(|v| Tags::read(&v));
    // Python writes the year 1970 into an empty column when it opens a store.
    let missing = matches!(row.get_ref("epigenetics")?, ValueRef::Null);
    let signals = json_column(row, "epigenetics")?.and_then(|v| Signals::read(&v, now));
    let default = || Signals::new(if missing { 0.0 } else { now });
    Ok((tags.unwrap_or_default(), signals.unwrap_or_else(default)))
}

fn has_column(row: &Row<'_>, name: &str) -> bool {
    row.as_ref().column_index(name).is_ok()
}

/// A column that older stores do not have.
fn newer<T>(
    row: &Row<'_>,
    name: &str,
    read: fn(&Row<'_>, &str) -> Result<Option<T>, Unreadable>,
) -> Result<Option<T>, Unreadable> {
    if has_column(row, name) {
        read(row, name)
    } else {
        Ok(None)
    }
}

fn text(row: &Row<'_>, name: &str) -> Result<Option<String>, Unreadable> {
    match row.get_ref(name)? {
        ValueRef::Null => Ok(None),
        ValueRef::Text(bytes) => match std::str::from_utf8(bytes) {
            Ok(s) => Ok(Some(s.to_string())),
            Err(_) => Err(Unreadable(format!("{name} is not UTF-8"))),
        },
        _ => Err(Unreadable(format!("{name} is not text"))),
    }
}

fn number(row: &Row<'_>, name: &str) -> Result<Option<f64>, Unreadable> {
    match row.get_ref(name)? {
        ValueRef::Null => Ok(None),
        ValueRef::Real(x) => Ok(Some(x)),
        ValueRef::Integer(i) => Ok(Some(i as f64)),
        _ => Err(Unreadable(format!("{name} is not a number"))),
    }
}

/// The parsed column, or `None` when it is empty or not JSON.
fn json_column(row: &Row<'_>, name: &str) -> Result<Option<Value>, Unreadable> {
    Ok(match row.get_ref(name)? {
        ValueRef::Text(bytes) => serde_json::from_slice(bytes).ok(),
        _ => None,
    })
}

fn string_list(row: &Row<'_>, name: &str) -> Result<Vec<String>, Unreadable> {
    match row.get_ref(name)? {
        ValueRef::Null => Ok(Vec::new()),
        ValueRef::Text([]) => Ok(Vec::new()),
        ValueRef::Text(bytes) => serde_json::from_slice(bytes)
            .map_err(|_| Unreadable(format!("{name} is not a list of strings"))),
        _ => Err(Unreadable(format!("{name} is not text"))),
    }
}

/// Packed 32-bit numbers, or a list as JSON in the oldest stores. A broken one
/// costs the row, as in Python.
fn embedding(row: &Row<'_>) -> Result<Option<Vec<f64>>, Unreadable> {
    let malformed = || Unreadable("embedding is malformed".into());
    match row.get_ref("embedding")? {
        ValueRef::Null | ValueRef::Blob([]) | ValueRef::Text([]) => Ok(None),
        ValueRef::Blob(bytes) if bytes.len() % 4 == 0 => {
            let number = |b: &[u8]| f64::from(f32::from_le_bytes([b[0], b[1], b[2], b[3]]));
            Ok(Some(bytes.chunks_exact(4).map(number).collect()))
        }
        ValueRef::Text(bytes) => match serde_json::from_slice(bytes) {
            Ok(Value::Null) => Ok(None),
            Ok(list_or_other) => list(&list_or_other, float).map(Some).ok_or_else(malformed),
            Err(_) => Err(malformed()),
        },
        _ => Err(malformed()),
    }
}

// -- JSON values, with the conversions Python's models allow ----------------

fn float(value: &Value) -> Option<f64> {
    match value {
        Value::Number(n) => n.as_f64(),
        Value::Bool(b) => Some(*b as u8 as f64),
        Value::String(s) => pytext::parse_float(s),
        _ => None,
    }
}

fn whole(value: &Value) -> Option<i64> {
    match value {
        Value::Number(n) => n
            .as_i64()
            .or_else(|| n.as_f64().filter(|x| x.fract() == 0.0).map(|x| x as i64)),
        Value::Bool(b) => Some(*b as i64),
        Value::String(s) => pytext::parse_int(s),
        _ => None,
    }
}

fn string(value: &Value) -> Option<String> {
    value.as_str().map(str::to_string)
}

fn list<T>(value: &Value, item: fn(&Value) -> Option<T>) -> Option<Vec<T>> {
    value.as_array()?.iter().map(item).collect()
}

/// A field that may be missing. One that is there and wrong makes the whole
/// column unreadable, so this is `None` for "wrong", never for "missing".
fn field<T>(
    object: &Map<String, Value>,
    name: &str,
    default: T,
    read: impl Fn(&Value) -> Option<T>,
) -> Option<T> {
    object.get(name).map_or(Some(default), read)
}

/// The `promoter` column. Fields are in the order Python writes them.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Tags {
    pub domains: Vec<String>,
    pub entities: Vec<String>,
    pub intent: String,
    /// One of `INTENT_CLASSES`.
    pub intent_class: String,
    pub summary: String,
    pub sequence_index: Option<i64>,
    pub metadata: Map<String, Value>,
}

impl Default for Tags {
    fn default() -> Self {
        Self {
            domains: Vec::new(),
            entities: Vec::new(),
            intent: String::new(),
            intent_class: "unknown".into(),
            summary: String::new(),
            sequence_index: None,
            metadata: Map::new(),
        }
    }
}

impl Tags {
    /// `None` when Python's model refuses the text.
    pub fn parse(text: &str) -> Option<Self> {
        Self::read(&serde_json::from_str(text).ok()?)
    }

    pub fn to_json(&self) -> String {
        json_text(self)
    }

    fn read(value: &Value) -> Option<Self> {
        let o = value.as_object()?;
        let new = Self::default();
        Some(Self {
            domains: field(o, "domains", new.domains, |v| list(v, string))?,
            entities: field(o, "entities", new.entities, |v| list(v, string))?,
            intent: field(o, "intent", new.intent, string)?,
            intent_class: field(o, "intent_class", new.intent_class, |v| {
                string(v).filter(|c| INTENT_CLASSES.contains(&c.as_str()))
            })?,
            summary: field(o, "summary", new.summary, string)?,
            sequence_index: field(o, "sequence_index", None, |v| match v {
                Value::Null => Some(None),
                v => whole(v).map(Some),
            })?,
            metadata: field(o, "metadata", new.metadata, |v| v.as_object().cloned())?,
        })
    }
}

/// The `epigenetics` column: how a document is used. Fields are in the order
/// Python writes them.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Signals {
    pub created_at: f64,
    pub last_accessed: f64,
    pub access_count: i64,
    pub co_activated_with: Vec<String>,
    pub typed_co_activated: Vec<TypedLink>,
    pub decay_score: f64,
    pub recent_accesses: Vec<f64>,
}

impl Signals {
    pub fn new(now: f64) -> Self {
        Self {
            created_at: now,
            last_accessed: now,
            access_count: 0,
            co_activated_with: Vec::new(),
            typed_co_activated: Vec::new(),
            decay_score: 1.0,
            recent_accesses: Vec::new(),
        }
    }

    /// `None` when Python's model refuses the text. `now` stands in for times
    /// that are missing.
    pub fn parse(text: &str, now: f64) -> Option<Self> {
        Self::read(&serde_json::from_str(text).ok()?, now)
    }

    pub fn to_json(&self) -> String {
        json_text(self)
    }

    fn read(value: &Value, now: f64) -> Option<Self> {
        let o = value.as_object()?;
        Some(Self {
            created_at: field(o, "created_at", now, float)?,
            last_accessed: field(o, "last_accessed", now, float)?,
            access_count: field(o, "access_count", 0, whole)?,
            co_activated_with: field(o, "co_activated_with", Vec::new(), |v| list(v, string))?,
            typed_co_activated: field(o, "typed_co_activated", Vec::new(), |v| {
                list(v, TypedLink::read)
            })?,
            decay_score: field(o, "decay_score", 1.0, float)?,
            recent_accesses: field(o, "recent_accesses", Vec::new(), |v| list(v, float))?,
        })
    }
}

fn json_text(value: &impl Serialize) -> String {
    serde_json::to_string(value).expect("names are text and numbers have a form")
}

impl TypedLink {
    /// Without a relation: 6, "no reliable relation".
    fn read(value: &Value) -> Option<Self> {
        let o = value.as_object()?;
        Some(Self {
            gene_id: string(o.get("gene_id")?)?,
            relation: field(o, "relation", 6, |v| {
                whole(v).filter(|r| (0..=6).contains(r))
            })?,
            confidence: field(o, "confidence", 0.0, float)?,
        })
    }
}

// -- Single facts, for the boosts --------------------------------------------

/// The domain tags in a `promoter` column; `None` when it is malformed.
pub(crate) fn domains(promoter: &str) -> Option<Vec<String>> {
    Some(Tags::parse(promoter)?.domains)
}

/// When the document was made, from its `epigenetics` column.
pub(crate) fn created_at(signals: &str, now: f64) -> Option<f64> {
    Some(Signals::parse(signals, now)?.created_at)
}

/// When the document was used, from its `epigenetics` column.
pub(crate) fn recent_accesses(signals: &str, now: f64) -> Option<Vec<f64>> {
    Some(Signals::parse(signals, now)?.recent_accesses)
}
