//! How a store was built and what was done to it since, as it tells itself
//! (the reading half of `storage/provenance.py`).

use std::collections::BTreeSet;
use std::path::Path;

use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use crate::signals::is_true;
use crate::store::StoreError;

/// `cymatix diag bed`. `with_identity` reads the id of every document.
pub fn describe(path: &Path, with_identity: bool) -> Result<Map<String, Value>, StoreError> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(path, flags)?;
    let bytes = std::fs::metadata(path).map_err(|e| StoreError::Unreadable(e.to_string()))?;
    let events = events(&conn);
    let mut out = Map::new();
    out.insert("db".into(), path.to_string_lossy().into());
    out.insert("bytes".into(), bytes.len().into());
    out.insert("live_gene_count".into(), json!(count(&conn, "genes")));
    out.insert("live_fts_count".into(), json!(indexed(&conn)));
    out.insert("config_drift".into(), drift(&events).into());
    out.insert("events".into(), events.into());
    if with_identity {
        out.insert("live_identity_sha256".into(), json!(identity(&conn)));
    }
    Ok(out)
}

/// `None` when that table cannot be read.
fn count(conn: &Connection, table: &str) -> Option<i64> {
    let sql = format!("SELECT COUNT(*) FROM {table}");
    conn.query_row(&sql, [], |row| row.get(0)).ok()
}

/// How many documents the text index holds. One that keeps no texts of its own
/// would count the documents instead, so its list of lengths is counted.
fn indexed(conn: &Connection) -> Option<i64> {
    let sql = "SELECT sql FROM sqlite_master WHERE name = 'genes_fts'";
    let made: Option<String> = conn.query_row(sql, [], |row| row.get(0)).ok()?;
    let made = made.unwrap_or_default().replace('"', "'").replace(' ', "");
    match made.contains("content=") {
        true => count(conn, "genes_fts_docsize"),
        false => count(conn, "genes_fts"),
    }
}

/// One number for the set of documents: equal in stores that hold the same.
fn identity(conn: &Connection) -> Option<String> {
    let digest = || -> rusqlite::Result<String> {
        let mut statement = conn.prepare("SELECT gene_id FROM genes ORDER BY gene_id")?;
        let mut rows = statement.query([])?;
        let mut hash = Sha256::new();
        while let Some(row) = rows.next()? {
            hash.update(row.get_ref(0)?.as_bytes()?);
            hash.update([0]);
        }
        Ok(format!("{:x}", hash.finalize()))
    };
    digest()
        .map_err(|e| log::warn!("the ids of the documents could not be read: {e}"))
        .ok()
}

/// Oldest first; none in a store from before they were written.
fn events(conn: &Connection) -> Vec<Value> {
    let read = || -> rusqlite::Result<Vec<Value>> {
        let mut statement = conn.prepare("SELECT * FROM bed_provenance ORDER BY id")?;
        let names = statement.column_names();
        let names: Vec<String> = names.into_iter().map(String::from).collect();
        let mut rows = statement.query([])?;
        let mut events = Vec::new();
        while let Some(row) = rows.next()? {
            let mut event = Map::new();
            for (at, name) in names.iter().enumerate() {
                let value = match row.get_ref(at)? {
                    ValueRef::Integer(n) => n.into(),
                    ValueRef::Real(x) => x.into(),
                    ValueRef::Text(text) => String::from_utf8_lossy(text).into(),
                    ValueRef::Null | ValueRef::Blob(_) => Value::Null,
                };
                event.insert(name.clone(), value);
            }
            if let Some(text) = event["config_json"]
                .as_str()
                .filter(|text| !text.is_empty())
            {
                let config = serde_json::from_str(text).unwrap_or_else(|e| {
                    log::warn!("the settings of event {} are damaged: {e}", event["id"]);
                    Value::Null
                });
                event.insert("config".into(), config);
            }
            events.push(event.into());
        }
        Ok(events)
    };
    read().unwrap_or_default()
}

/// Which settings changed from one event to the next.
fn drift(events: &[Value]) -> Vec<Value> {
    let with_config = events
        .iter()
        .filter_map(|event| Some((event, event.get("config")?.as_object()?)));
    let with_config: Vec<_> = with_config.collect();
    let pairs = with_config.windows(2).filter_map(|pair| {
        let ((before, old), (after, new)) = (pair[0], pair[1]);
        let keys: BTreeSet<&String> = old.keys().chain(new.keys()).collect();
        let changed = keys.into_iter().filter_map(|key| {
            let (from, to) = (&old.get(key), &new.get(key));
            let (from, to) = (from.unwrap_or(&Value::Null), to.unwrap_or(&Value::Null));
            (from != to).then(|| (key.clone(), json!({"from": from, "to": to})))
        });
        let changed: Map<String, Value> = changed.collect();
        (!changed.is_empty()).then(|| {
            json!({
                "from_id": before["id"],
                "to_id": after["id"],
                "at_utc": after["at_utc"],
                "changed": changed,
            })
        })
    });
    pairs.collect()
}

/// Whether the event says that its code was changed and not yet committed.
pub fn is_dirty(event: &Value) -> bool {
    is_true(&event["git_dirty"])
}
