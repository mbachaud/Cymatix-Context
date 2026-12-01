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

/// Output of `tag_exact_and_lex`:
/// - `tag_exact`: `[(gene_id, match_count * tag_exact_weight)]`, `gene_id` ascending
///   (exact match with default non-IDF/non-df_cap Tier 1).
/// - `lex_anchor`: `[(gene_id, total_lex_boost)]` in exact `tier_contrib` first-seen
///   insertion order (matching iterating `query_terms` in caller order and summing
///   `min(ln(total_genes_est / term_df) * lex_anchor_weight, 2 * lex_anchor_weight)`
///   when `boost > 1.0`).
#[derive(Debug, Clone, PartialEq)]
pub struct ExactAndLexResult {
    pub tag_exact: Vec<(String, f64)>,
    pub lex_anchor: Vec<(String, f64)>,
}

#[allow(clippy::too_many_arguments)]
pub fn tag_exact_and_lex(
    path: &str,
    rows_sql: &str,
    rows_params: &[Value],
    valid_sql: &str,
    valid_params: &[Value],
    query_terms: &[String],
    tag_exact_weight: f64,
    lex_anchor_weight: f64,
    total_genes_est: usize,
    cache_size: i64,
) -> Result<ExactAndLexResult, String> {
    let pr = tag_postings(path, rows_sql, rows_params, valid_sql, valid_params, cache_size)?;
    if pr.postings.is_empty() {
        return Ok(ExactAndLexResult {
            tag_exact: Vec::new(),
            lex_anchor: Vec::new(),
        });
    }

    // Tier 1 (tag_exact): count over unique query_terms, sorted by gene_id ascending.
    let mut uniq_terms: HashSet<&str> = HashSet::with_capacity(query_terms.len());
    for t in query_terms {
        uniq_terms.insert(t.as_str());
    }
    let mut counts: HashMap<&str, i64> = HashMap::new();
    for t in uniq_terms {
        if let Some(lst) = pr.postings.get(t) {
            for gid in lst {
                *counts.entry(gid.as_str()).or_insert(0) += 1;
            }
        }
    }
    let mut tag_exact: Vec<(String, f64)> = counts
        .into_iter()
        .map(|(gid, c)| (gid.to_string(), (c as f64) * tag_exact_weight))
        .collect();
    tag_exact.sort_by(|a, b| a.0.cmp(&b.0));

    // lex_anchor: iterate query_terms in exact caller order (preserving duplicate terms
    // and exact insertion order of first-seen gene_ids).
    let mut lex_anchor: Vec<(String, f64)> = Vec::new();
    let mut lex_idx: HashMap<&str, usize> = HashMap::new();
    if let Some(term_df) = pr.term_df.as_ref() {
        let cap = 2.0 * lex_anchor_weight;
        let denom_n = total_genes_est as f64;
        for term in query_terms {
            let tf = term_df.get(term.as_str()).copied().unwrap_or(0);
            if tf == 0 {
                continue;
            }
            let idf = (denom_n / (tf as f64)).ln();
            let boost = (idf * lex_anchor_weight).min(cap);
            if boost > 1.0 {
                if let Some(lst) = pr.postings.get(term.as_str()) {
                    for gid in lst {
                        if let Some(&idx) = lex_idx.get(gid.as_str()) {
                            lex_anchor[idx].1 += boost;
                        } else {
                            let idx = lex_anchor.len();
                            lex_idx.insert(gid.as_str(), idx);
                            lex_anchor.push((gid.clone(), boost));
                        }
                    }
                }
            }
        }
    }

    Ok(ExactAndLexResult {
        tag_exact,
        lex_anchor,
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
