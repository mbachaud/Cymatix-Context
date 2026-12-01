//! Native Rust tag_exact (postings + term_df) and tag_prefix scans (#552).
//!
//! Both reuse `scan::with_conn` so they share the exact same generation-guarded,
//! path-normalized, capped read-only connection pool as `authority_scan` and
//! release cleanly on `KnowledgeStore.close()` / `vacuum()`.

use std::collections::{HashMap, HashSet};

use rusqlite::types::Value;
use rusqlite::{params_from_iter, Connection};

use crate::scan::with_conn;

/// Output of `tag_postings`:
/// - `postings`: `{tag_value: [gene_id, ...]}` of live postings, `gene_id` ascending
///   (preserving per-gene duplicates identically to Python `_tag_postings`).
/// - `term_df`: `Some({tag_value: distinct_gene_count})` across ALL non-NULL rows
///   in `promoter_index` (matching `SELECT COUNT(DISTINCT gene_id) FROM promoter_index
///   WHERE tag_value = ?`, so `lex_anchor` needs zero extra SQLite queries), or
///   `None` when `valid` was empty and `rows_sql` was skipped.
#[derive(Debug, Clone, PartialEq)]
pub struct PostingsResult {
    pub postings: HashMap<String, Vec<String>>,
    pub term_df: Option<HashMap<String, usize>>,
}

pub fn tag_postings(
    path: &str,
    rows_sql: &str,
    rows_params: &[Value],
    valid_sql: &str,
    valid_params: &[Value],
    cache_size: i64,
) -> Result<PostingsResult, String> {
    with_conn(path, cache_size, |conn| {
        run_postings(conn, rows_sql, rows_params, valid_sql, valid_params)
    })
}

fn run_postings(
    conn: &Connection,
    rows_sql: &str,
    rows_params: &[Value],
    valid_sql: &str,
    valid_params: &[Value],
) -> rusqlite::Result<PostingsResult> {
    let mut valid = HashSet::new();
    {
        let mut stmt = conn.prepare(valid_sql)?;
        let mut rows = stmt.query(params_from_iter(valid_params.iter()))?;
        while let Some(r) = rows.next()? {
            let gid: String = r.get(0)?;
            valid.insert(gid);
        }
    }
    if valid.is_empty() {
        return Ok(PostingsResult {
            postings: HashMap::new(),
            term_df: None,
        });
    }

    let mut postings: HashMap<String, Vec<String>> = HashMap::new();
    let mut seen_df: HashMap<String, HashSet<String>> = HashMap::new();
    {
        let mut stmt = conn.prepare(rows_sql)?;
        let mut rows = stmt.query(params_from_iter(rows_params.iter()))?;
        while let Some(r) = rows.next()? {
            let tv = r.get_ref(0)?.as_str()?;
            let gid_opt: Option<String> = r.get(1)?;
            if let Some(gid) = gid_opt {
                if valid.contains(&gid) {
                    if let Some(vec) = postings.get_mut(tv) {
                        vec.push(gid.clone());
                    } else {
                        postings.insert(tv.to_string(), vec![gid.clone()]);
                    }
                }
                if let Some(set) = seen_df.get_mut(tv) {
                    set.insert(gid);
                } else {
                    let mut set = HashSet::new();
                    set.insert(gid);
                    seen_df.insert(tv.to_string(), set);
                }
            }
        }
    }
    for lst in postings.values_mut() {
        lst.sort();
    }
    let term_df: HashMap<String, usize> = seen_df
        .into_iter()
        .map(|(k, s)| (k, s.len()))
        .collect();

    Ok(PostingsResult {
        postings,
        term_df: Some(term_df),
    })
}

/// Run the Tier-2 prefix-tag SQL in Rust and multiply `match_count * weight`,
/// preserving exact SQLite row order without allocating `sqlite3.Row` objects.
pub fn tag_prefix(
    path: &str,
    sql: &str,
    params: &[Value],
    weight: f64,
    cache_size: i64,
) -> Result<Vec<(String, f64)>, String> {
    with_conn(path, cache_size, |conn| run_prefix(conn, sql, params, weight))
}

fn run_prefix(
    conn: &Connection,
    sql: &str,
    params: &[Value],
    weight: f64,
) -> rusqlite::Result<Vec<(String, f64)>> {
    // Variable-arity UNION ALL SQL: use prepare() rather than prepare_cached()
    // so it does not evict authority_scan's hot 500-placeholder statement.
    let mut stmt = conn.prepare(sql)?;
    let mut rows = stmt.query(params_from_iter(params.iter()))?;
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        let gid: String = r.get(0)?;
        let cnt: i64 = r.get(1)?;
        out.push((gid, (cnt as f64) * weight));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scan::{clear_pool, clear_pool_path};
    use std::sync::Mutex;

    static SERIAL: Mutex<()> = Mutex::new(());

    fn make_db(name: &str) -> String {
        let p = std::env::temp_dir().join(format!("cymatix_tags_{}_{}.db", name, std::process::id()));
        let _ = std::fs::remove_file(&p);
        let c = Connection::open(&p).unwrap();
        c.execute_batch(
            "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, chromatin INTEGER); \
             CREATE TABLE promoter_index (gene_id TEXT, tag_type TEXT, tag_value TEXT); \
             CREATE INDEX idx_promoter_cover ON promoter_index(tag_value, gene_id); \
             INSERT INTO genes VALUES ('g2', 0), ('g1', 0), ('g_cold', 2); \
             INSERT INTO promoter_index VALUES \
               ('g2', 'domain', 'alpha'), \
               ('g1', 'domain', 'alpha'), \
               ('g1', 'entity', 'alpha'), \
               ('g_cold', 'domain', 'alpha'), \
               ('orphan', 'domain', 'alpha'), \
               (NULL, 'domain', 'alpha'), \
               ('g_cold', 'domain', 'cold_only'), \
               ('g2', 'domain', 'alphabet');",
        )
        .unwrap();
        p.to_string_lossy().into_owned()
    }

    #[test]
    fn postings_and_term_df_preserve_duplicates_order_and_cold_df() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        clear_pool();
        let path = make_db("postings");
        let rows_sql = "SELECT tag_value, gene_id FROM promoter_index WHERE tag_value IN (?,?)";
        let valid_sql = "SELECT g.gene_id FROM \
            (SELECT DISTINCT gene_id FROM promoter_index WHERE tag_value IN (?,?)) v \
            CROSS JOIN genes g ON g.gene_id = v.gene_id WHERE g.chromatin < ?";
        let rows_params = vec![Value::Text("alpha".into()), Value::Text("missing".into())];
        let valid_params = vec![
            Value::Text("alpha".into()),
            Value::Text("missing".into()),
            Value::Integer(2),
        ];
        let res = tag_postings(&path, rows_sql, &rows_params, valid_sql, &valid_params, -2000).unwrap();
        assert_eq!(
            res.postings.get("alpha").unwrap(),
            &vec!["g1".to_string(), "g1".to_string(), "g2".to_string()]
        );
        assert!(!res.postings.contains_key("missing"));
        let df = res.term_df.expect("term_df populated when valid non-empty");
        assert_eq!(df.get("alpha"), Some(&4));
        assert_eq!(df.get("missing"), None);

        // When valid is empty (e.g. cold_only), term_df is None rather than misleading {}.
        let cold_rows_sql = "SELECT tag_value, gene_id FROM promoter_index WHERE tag_value IN (?)";
        let cold_valid_sql = "SELECT g.gene_id FROM \
            (SELECT DISTINCT gene_id FROM promoter_index WHERE tag_value IN (?)) v \
            CROSS JOIN genes g ON g.gene_id = v.gene_id WHERE g.chromatin < ?";
        let cold_res = tag_postings(
            &path,
            cold_rows_sql,
            &[Value::Text("cold_only".into())],
            cold_valid_sql,
            &[Value::Text("cold_only".into()), Value::Integer(2)],
            -2000,
        )
        .unwrap();
        assert!(cold_res.postings.is_empty());
        assert_eq!(cold_res.term_df, None);

        clear_pool_path(&path);
        std::fs::remove_file(&path).unwrap();
    }

    #[test]
    fn prefix_scan_multiplies_count_by_weight() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        clear_pool();
        let path = make_db("prefix");
        let sql = "SELECT g.gene_id, p.match_count FROM \
            (SELECT gene_id, COUNT(tag_value) AS match_count FROM promoter_index \
             WHERE tag_value >= ? AND tag_value < ? GROUP BY gene_id) p \
            CROSS JOIN genes g ON g.gene_id = p.gene_id WHERE g.chromatin < ?";
        let params = vec![
            Value::Text("alp".into()),
            Value::Text("alq".into()),
            Value::Integer(2),
        ];
        let got = tag_prefix(&path, sql, &params, 1.5, -2000).unwrap();
        assert_eq!(got, vec![("g1".to_string(), 3.0), ("g2".to_string(), 3.0)]);

        clear_pool_path(&path);
        std::fs::remove_file(&path).unwrap();
    }
}
