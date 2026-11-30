//! Authority scan: read the authority heads straight from SQLite and score
//! them with `authority::row_boost`, without building Python rows (#552).
//!
//! The caller passes the exact SELECT prefix Python would run (built from
//! `storage.ddl`, ending in `IN (`), the candidate ids and the batch size.
//! Batches, SQL and therefore row order are identical to the Python fetch.
//! Only rows that matter come back: a positive boost, or `None` where
//! Python must decide; each carries its row position so the caller can
//! apply boosts in the original order.

use std::collections::HashMap;
use std::sync::Mutex;
use std::time::Duration;

use rusqlite::types::ValueRef;
use rusqlite::{params_from_iter, Connection, OpenFlags};

use crate::authority::{row_boost, Col};

/// One row the caller has to act on.
#[derive(Debug, Clone, PartialEq)]
pub struct Hit {
    pub pos: usize,
    pub gene_id: String,
    /// `Some(b)` with `b > 0`, or `None` = undecided (Python decides).
    pub boost: Option<f64>,
}

/// Warm read-only connections, per store path. A connection is taken for
/// one scan and returned afterwards, so its page cache stays warm.
static POOL: Mutex<Option<HashMap<String, Vec<Connection>>>> = Mutex::new(None);

fn take(path: &str, cache_size: i64) -> rusqlite::Result<Connection> {
    if let Ok(mut g) = POOL.lock() {
        if let Some(c) = g.get_or_insert_with(HashMap::new).get_mut(path).and_then(|v| v.pop()) {
            return Ok(c);
        }
    }
    let c = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    c.busy_timeout(Duration::from_secs(10))?;
    c.pragma_update(None, "cache_size", cache_size)?;
    Ok(c)
}

fn give(path: &str, c: Connection) {
    if let Ok(mut g) = POOL.lock() {
        g.get_or_insert_with(HashMap::new).entry(path.to_string()).or_default().push(c);
    }
}

/// Drop every pooled connection.
pub fn clear_pool() {
    if let Ok(mut g) = POOL.lock() {
        *g = None;
    }
}

/// Drop the pooled connections of one store path (its store was closed), so
/// the file can be deleted or replaced (Windows refuses while a handle is open).
pub fn clear_pool_path(path: &str) {
    if let Ok(mut g) = POOL.lock() {
        if let Some(m) = g.as_mut() {
            m.remove(path);
        }
    }
}

/// Same mapping as the Python binding: NULL = missing, UTF-8 text = text,
/// anything else (blob, number, invalid UTF-8) = undecided.
fn col(v: ValueRef<'_>) -> Col<'_> {
    match v {
        ValueRef::Null => Col::Missing,
        ValueRef::Text(b) => match std::str::from_utf8(b) {
            Ok(t) => Col::Text(t),
            Err(_) => Col::Other,
        },
        _ => Col::Other,
    }
}

#[allow(clippy::too_many_arguments)]
pub fn scan(
    path: &str,
    sql_prefix: &str,
    ids: &[String],
    terms: &[String],
    now: f64,
    window: f64,
    cache_size: i64,
    batch: usize,
) -> Result<Vec<Hit>, String> {
    if batch == 0 {
        return Err("batch size must be positive".into());
    }
    let conn = take(path, cache_size).map_err(|e| e.to_string())?;
    let res = run(&conn, sql_prefix, ids, terms, now, window, batch);
    give(path, conn);
    res.map_err(|e| e.to_string())
}

fn run(
    conn: &Connection,
    sql_prefix: &str,
    ids: &[String],
    terms: &[String],
    now: f64,
    window: f64,
    batch: usize,
) -> rusqlite::Result<Vec<Hit>> {
    let mut out = Vec::new();
    let mut pos = 0usize;
    for chunk in ids.chunks(batch) {
        let sql = format!("{}{})", sql_prefix, vec!["?"; chunk.len()].join(","));
        let mut stmt = conn.prepare_cached(&sql)?;
        let mut rows = stmt.query(params_from_iter(chunk.iter()))?;
        while let Some(r) = rows.next()? {
            let b = row_boost(
                col(r.get_ref(1)?),
                col(r.get_ref(2)?),
                col(r.get_ref(3)?),
                terms,
                now,
                window,
            );
            let keep = match b {
                Some(x) => x > 0.0,
                None => true,
            };
            if keep {
                // gene_id must be text, as Python reads it; anything else
                // aborts the scan and the caller takes the Python path.
                let gid: String = r.get(0)?;
                out.push(Hit { pos, gene_id: gid, boost: b });
            }
            pos += 1;
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    const HEADS: &str = "SELECT gene_id, \
        CASE WHEN typeof(source_id) IN ('text','null') THEN source_id ELSE x'00' END, \
        CASE WHEN typeof(promoter)='text' AND substr(promoter,1,12)='{\"domains\":[' \
        AND instr(promoter,']')>0 THEN substr(promoter,1,instr(promoter,']')) \
        ELSE substr(promoter,1,12) END, substr(epigenetics,1,48) FROM genes WHERE gene_id IN (";

    fn db(name: &str, rows: &[(&str, Option<&str>, Option<&str>, Option<&str>)]) -> String {
        let p = std::env::temp_dir().join(format!("cymatix_scan_{}_{}.db", name, std::process::id()));
        let _ = std::fs::remove_file(&p);
        let c = Connection::open(&p).unwrap();
        c.execute_batch(
            "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)",
        )
        .unwrap();
        for r in rows {
            c.execute("INSERT INTO genes VALUES (?1,?2,?3,?4)", rusqlite::params![r.0, r.1, r.2, r.3])
                .unwrap();
        }
        p.to_string_lossy().into_owned()
    }

    fn t(v: &[&str]) -> Vec<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    /// The pool is process-global; tests that touch it run one at a time.
    static SERIAL: Mutex<()> = Mutex::new(());

    #[test]
    fn positions_boosts_and_undecided() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        let path = db("basic", &[
            ("a", Some("src/fusion.py"), Some("{\"domains\":[\"x\"]}"), None),
            ("b", Some("docs/other.md"), Some("{\"domains\":[\"Fusion\"]}"), None),
            ("c", Some("docs/none.md"), Some("{\"domains\":[\"x\"]}"), None),
            ("d", Some("caf\u{e9}/fusion"), None, None),
            ("e", None, None, Some("{\"created_at\":99,\"x\":1}")),
        ]);
        let ids = t(&["e", "d", "c", "b", "a", "zz"]);
        let hits = scan(&path, HEADS, &ids, &t(&["fusion"]), 100.0, 10.0, -2000, 2).unwrap();
        // Batches of 2 keep caller order across batches; inside a batch
        // SQLite returns gene_id order: [d,e] [b,c] [a]
        let got: Vec<(usize, &str, Option<f64>)> =
            hits.iter().map(|h| (h.pos, h.gene_id.as_str(), h.boost)).collect();
        assert_eq!(got, vec![(0, "d", None), (1, "e", Some(0.5)), (2, "b", Some(1.5)), (4, "a", Some(2.0))]);
        clear_pool();
    }

    #[test]
    fn missing_file_is_an_error() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        let p = std::env::temp_dir().join("cymatix_scan_definitely_missing.db");
        let _ = std::fs::remove_file(&p);
        assert!(scan(p.to_str().unwrap(), HEADS, &t(&["a"]), &t(&["x"]), 0.0, 1.0, -2000, 500).is_err());
    }

    #[test]
    fn pool_reuses_connections() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        clear_pool();
        let path = db("pool", &[("a", Some("fusion.py"), None, None)]);
        for _ in 0..3 {
            let h = scan(&path, HEADS, &t(&["a"]), &t(&["fusion"]), 0.0, 1.0, -2000, 500).unwrap();
            assert_eq!(h.len(), 1);
        }
        let n = POOL.lock().unwrap().as_ref().and_then(|m| m.get(&path).map(|v| v.len()));
        assert_eq!(n, Some(1));
        clear_pool_path(&path);
        let n = POOL.lock().unwrap().as_ref().and_then(|m| m.get(&path).map(|v| v.len()));
        assert_eq!(n, None);
        std::fs::remove_file(&path).unwrap(); // no handle left open
        clear_pool();
    }
}
