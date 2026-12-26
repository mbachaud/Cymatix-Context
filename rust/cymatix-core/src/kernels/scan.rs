//! Authority scan: read the authority heads straight from SQLite and score
//! them with `authority::row_boost`, without building Python rows (#552).
//!
//! The caller passes the exact SELECT prefix Python would run (built from
//! `storage.ddl`, ending in `IN (`), the candidate ids and the batch size.
//! Batches, SQL and therefore row order are identical to the Python fetch.
//! Only rows that matter come back: a positive boost, or `None` where
//! Python must decide; each carries its row position so the caller can
//! apply boosts in the original order.
//!
//! When `include_access_rate` is true, the SELECT also projects the 5th
//! covering-index column (`instr(epigenetics, '"recent_accesses":[]')`), and
//! rows where that column is `0` are collected into `access_maybe` in exact
//! batch/row order — eliminating a second SQLite scan of `idx_genes_authority`.
//!
//! Parallel sharding (`workers > 1` or `workers == 0` auto for pools >= 4,000)
//! splits `ids` along exact `batch` boundaries across pooled read-only
//! connections via `std::thread::scope`, dividing negative-KiB `cache_size`
//! across active workers to keep total page-cache RAM bounded, and degrades
//! cleanly to serial execution when global active scan workers are saturated.

use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use rusqlite::types::ValueRef;
use rusqlite::{params_from_iter, Connection, OpenFlags};

use crate::kernels::authority::{row_boost, Col};

/// Maximum idle connections retained in the pool per store path.
const MAX_POOL_PER_PATH: usize = 8;

/// Hard ceiling on parallel workers per scan call.
pub const MAX_SCAN_WORKERS: usize = 8;

/// Global concurrent extra-worker budget across all in-flight scans.
/// When concurrent callers saturate this, new scans degrade to 1 thread.
const MAX_GLOBAL_EXTRA_WORKERS: usize = 8;

/// Below this candidate count, `workers == 0` (auto) stays single-threaded
/// to avoid thread-spawn overhead on small queries.
const MIN_PARALLEL_IDS: usize = 4_000;

/// Auto worker cap when `workers == 0`.
const DEFAULT_MAX_WORKERS: usize = 4;

/// Minimum per-worker KiB cache floor when splitting a negative-KiB budget.
const MIN_WORKER_CACHE_KIB: i64 = -4096;

static ACTIVE_EXTRA_WORKERS: AtomicUsize = AtomicUsize::new(0);

/// One row the caller has to act on.
#[derive(Debug, Clone, PartialEq)]
pub struct Hit {
    pub pos: usize,
    pub gene_id: String,
    /// `Some(b)` with `b > 0`, or `None` = undecided (Python decides).
    pub boost: Option<f64>,
}

/// Output of `scan`: authority hits plus optional `access_rate` candidates.
#[derive(Debug, Clone, PartialEq)]
pub struct ScanResult {
    pub hits: Vec<Hit>,
    pub access_maybe: Vec<String>,
}

struct PooledConn {
    conn: Connection,
    cache_size: i64,
}

struct PathPool {
    generation: u64,
    conns: Vec<PooledConn>,
}

#[derive(Default)]
struct PoolState {
    by_key: HashMap<String, PathPool>,
    /// Maps raw input paths (and slash-normalized forms) to their canonical key
    /// so `clear_pool_path` still matches even if the file was unlinked/moved.
    aliases: HashMap<String, String>,
}

/// Warm read-only connections, per normalized store path. A connection is
/// taken for one scan and returned afterwards if its generation has not been
/// invalidated by `clear_pool_path` / `clear_pool`.
static POOL: Mutex<Option<PoolState>> = Mutex::new(None);

fn raw_norm(path: &str) -> String {
    #[cfg(windows)]
    {
        path.replace('/', "\\")
    }
    #[cfg(not(windows))]
    {
        path.to_string()
    }
}

fn norm_path_key(path: &str) -> String {
    if let Ok(canon) = std::fs::canonicalize(path) {
        return canon.to_string_lossy().into_owned();
    }
    raw_norm(path)
}

/// True when changing a connection from `old` to `new` would shrink SQLite's
/// page cache (forcing page evictions). Negative values are KiB (more negative
/// = larger cache); positive values are page counts.
fn is_cache_shrink(old: i64, new: i64) -> bool {
    if old < 0 && new < 0 {
        new > old
    } else if old > 0 && new > 0 {
        new < old
    } else {
        old != new
    }
}

fn take(path: &str, key: &str, cache_size: i64) -> rusqlite::Result<(Connection, u64)> {
    let (popped, gen) = {
        let mut g = POOL.lock().unwrap_or_else(|e| e.into_inner());
        let state = g.get_or_insert_with(PoolState::default);
        let rn = raw_norm(path);
        if rn != key {
            state.aliases.insert(rn, key.to_string());
        }
        if path != key {
            state.aliases.insert(path.to_string(), key.to_string());
        }
        let entry = state
            .by_key
            .entry(key.to_string())
            .or_insert_with(|| PathPool {
                generation: 0,
                conns: Vec::new(),
            });
        // 1. Prefer an idle connection with the exact requested cache_size
        //    (zero PRAGMA calls, zero page-cache eviction).
        // 2. Otherwise prefer a connection we can reuse without shrinking its
        //    warm cache (growing cache_size never evicts pages).
        // 3. Only shrink a warmer connection when the pool is already at cap;
        //    otherwise leave it warm for its own lane and open a fresh handle.
        let popped = if let Some(pos) = entry
            .conns
            .iter()
            .rposition(|pc| pc.cache_size == cache_size)
        {
            Some(entry.conns.remove(pos))
        } else if let Some(pos) = entry
            .conns
            .iter()
            .rposition(|pc| !is_cache_shrink(pc.cache_size, cache_size))
        {
            Some(entry.conns.remove(pos))
        } else if entry.conns.len() >= MAX_POOL_PER_PATH {
            Some(entry.conns.remove(0))
        } else {
            None
        };
        (popped, entry.generation)
    };
    // Lock is released before any SQLite C-API call (open or PRAGMA).
    if let Some(pc) = popped {
        if pc.cache_size != cache_size {
            pc.conn.pragma_update(None, "cache_size", cache_size)?;
        }
        return Ok((pc.conn, gen));
    }
    let c = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    c.busy_timeout(Duration::from_secs(10))?;
    c.pragma_update(None, "cache_size", cache_size)?;
    Ok((c, gen))
}

fn give(key: &str, conn: Connection, cache_size: i64, taken_gen: u64) {
    let mut g = POOL.lock().unwrap_or_else(|e| e.into_inner());
    let Some(state) = g.as_mut() else {
        return; // clear_pool() ran while we were in flight; drop conn
    };
    let Some(entry) = state.by_key.get_mut(key) else {
        return; // entry removed while we were in flight; drop conn
    };
    if entry.generation != taken_gen {
        return; // clear_pool_path() ran while we were in flight; drop conn
    }
    if entry.conns.len() < MAX_POOL_PER_PATH {
        entry.conns.push(PooledConn { conn, cache_size });
    }
}

/// Borrow a pooled read-only connection for `path` (with `cache_size`),
/// run `f`, and return the connection to the pool on `Ok` (respecting the
/// path's generation counter). Shared by `authority_scan` and `tags`.
pub(crate) fn with_conn<T, F>(path: &str, cache_size: i64, f: F) -> Result<T, String>
where
    F: FnOnce(&Connection) -> rusqlite::Result<T>,
{
    let key = norm_path_key(path);
    let (conn, gen) = take(path, &key, cache_size).map_err(|e| e.to_string())?;
    match f(&conn) {
        Ok(val) => {
            give(&key, conn, cache_size, gen);
            Ok(val)
        }
        Err(e) => Err(e.to_string()),
    }
}

/// Drop every pooled connection and invalidate all in-flight generations.
pub fn clear_pool() {
    let mut g = POOL.lock().unwrap_or_else(|e| e.into_inner());
    *g = None;
}

/// Drop the pooled connections of one store path (its store was closed) and
/// bump its generation so any in-flight scan drops its handle on completion
/// instead of re-pooling it.
pub fn clear_pool_path(path: &str) {
    let key = norm_path_key(path);
    let rn = raw_norm(path);
    let mut g = POOL.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(state) = g.as_mut() {
        let mut keys = Vec::new();
        keys.push(key);
        if let Some(k) = state.aliases.remove(path) {
            keys.push(k);
        }
        if let Some(k) = state.aliases.remove(&rn) {
            keys.push(k);
        }
        keys.push(rn);
        keys.push(path.to_string());
        for k in keys {
            if let Some(entry) = state.by_key.get_mut(&k) {
                entry.generation = entry.generation.wrapping_add(1);
                entry.conns.clear();
            }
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

pub(crate) fn effective_workers(ids_len: usize, batch: usize, workers: usize) -> usize {
    let num_batches = ids_len.div_ceil(batch);
    let requested = if workers == 0 {
        if ids_len >= MIN_PARALLEL_IDS {
            std::thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(1)
                .min(DEFAULT_MAX_WORKERS)
        } else {
            1
        }
    } else {
        workers.min(MAX_SCAN_WORKERS)
    };
    requested.min(num_batches).max(1)
}

/// Split a negative-KiB `cache_size` total budget across `eff` parallel
/// workers so multi-worker scans do not multiply process RAM by `eff`.
pub(crate) fn per_worker_cache_size(cache_size: i64, eff: usize) -> i64 {
    if eff <= 1 || cache_size >= 0 {
        return cache_size;
    }
    let split = cache_size / (eff as i64);
    split.min(MIN_WORKER_CACHE_KIB).max(cache_size)
}

/// RAII lease on `ACTIVE_EXTRA_WORKERS` so global extra scan threads stay bounded.
pub(crate) struct ExtraWorkerLease(pub(crate) usize);

impl ExtraWorkerLease {
    pub(crate) fn acquire(want_extra: usize) -> Self {
        if want_extra == 0 {
            return Self(0);
        }
        let mut cur = ACTIVE_EXTRA_WORKERS.load(Ordering::Relaxed);
        loop {
            let avail = MAX_GLOBAL_EXTRA_WORKERS.saturating_sub(cur);
            let grant = want_extra.min(avail);
            if grant == 0 {
                return Self(0);
            }
            match ACTIVE_EXTRA_WORKERS.compare_exchange_weak(
                cur,
                cur + grant,
                Ordering::AcqRel,
                Ordering::Relaxed,
            ) {
                Ok(_) => return Self(grant),
                Err(actual) => cur = actual,
            }
        }
    }
}

impl Drop for ExtraWorkerLease {
    fn drop(&mut self) {
        if self.0 > 0 {
            ACTIVE_EXTRA_WORKERS.fetch_sub(self.0, Ordering::Release);
        }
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
    include_access_rate: bool,
    workers: usize,
) -> Result<ScanResult, String> {
    if batch == 0 {
        return Err("batch size must be positive".into());
    }
    if ids.is_empty() {
        return Ok(ScanResult {
            hits: Vec::new(),
            access_maybe: Vec::new(),
        });
    }
    let key = norm_path_key(path);
    let wanted = effective_workers(ids.len(), batch, workers);
    let lease = ExtraWorkerLease::acquire(wanted.saturating_sub(1));
    let eff = 1 + lease.0;
    let worker_cache = per_worker_cache_size(cache_size, eff);

    if eff <= 1 {
        let (hits, access_maybe, _) = scan_shard(
            path,
            &key,
            sql_prefix,
            ids,
            terms,
            now,
            window,
            worker_cache,
            batch,
            include_access_rate,
        )?;
        return Ok(ScanResult { hits, access_maybe });
    }

    // Even batch distribution across `eff` workers (q + 1 for first r shards, q for rest).
    let num_batches = ids.len().div_ceil(batch);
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
        let end = ((batch_cursor + nb) * batch).min(ids.len());
        if start < end {
            shards.push(&ids[start..end]);
        }
        batch_cursor += nb;
    }

    let shard_results: Vec<Result<(Vec<Hit>, Vec<String>, usize), String>> =
        std::thread::scope(|s| {
            let mut handles = Vec::with_capacity(shards.len().saturating_sub(1));
            for &shard in &shards[1..] {
                let key_ref = &key;
                handles.push(s.spawn(move || {
                    scan_shard(
                        path,
                        key_ref,
                        sql_prefix,
                        shard,
                        terms,
                        now,
                        window,
                        worker_cache,
                        batch,
                        include_access_rate,
                    )
                }));
            }
            let first = scan_shard(
                path,
                &key,
                sql_prefix,
                shards[0],
                terms,
                now,
                window,
                worker_cache,
                batch,
                include_access_rate,
            );
            let mut out = Vec::with_capacity(shards.len());
            out.push(first);
            for h in handles {
                out.push(
                    h.join()
                        .unwrap_or_else(|_| Err("scan worker panicked".into())),
                );
            }
            out
        });

    let mut all_hits = Vec::new();
    let mut all_maybe = Vec::new();
    let mut pos_offset = 0usize;
    for res in shard_results {
        let (mut shard_hits, mut shard_maybe, seen) = res?;
        if pos_offset > 0 {
            for h in &mut shard_hits {
                h.pos += pos_offset;
            }
        }
        all_hits.append(&mut shard_hits);
        all_maybe.append(&mut shard_maybe);
        pos_offset += seen;
    }
    Ok(ScanResult {
        hits: all_hits,
        access_maybe: all_maybe,
    })
}

#[allow(clippy::too_many_arguments)]
fn scan_shard(
    path: &str,
    key: &str,
    sql_prefix: &str,
    ids: &[String],
    terms: &[String],
    now: f64,
    window: f64,
    cache_size: i64,
    batch: usize,
    include_access_rate: bool,
) -> Result<(Vec<Hit>, Vec<String>, usize), String> {
    let (conn, gen) = take(path, key, cache_size).map_err(|e| e.to_string())?;
    let res = run(
        &conn,
        sql_prefix,
        ids,
        terms,
        now,
        window,
        batch,
        include_access_rate,
    );
    match res {
        Ok(val) => {
            give(key, conn, cache_size, gen);
            Ok(val)
        }
        Err(e) => Err(e.to_string()),
    }
}

#[allow(clippy::too_many_arguments)]
fn run(
    conn: &Connection,
    sql_prefix: &str,
    ids: &[String],
    terms: &[String],
    now: f64,
    window: f64,
    batch: usize,
    include_access_rate: bool,
) -> rusqlite::Result<(Vec<Hit>, Vec<String>, usize)> {
    let mut hits = Vec::new();
    let mut access_maybe = Vec::new();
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
            let maybe = include_access_rate && matches!(r.get_ref(4)?, ValueRef::Integer(0));
            if keep || maybe {
                // gene_id must be text, as Python reads it; anything else
                // aborts the scan and the caller takes the Python path.
                let gid: String = r.get(0)?;
                if maybe {
                    if keep {
                        access_maybe.push(gid.clone());
                    } else {
                        access_maybe.push(gid);
                        pos += 1;
                        continue;
                    }
                }
                if keep {
                    hits.push(Hit {
                        pos,
                        gene_id: gid,
                        boost: b,
                    });
                }
            }
            pos += 1;
        }
    }
    Ok((hits, access_maybe, pos))
}

#[cfg(test)]
mod tests {
    use super::*;

    const HEADS: &str = "SELECT gene_id, \
        CASE WHEN typeof(source_id) IN ('text','null') THEN source_id ELSE x'00' END, \
        CASE WHEN typeof(promoter)='text' AND substr(promoter,1,12)='{\"domains\":[' \
        AND instr(promoter,']')>0 THEN substr(promoter,1,instr(promoter,']')) \
        ELSE substr(promoter,1,12) END, substr(epigenetics,1,48) FROM genes WHERE gene_id IN (";

    const HEADS_FUSED: &str = "SELECT gene_id, \
        CASE WHEN typeof(source_id) IN ('text','null') THEN source_id ELSE x'00' END, \
        CASE WHEN typeof(promoter)='text' AND substr(promoter,1,12)='{\"domains\":[' \
        AND instr(promoter,']')>0 THEN substr(promoter,1,instr(promoter,']')) \
        ELSE substr(promoter,1,12) END, substr(epigenetics,1,48), \
        instr(epigenetics,'\"recent_accesses\":[]') FROM genes WHERE gene_id IN (";

    fn db(name: &str, rows: &[(&str, Option<&str>, Option<&str>, Option<&str>)]) -> String {
        let p =
            std::env::temp_dir().join(format!("cymatix_scan_{}_{}.db", name, std::process::id()));
        let _ = std::fs::remove_file(&p);
        let c = Connection::open(&p).unwrap();
        c.execute_batch(
            "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics)",
        )
        .unwrap();
        for r in rows {
            c.execute(
                "INSERT INTO genes VALUES (?1,?2,?3,?4)",
                rusqlite::params![r.0, r.1, r.2, r.3],
            )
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
        let path = db(
            "basic",
            &[
                (
                    "a",
                    Some("src/fusion.py"),
                    Some("{\"domains\":[\"x\"]}"),
                    None,
                ),
                (
                    "b",
                    Some("docs/other.md"),
                    Some("{\"domains\":[\"Fusion\"]}"),
                    None,
                ),
                (
                    "c",
                    Some("docs/none.md"),
                    Some("{\"domains\":[\"x\"]}"),
                    None,
                ),
                ("d", Some("caf\u{e9}/fusion"), None, None),
                ("e", None, None, Some("{\"created_at\":99,\"x\":1}")),
            ],
        );
        let ids = t(&["e", "d", "c", "b", "a", "zz"]);
        let res = scan(
            &path,
            HEADS,
            &ids,
            &t(&["fusion"]),
            100.0,
            10.0,
            -2000,
            2,
            false,
            1,
        )
        .unwrap();
        let got: Vec<(usize, &str, Option<f64>)> = res
            .hits
            .iter()
            .map(|h| (h.pos, h.gene_id.as_str(), h.boost))
            .collect();
        assert_eq!(
            got,
            vec![
                (0, "d", None),
                (1, "e", Some(0.5)),
                (2, "b", Some(1.5)),
                (4, "a", Some(2.0))
            ]
        );
        assert!(res.access_maybe.is_empty());
        clear_pool();
    }

    #[test]
    fn missing_file_is_an_error() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        let p = std::env::temp_dir().join("cymatix_scan_definitely_missing.db");
        let _ = std::fs::remove_file(&p);
        assert!(scan(
            p.to_str().unwrap(),
            HEADS,
            &t(&["a"]),
            &t(&["x"]),
            0.0,
            1.0,
            -2000,
            500,
            false,
            1
        )
        .is_err());
    }

    #[test]
    fn pool_reuses_connections_normalizes_path_and_blocks_stale_give() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        clear_pool();
        let path = db("pool", &[("a", Some("fusion.py"), None, None)]);
        let key = norm_path_key(&path);
        for _ in 0..3 {
            let h = scan(
                &path,
                HEADS,
                &t(&["a"]),
                &t(&["fusion"]),
                0.0,
                1.0,
                -2000,
                500,
                false,
                1,
            )
            .unwrap();
            assert_eq!(h.hits.len(), 1);
        }
        let n = POOL
            .lock()
            .unwrap()
            .as_ref()
            .and_then(|s| s.by_key.get(&key).map(|e| e.conns.len()));
        assert_eq!(n, Some(1));
        // Updating cache_size reuses the connection and updates its cached pragma.
        let _ = scan(
            &path,
            HEADS,
            &t(&["a"]),
            &t(&["fusion"]),
            0.0,
            1.0,
            -4000,
            500,
            false,
            1,
        )
        .unwrap();
        let cs = POOL.lock().unwrap().as_ref().and_then(|s| {
            s.by_key
                .get(&key)
                .and_then(|e| e.conns.first())
                .map(|p| p.cache_size)
        });
        assert_eq!(cs, Some(-4000));

        // Simulate in-flight take() racing with clear_pool_path(): give() must NOT re-pool.
        let (conn, gen) = take(&path, &key, -4000).unwrap();
        let slash_path = path.replace('\\', "/");
        clear_pool_path(&slash_path);
        give(&key, conn, -4000, gen);
        let n_after = POOL
            .lock()
            .unwrap()
            .as_ref()
            .and_then(|s| s.by_key.get(&key).map(|e| e.conns.len()));
        assert_eq!(n_after, Some(0));

        std::fs::remove_file(&path).unwrap(); // no handle left open
        clear_pool();
    }

    #[test]
    fn parallel_and_fused_match_serial_exact_order() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        clear_pool();
        let p = std::env::temp_dir().join(format!("cymatix_scan_par_{}.db", std::process::id()));
        let _ = std::fs::remove_file(&p);
        let c = Connection::open(&p).unwrap();
        c.execute_batch(
            "PRAGMA journal_mode=WAL; \
             CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_id, promoter, epigenetics);",
        )
        .unwrap();
        let mut ids = Vec::new();
        for i in 0..600 {
            let gid = format!("g{:04}", i);
            let src = if i % 13 == 0 {
                Some("src/fusion.py")
            } else if i % 29 == 0 {
                Some("caf\u{e9}/fusion")
            } else {
                Some("docs/other.md")
            };
            let prom = if i % 17 == 0 {
                Some("{\"domains\":[\"Fusion\"]}")
            } else {
                Some("{\"domains\":[\"other\"]}")
            };
            let epi = match i % 5 {
                0 => Some("{\"created_at\":99,\"recent_accesses\":[]}"),
                1 => Some("{\"created_at\":50,\"recent_accesses\":[98]}"),
                2 => None,
                3 => Some("{\"created_at\":50, \"recent_accesses\": []}"),
                _ => Some("{\"created_at\":50,\"recent_accesses\":[]}"),
            };
            c.execute(
                "INSERT INTO genes VALUES (?1,?2,?3,?4)",
                rusqlite::params![&gid, src, prom, epi],
            )
            .unwrap();
            ids.push(gid);
        }
        // Interleave a missing id and reverse order so batch boundaries matter.
        ids.reverse();
        ids.insert(123, "missing_id".to_string());
        drop(c);

        let path = p.to_string_lossy().into_owned();
        let serial = scan(
            &path,
            HEADS_FUSED,
            &ids,
            &t(&["fusion"]),
            100.0,
            10.0,
            -2000,
            50,
            true,
            1,
        )
        .unwrap();
        assert!(!serial.hits.is_empty());
        assert!(!serial.access_maybe.is_empty());

        for w in [2, 4, 8] {
            let got = scan(
                &path,
                HEADS_FUSED,
                &ids,
                &t(&["fusion"]),
                100.0,
                10.0,
                -2000,
                50,
                true,
                w,
            )
            .unwrap();
            assert_eq!(got, serial, "mismatch with workers={}", w);
        }

        clear_pool_path(&path);
        for suffix in ["", "-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{}", path, suffix));
        }
        clear_pool();
    }

    #[test]
    fn per_worker_cache_budget_splits_evenly_with_floor() {
        assert_eq!(per_worker_cache_size(-65536, 1), -65536);
        assert_eq!(per_worker_cache_size(-65536, 4), -16384);
        assert_eq!(per_worker_cache_size(-8192, 4), -4096); // floor at 4 MiB
        assert_eq!(per_worker_cache_size(-2000, 4), -2000); // never exceeds caller budget
        assert_eq!(per_worker_cache_size(2000, 4), 2000); // positive page count untouched
    }

    #[test]
    fn pool_preserves_large_cache_lane_without_shrinking() {
        let _g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
        clear_pool();
        let path = db("lanes", &[("a", Some("fusion.py"), None, None)]);
        let key = norm_path_key(&path);

        // Warm a large-cache serial connection (-16384 KiB).
        let (c1, g1) = take(&path, &key, -16384).unwrap();
        give(&key, c1, -16384, g1);

        // Borrowing a smaller-cache parallel worker (-4096 KiB) must NOT shrink
        // the warm -16384 connection while the pool has headroom.
        let (c2, g2) = take(&path, &key, -4096).unwrap();
        give(&key, c2, -4096, g2);

        let sizes: Vec<i64> = POOL
            .lock()
            .unwrap()
            .as_ref()
            .unwrap()
            .by_key
            .get(&key)
            .unwrap()
            .conns
            .iter()
            .map(|pc| pc.cache_size)
            .collect();
        assert_eq!(sizes, vec![-16384, -4096]);

        // Subsequent takes for either lane hit exact matches with zero growth.
        for _ in 0..3 {
            let (ca, ga) = take(&path, &key, -16384).unwrap();
            give(&key, ca, -16384, ga);
            let (cb, gb) = take(&path, &key, -4096).unwrap();
            give(&key, cb, -4096, gb);
        }
        let n_after = POOL
            .lock()
            .unwrap()
            .as_ref()
            .unwrap()
            .by_key
            .get(&key)
            .unwrap()
            .conns
            .len();
        assert_eq!(n_after, 2);

        clear_pool_path(&path);
        std::fs::remove_file(&path).unwrap();
        clear_pool();
    }
}
