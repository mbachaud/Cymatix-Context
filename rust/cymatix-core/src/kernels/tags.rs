//! Native Rust tag_exact (postings + term_df + fused lex_anchor) and tag_prefix scans (#552).
//!
//! All kernels reuse `scan::with_conn` so they share the exact same generation-guarded,
//! path-normalized, capped read-only connection pool as `authority_scan` and release
//! cleanly on `KnowledgeStore.close()` / `vacuum()`.
//!
//! ABI v6 (`tag_exact_and_lex`):
//! 1. Streams `rows_sql` FIRST (~6 ms on 947k ERB), integer-interning each unique
//!    `gene_id` once into `Vec<String>` and storing postings as `Vec<Vec<u32>>`.
//! 2. Sorts unique `gene_ids` lexicographically once, remaps postings to `0..n_genes`,
//!    and computes `term_df` in O(N) with zero `HashSet`s.
//! 3. Validates `sorted_gids` against `genes` via contiguous 500-id `IN (...)`
//!    batches (optionally sharded across pooled read-only connections via
//!    `std::thread::scope` + `ExtraWorkerLease`), using `binary_search` into a
//!    `Vec<bool>` with zero `String` allocations per returned row.
//! 4. Accumulates Tier-1 `tag_exact` and `lex_anchor` into dense `Vec`s (zero
//!    `HashMap`s, zero final `String` sorts, exact bit-for-bit parity).

use std::collections::{HashMap, HashSet};

use rusqlite::types::{Value, ValueRef};
use rusqlite::{params_from_iter, Connection};

use crate::kernels::scan::{effective_workers, per_worker_cache_size, with_conn, ExtraWorkerLease};

/// Output of `tag_postings` (used by IDF/df_cap fallback paths and direct callers):
/// - `postings`: `{tag_value: [gene_id, ...]}` of live postings, `gene_id` ascending
///   (preserving per-gene duplicates identically to Python `_tag_postings`).
/// - `term_df`: `Some({tag_value: distinct_gene_count})` across ALL non-NULL rows
///   in `promoter_index`, or `None` when `valid` was empty and `rows_sql` was skipped.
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
    let term_df: HashMap<String, usize> = seen_df.into_iter().map(|(k, s)| (k, s.len())).collect();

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

fn validate_shard(
    path: &str,
    valid_prefix_sql: &str,
    valid_prefix_params: &[Value],
    shard: &[String],
    batch: usize,
    cache_size: i64,
) -> Result<Vec<bool>, String> {
    with_conn(path, cache_size, |conn| {
        let mut out = vec![false; shard.len()];
        let mut base = 0usize;
        for chunk in shard.chunks(batch) {
            let sql = format!("{}{})", valid_prefix_sql, vec!["?"; chunk.len()].join(","));
            let mut stmt = conn.prepare_cached(&sql)?;
            let mut params: Vec<&dyn rusqlite::ToSql> =
                Vec::with_capacity(valid_prefix_params.len() + chunk.len());
            for p in valid_prefix_params {
                params.push(p);
            }
            for gid in chunk {
                params.push(gid);
            }
            let mut rows = stmt.query(params.as_slice())?;
            while let Some(r) = rows.next()? {
                let gid = r.get_ref(0)?.as_str()?;
                if let Ok(pos) = chunk.binary_search_by(|s| s.as_str().cmp(gid)) {
                    out[base + pos] = true;
                }
            }
            base += chunk.len();
        }
        Ok(out)
    })
}

#[allow(clippy::too_many_arguments)]
pub fn tag_exact_and_lex(
    path: &str,
    rows_sql: &str,
    rows_params: &[Value],
    valid_prefix_sql: &str,
    valid_prefix_params: &[Value],
    query_terms: &[String],
    tag_exact_weight: f64,
    lex_anchor_weight: f64,
    total_genes_est: usize,
    cache_size: i64,
    batch: usize,
    workers: usize,
    tag_idf_enabled: bool,
    tag_df_cap: f64,
    skip_validation: bool,
    exclude: &[String],
) -> Result<ExactAndLexResult, String> {
    if batch == 0 {
        return Err("batch size must be positive".into());
    }
    if query_terms.is_empty() {
        return Ok(ExactAndLexResult {
            tag_exact: Vec::new(),
            lex_anchor: Vec::new(),
        });
    }

    // Build compact unique term table sorted lexicographically so `0..num_uniq_terms`
    // matches Python's `sorted(set(_effective_terms))` order for exact IDF accumulation
    // and tie-breaking insertion order.
    let mut uniq_terms: Vec<&str> = query_terms.iter().map(|s| s.as_str()).collect();
    uniq_terms.sort_unstable();
    uniq_terms.dedup();
    let num_uniq_terms = uniq_terms.len();
    let mut term_to_idx: HashMap<&str, usize> = HashMap::with_capacity(num_uniq_terms);
    for (idx, &t) in uniq_terms.iter().enumerate() {
        term_to_idx.insert(t, idx);
    }
    let query_term_indices: Vec<usize> = query_terms
        .iter()
        .map(|t| term_to_idx[t.as_str()])
        .collect();

    // Step 1: Stream rows_sql once (~6 ms on 947k ERB), interning each unique
    // gene_id ONCE into `raw_gids` and storing postings as integer indices.
    // Use the expected parallel worker cache lane so Step 1 shares a connection
    // with Step 3 instead of contending with tag_prefix's full-cache lane.
    let need_exact_count = tag_idf_enabled || tag_df_cap > 0.0;
    let step1_eff = if workers == 0 {
        4
    } else {
        workers.clamp(1, crate::kernels::scan::MAX_SCAN_WORKERS)
    };
    let step1_cache = per_worker_cache_size(cache_size, step1_eff);
    let (raw_gids, mut postings, exact_n_genes): (Vec<String>, Vec<Vec<u32>>, usize) =
        with_conn(path, step1_cache, |conn| {
            let exact_n = if need_exact_count {
                let n: i64 = conn.query_row("SELECT COUNT(*) FROM genes", [], |r| r.get(0))?;
                n.max(0) as usize
            } else {
                0
            };
            let mut stmt = conn.prepare(rows_sql)?;
            let mut rows = stmt.query(params_from_iter(rows_params.iter()))?;
            let mut gid_to_idx: HashMap<String, u32> = HashMap::new();
            let mut raw_gids: Vec<String> = Vec::new();
            let mut postings: Vec<Vec<u32>> = vec![Vec::new(); num_uniq_terms];
            while let Some(r) = rows.next()? {
                let tv = r.get_ref(0)?.as_str()?;
                let Some(&t_idx) = term_to_idx.get(tv) else {
                    continue;
                };
                match r.get_ref(1)? {
                    ValueRef::Null => continue,
                    ValueRef::Text(b) => {
                        let gid_str =
                            std::str::from_utf8(b).map_err(|e| rusqlite::Error::Utf8Error(e))?;
                        let g_idx = if let Some(&idx) = gid_to_idx.get(gid_str) {
                            idx
                        } else {
                            let idx = raw_gids.len() as u32;
                            let owned = gid_str.to_string();
                            raw_gids.push(owned.clone());
                            gid_to_idx.insert(owned, idx);
                            idx
                        };
                        postings[t_idx].push(g_idx);
                    }
                    _ => {
                        return Err(rusqlite::Error::InvalidColumnType(
                            1,
                            "gene_id".into(),
                            rusqlite::types::Type::Blob,
                        ));
                    }
                }
            }
            Ok((raw_gids, postings, exact_n))
        })?;

    let n_genes = raw_gids.len();
    if n_genes == 0 {
        return Ok(ExactAndLexResult {
            tag_exact: Vec::new(),
            lex_anchor: Vec::new(),
        });
    }

    // Step 2: Sort unique gene_ids lexicographically ONCE and remap integer indices
    // so every index `0..n_genes` is in ascending gene_id order.
    let mut order: Vec<u32> = (0..n_genes as u32).collect();
    order.sort_unstable_by(|&a, &b| raw_gids[a as usize].cmp(&raw_gids[b as usize]));
    let mut old_to_new: Vec<u32> = vec![0; n_genes];
    let mut sorted_gids: Vec<String> = Vec::with_capacity(n_genes);
    // Move strings out of raw_gids without cloning using Option slots.
    let mut raw_slots: Vec<Option<String>> = raw_gids.into_iter().map(Some).collect();
    for (new_idx, &old_idx) in order.iter().enumerate() {
        old_to_new[old_idx as usize] = new_idx as u32;
        sorted_gids.push(raw_slots[old_idx as usize].take().unwrap());
    }

    // Remap postings, sort integer lists (fast, preserves duplicates), and compute
    // distinct-gene term_df in O(N) with zero HashSet allocations.
    let mut term_df: Vec<usize> = vec![0; num_uniq_terms];
    for t_idx in 0..num_uniq_terms {
        let lst = &mut postings[t_idx];
        if lst.is_empty() {
            continue;
        }
        for g in lst.iter_mut() {
            *g = old_to_new[*g as usize];
        }
        lst.sort_unstable();
        let mut distinct = 1usize;
        let mut prev = lst[0];
        for &g in &lst[1..] {
            if g != prev {
                distinct += 1;
                prev = g;
            }
        }
        term_df[t_idx] = distinct;
    }

    // Step 3: Validate `sorted_gids` against `genes` in contiguous 500-id batches
    // (parallel across pooled read-only connections when `eff > 1`).
    // `skip_validation`: the caller has established that every posting's gene
    // exists and passes the validity clause (a store snapshot with no cold genes
    // and no orphan postings, no party/prefilter clause), so the check would
    // return all-true; skip it. Honoured only when the validity clause binds
    // the chromatin cutoff alone: any extra parameter is a party or prefilter
    // clause, which the store snapshot does not cover, so validate anyway.
    //
    // `exclude`: the snapshot's cold documents (it has no orphans). They stay
    // in `sorted_gids`, the postings and `term_df` exactly as on the validating
    // path, and only their validity is false.
    if skip_validation && valid_prefix_params.len() == 1 {
        let mut valid = vec![true; n_genes];
        for g in exclude {
            if let Ok(i) = sorted_gids.binary_search(g) {
                valid[i] = false;
            }
        }
        let (tag_exact, lex_anchor) = score_exact_and_lex(
            &valid,
            &sorted_gids,
            &postings,
            &term_df,
            &query_term_indices,
            num_uniq_terms,
            n_genes,
            exact_n_genes,
            tag_exact_weight,
            lex_anchor_weight,
            total_genes_est,
            tag_idf_enabled,
            tag_df_cap,
        );
        return Ok(ExactAndLexResult {
            tag_exact,
            lex_anchor,
        });
    }
    let wanted = effective_workers(n_genes, batch, workers);
    let lease = ExtraWorkerLease::acquire(wanted.saturating_sub(1));
    let eff = 1 + lease.0;
    let worker_cache = per_worker_cache_size(cache_size, eff);

    let valid: Vec<bool> = if eff <= 1 {
        validate_shard(
            path,
            valid_prefix_sql,
            valid_prefix_params,
            &sorted_gids,
            batch,
            worker_cache,
        )?
    } else {
        let num_batches = n_genes.div_ceil(batch);
        let q = num_batches / eff;
        let r = num_batches % eff;
        let mut shards: Vec<&[String]> = Vec::with_capacity(eff);
        let mut batch_cursor = 0usize;
        for i in 0..eff {
            let nb = q + usize::from(i < r);
            if nb == 0 {
                break;
            }
            let start = batch_cursor * batch;
            let end = ((batch_cursor + nb) * batch).min(n_genes);
            if start < end {
                shards.push(&sorted_gids[start..end]);
            }
            batch_cursor += nb;
        }

        let shard_results: Vec<Result<Vec<bool>, String>> = std::thread::scope(|s| {
            let mut handles = Vec::with_capacity(shards.len().saturating_sub(1));
            for &shard in &shards[1..] {
                handles.push(s.spawn(move || {
                    validate_shard(
                        path,
                        valid_prefix_sql,
                        valid_prefix_params,
                        shard,
                        batch,
                        worker_cache,
                    )
                }));
            }
            let first = validate_shard(
                path,
                valid_prefix_sql,
                valid_prefix_params,
                shards[0],
                batch,
                worker_cache,
            );
            let mut out = Vec::with_capacity(shards.len());
            out.push(first);
            for h in handles {
                out.push(
                    h.join()
                        .unwrap_or_else(|_| Err("tag valid worker panicked".into())),
                );
            }
            out
        });

        let mut merged = Vec::with_capacity(n_genes);
        for res in shard_results {
            merged.extend(res?);
        }
        merged
    };

    let (tag_exact, lex_anchor) = score_exact_and_lex(
        &valid,
        &sorted_gids,
        &postings,
        &term_df,
        &query_term_indices,
        num_uniq_terms,
        n_genes,
        exact_n_genes,
        tag_exact_weight,
        lex_anchor_weight,
        total_genes_est,
        tag_idf_enabled,
        tag_df_cap,
    );
    Ok(ExactAndLexResult {
        tag_exact,
        lex_anchor,
    })
}

/// Step 4 of `tag_exact_and_lex`: Tier-1 and lex_anchor scoring over the
/// validity mask (shared by the validated and `skip_validation` paths).
#[allow(clippy::too_many_arguments)]
pub fn score_exact_and_lex<T: Clone>(
    valid: &[bool],
    sorted_gids: &[T],
    postings: &[Vec<u32>],
    term_df: &[usize],
    query_term_indices: &[usize],
    num_uniq_terms: usize,
    n_genes: usize,
    exact_n_genes: usize,
    tag_exact_weight: f64,
    lex_anchor_weight: f64,
    total_genes_est: usize,
    tag_idf_enabled: bool,
    tag_df_cap: f64,
) -> (Vec<(T, f64)>, Vec<(T, f64)>) {
    // Generic over the id type: `String` gene_ids (SQL scans) or `u32`
    // document numbers (tag index sidecar, gene_id order). The order and ties
    // of both outputs depend only on the positions in `sorted_gids`, so the
    // two id types give the same rows.
    // Step 4: Dense Vec scoring (zero HashMaps, zero String sorts).
    // Apply optional tag_df_cap filter (tags covering > tag_df_cap * exact_n_genes
    // are dropped from Tier 1 while still contributing to lex_anchor below).
    let mut term_active: Vec<bool> = vec![true; num_uniq_terms];
    if tag_df_cap > 0.0 && exact_n_genes > 0 {
        let cap_n = exact_n_genes as f64;
        for t_idx in 0..num_uniq_terms {
            if (term_df[t_idx] as f64) / cap_n > tag_df_cap {
                term_active[t_idx] = false;
            }
        }
    }

    let mut tag_exact: Vec<(T, f64)> = Vec::new();
    if tag_idf_enabled {
        // Exact match to Python's IDF loop over sorted(set(_effective_terms)):
        // accumulate in lexicographical term order, preserving first-seen
        // insertion order, then stable-sort descending by score.
        let log_n = if exact_n_genes > 1 {
            (exact_n_genes as f64).ln()
        } else {
            1.0
        };
        let mut tag_pos: Vec<u32> = vec![u32::MAX; n_genes];
        for t_idx in 0..num_uniq_terms {
            if !term_active[t_idx] {
                continue;
            }
            let df = term_df[t_idx];
            let idf = if exact_n_genes > 1 && df >= 1 {
                ((exact_n_genes as f64) / (df as f64)).ln() / log_n
            } else {
                1.0
            };
            let w = idf * tag_exact_weight;
            for &g in &postings[t_idx] {
                let gi = g as usize;
                if !valid[gi] {
                    continue;
                }
                let tp = tag_pos[gi];
                if tp != u32::MAX {
                    tag_exact[tp as usize].1 += w;
                } else {
                    tag_pos[gi] = tag_exact.len() as u32;
                    tag_exact.push((sorted_gids[gi].clone(), w));
                }
            }
        }
        tag_exact.sort_by(|a, b| b.1.total_cmp(&a.1));
    } else {
        // Non-IDF Tier 1: count over active unique terms, emitted in ascending gene_id order.
        let mut counts: Vec<u32> = vec![0; n_genes];
        for t_idx in 0..num_uniq_terms {
            if !term_active[t_idx] {
                continue;
            }
            for &g in &postings[t_idx] {
                let gi = g as usize;
                if valid[gi] {
                    counts[gi] += 1;
                }
            }
        }
        for (gi, &c) in counts.iter().enumerate() {
            if c > 0 {
                tag_exact.push((sorted_gids[gi].clone(), (c as f64) * tag_exact_weight));
            }
        }
    }

    // lex_anchor: iterate query_terms in exact caller order (preserving duplicates
    // and exact first-seen insertion order across postings in ascending gene_id order).
    let mut lex_pos: Vec<u32> = vec![u32::MAX; n_genes];
    let mut lex_anchor: Vec<(T, f64)> = Vec::new();
    let cap = 2.0 * lex_anchor_weight;
    let denom_n = total_genes_est as f64;
    for &t_idx in query_term_indices.iter() {
        let tf = term_df[t_idx];
        if tf == 0 {
            continue;
        }
        let idf = (denom_n / (tf as f64)).ln();
        let boost = (idf * lex_anchor_weight).min(cap);
        if boost > 1.0 {
            for &g in &postings[t_idx] {
                let gi = g as usize;
                if !valid[gi] {
                    continue;
                }
                let lp = lex_pos[gi];
                if lp != u32::MAX {
                    lex_anchor[lp as usize].1 += boost;
                } else {
                    lex_pos[gi] = lex_anchor.len() as u32;
                    lex_anchor.push((sorted_gids[gi].clone(), boost));
                }
            }
        }
    }

    (tag_exact, lex_anchor)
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
    with_conn(path, cache_size, |conn| {
        run_prefix(conn, sql, params, weight)
    })
}

pub fn run_prefix(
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
    use crate::kernels::scan::{clear_pool, clear_pool_path};
    use std::sync::Mutex;

    static SERIAL: Mutex<()> = Mutex::new(());

    fn make_db(name: &str) -> String {
        let p =
            std::env::temp_dir().join(format!("cymatix_tags_{}_{}.db", name, std::process::id()));
        let _ = std::fs::remove_file(&p);
        let c = Connection::open(&p).unwrap();
        c.execute_batch(
            "PRAGMA journal_mode=WAL; \
             CREATE TABLE genes (gene_id TEXT PRIMARY KEY, chromatin INTEGER); \
             CREATE TABLE promoter_index (gene_id TEXT, tag_type TEXT, tag_value TEXT); \
             CREATE INDEX idx_promoter_cover ON promoter_index(tag_value, gene_id); \
             CREATE INDEX idx_genes_id_chromatin ON genes(gene_id, chromatin); \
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
        let res = tag_postings(
            &path,
            rows_sql,
            &rows_params,
            valid_sql,
            &valid_params,
            -2000,
        )
        .unwrap();
        assert_eq!(
            res.postings.get("alpha").unwrap(),
            &vec!["g1".to_string(), "g1".to_string(), "g2".to_string()]
        );
        assert!(!res.postings.contains_key("missing"));
        let df = res.term_df.expect("term_df populated when valid non-empty");
        assert_eq!(df.get("alpha"), Some(&4));
        assert_eq!(df.get("missing"), None);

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
        for s in ["", "-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{}", path, s));
        }
    }

    #[test]
    fn inverted_parallel_exact_and_lex_matches_serial_and_handles_duplicates() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        clear_pool();
        let path = make_db("inverted");
        let rows_sql = "SELECT tag_value, gene_id FROM promoter_index WHERE tag_value IN (?,?)";
        let valid_prefix = "SELECT g.gene_id FROM genes g WHERE g.chromatin < ? AND g.gene_id IN (";
        let rows_params = vec![Value::Text("alpha".into()), Value::Text("alphabet".into())];
        let valid_params = vec![Value::Integer(2)];
        // Duplicate 'alpha' in query_terms must boost lex_anchor twice, tag_exact once per unique term.
        let qterms = vec!["alpha".into(), "alpha".into(), "alphabet".into()];

        let serial = tag_exact_and_lex(
            &path,
            rows_sql,
            &rows_params,
            valid_prefix,
            &valid_params,
            &qterms,
            3.0,
            1.5,
            100,
            -2000,
            1,
            1,
            false,
            0.0,
            false,
            &[],
        )
        .unwrap();
        // g1 has 2 postings for 'alpha' -> 6.0; g2 has 1 'alpha' + 1 'alphabet' -> 6.0
        assert_eq!(
            serial.tag_exact,
            vec![("g1".into(), 6.0), ("g2".into(), 6.0)]
        );
        assert_eq!(serial.lex_anchor.len(), 2);

        for w in [2, 4] {
            let par = tag_exact_and_lex(
                &path,
                rows_sql,
                &rows_params,
                valid_prefix,
                &valid_params,
                &qterms,
                3.0,
                1.5,
                100,
                -2000,
                1,
                w,
                false,
                0.0,
                false,
                &[],
            )
            .unwrap();
            assert_eq!(par, serial, "mismatch at workers={}", w);
        }

        // Verify tag_idf_enabled + tag_df_cap: in make_db, total genes = 3 (g1, g2, g_cold).
        // 'alpha' has df=3 (3/3 = 1.0 > 0.5 -> dropped by df_cap=0.5);
        // 'alphabet' has df=1 (1/3 = 0.333 <= 0.5 -> kept, idf = ln(3/1)/ln(3) = 1.0 -> 3.0).
        let idf_cap = tag_exact_and_lex(
            &path,
            rows_sql,
            &rows_params,
            valid_prefix,
            &valid_params,
            &qterms,
            3.0,
            1.5,
            100,
            -2000,
            1,
            2,
            true,
            0.5,
            false,
            &[],
        )
        .unwrap();

        // skip_validation treats every posting's gene as valid: on this DB the
        // cold gene and the orphan posting then appear, which is exactly why the
        // caller only passes it for a store snapshot with no cold genes and no
        // orphans. Without those two ids the output is the validated one.
        let skipped = tag_exact_and_lex(
            &path,
            rows_sql,
            &rows_params,
            valid_prefix,
            &valid_params,
            &qterms,
            3.0,
            1.5,
            100,
            -2000,
            1,
            1,
            false,
            0.0,
            true,
            &[],
        )
        .unwrap();
        assert!(skipped.tag_exact.iter().any(|(g, _)| g == "g_cold"));
        assert!(skipped.tag_exact.iter().any(|(g, _)| g == "orphan"));
        let keep = |v: &Vec<(String, f64)>| -> Vec<(String, f64)> {
            v.iter()
                .filter(|(g, _)| g != "g_cold" && g != "orphan")
                .cloned()
                .collect()
        };
        assert_eq!(keep(&skipped.tag_exact), serial.tag_exact);
        assert_eq!(keep(&skipped.lex_anchor), keep(&serial.lex_anchor));
        // Skipping with the invalid ids excluded is the validated output, exactly
        // (they stay in term_df, as on the validating path).
        let excl = vec!["g_cold".to_string(), "orphan".to_string()];
        for idf_cap_on in [(false, 0.0), (true, 0.5)] {
            let validated = tag_exact_and_lex(
                &path,
                rows_sql,
                &rows_params,
                valid_prefix,
                &valid_params,
                &qterms,
                3.0,
                1.5,
                100,
                -2000,
                1,
                1,
                idf_cap_on.0,
                idf_cap_on.1,
                false,
                &[],
            )
            .unwrap();
            let excluded = tag_exact_and_lex(
                &path,
                rows_sql,
                &rows_params,
                valid_prefix,
                &valid_params,
                &qterms,
                3.0,
                1.5,
                100,
                -2000,
                1,
                1,
                idf_cap_on.0,
                idf_cap_on.1,
                true,
                &excl,
            )
            .unwrap();
            assert_eq!(excluded, validated);
        }

        // With a party/prefilter bind on the validity clause the snapshot does
        // not cover it: skip_validation is ignored and the scan validates.
        let party_prefix =
            "SELECT g.gene_id FROM genes g WHERE g.chromatin < ? AND ? IS NOT NULL AND g.gene_id IN (";
        let party_params = vec![Value::Integer(2), Value::Text("p".into())];
        let with_party = tag_exact_and_lex(
            &path,
            rows_sql,
            &rows_params,
            party_prefix,
            &party_params,
            &qterms,
            3.0,
            1.5,
            100,
            -2000,
            1,
            1,
            false,
            0.0,
            true,
            &[],
        )
        .unwrap();
        assert_eq!(with_party, serial);
        assert_eq!(idf_cap.tag_exact.len(), 1);
        assert_eq!(idf_cap.tag_exact[0].0, "g2");
        assert!((idf_cap.tag_exact[0].1 - 3.0).abs() < 1e-12);
        // lex_anchor still sees all query_terms unaffected by tag_df_cap.
        assert_eq!(idf_cap.lex_anchor, serial.lex_anchor);

        clear_pool_path(&path);
        for s in ["", "-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{}", path, s));
        }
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
        for s in ["", "-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{}", path, s));
        }
    }
}
