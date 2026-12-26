//! What each session was already sent (`identity/session_delivery.py`). A
//! document that comes up again is replaced by one line that says so.

use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde_json::{json, Value};

use crate::pytext::{char_prefix, fmt_fixed};
use crate::store::StoreError;

/// A delivery that is about to happen.
#[derive(Debug, Clone, PartialEq)]
pub struct Delivery {
    pub gene_id: String,
    /// The start of the hash of the text, without its header.
    pub content_hash: String,
}

/// Deliveries under a named retrieval profile are counted apart, so asking
/// again with another profile gives whole documents.
pub fn delivery_session(session: &str, profile: Option<&str>) -> String {
    match profile {
        Some(profile) => format!("{session}@profile:{profile}"),
        None => session.to_string(),
    }
}

/// When the session was last sent this document.
pub fn already_delivered(
    conn: &Connection,
    session: &str,
    gene_id: &str,
) -> Result<Option<f64>, StoreError> {
    let mut find = conn.prepare_cached(
        "SELECT delivered_at FROM session_delivery_log WHERE session_id = ? AND gene_id = ? \
         ORDER BY delivered_at DESC LIMIT 1",
    )?;
    Ok(find
        .query_row([session, gene_id], |row| row.get(0))
        .optional()?)
}

/// When the session was last sent this document with this very text.
pub fn text_delivered(
    conn: &Connection,
    session: &str,
    delivery: &Delivery,
) -> Result<Option<f64>, StoreError> {
    let mut find = conn.prepare_cached(
        "SELECT delivered_at FROM session_delivery_log \
         WHERE session_id = ? AND gene_id = ? AND content_hash = ? \
         ORDER BY delivered_at DESC LIMIT 1",
    )?;
    let sent = params![session, delivery.gene_id, delivery.content_hash];
    Ok(find.query_row(sent, |row| row.get(0)).optional()?)
}

/// How many questions the session has asked since then.
pub fn queries_since(conn: &Connection, session: &str, at: f64) -> Result<i64, StoreError> {
    let mut count =
        conn.prepare_cached("SELECT COUNT(*) FROM cwola_log WHERE session_id = ? AND ts > ?")?;
    Ok(count.query_row(params![session, at], |row| row.get(0))?)
}

/// The line that stands in for the document (`format_elision_stub`).
pub fn stub(gene_id: &str, queries_ago: i64, age_s: f64, canonical: bool) -> String {
    let age = match age_s.max(0.0) {
        s if s < 60.0 => format!("{}s", fmt_fixed(s, 0)),
        s if s < 3600.0 => format!("{}m", fmt_fixed(s / 60.0, 0)),
        s => format!("{}h", fmt_fixed(s / 3600.0, 1)),
    };
    let when = match queries_ago {
        n if n > 0 => format!("{n} queries ago"),
        _ => "just now".into(),
    };
    let label = if canonical { "document" } else { "gene" };
    let id = char_prefix(gene_id, 12);
    format!("[{label}={id} ↻ delivered {when} / {age} — see earlier response]")
}

pub fn log_deliveries(
    tx: &Transaction<'_>,
    session: &str,
    deliveries: &[Delivery],
    now: f64,
) -> Result<(), StoreError> {
    let mut write = tx.prepare_cached(
        "INSERT INTO session_delivery_log (session_id, gene_id, delivered_at, content_hash, mode) \
         VALUES (?, ?, ?, ?, 'full')",
    )?;
    for d in deliveries {
        write.execute(params![session, d.gene_id, now, d.content_hash])?;
    }
    Ok(())
}

/// Every delivery to a session, the newest first.
pub fn manifest(conn: &Connection, session: &str, limit: i64) -> Result<Vec<Value>, StoreError> {
    let mut find = conn.prepare_cached(
        "SELECT delivery_id, gene_id, delivered_at, content_hash, mode, retrieval_id \
         FROM session_delivery_log WHERE session_id = ? ORDER BY delivered_at DESC LIMIT ?",
    )?;
    let rows = find.query_map(params![session, limit], |row| {
        Ok(json!({
            "delivery_id": row.get::<_, i64>(0)?,
            "gene_id": row.get::<_, String>(1)?,
            "delivered_at": row.get::<_, f64>(2)?,
            "content_hash": row.get::<_, Option<String>>(3)?,
            "mode": row.get::<_, Option<String>>(4)?,
            "retrieval_id": row.get::<_, Option<i64>>(5)?,
        }))
    })?;
    Ok(rows.collect::<Result<_, _>>()?)
}
