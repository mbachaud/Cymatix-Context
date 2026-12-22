//! Optional Rust kernels for cymatix-context (EXPERIMENTAL, issue #552).
//!
//! Every kernel decides an input only where it reproduces the Python
//! reference exactly and answers "undecided" (`None`) otherwise, so the
//! Python caller can fall back per item. See `cymatix_context/native.py`.

pub mod authority;
pub mod bm25;
pub mod coverage;
pub mod rrf;
pub mod scan;
pub mod tagidx;
pub mod tags;
pub mod tier;

/// Bump together with `ABI_VERSION` in `cymatix_context/native.py`.
/// 2: adds `authority_scan`.
/// 3: `authority_scan` returns `(hits, access_maybe)` with parallel workers.
/// 4: adds `tag_postings_scan` and `tag_prefix_scan`.
/// 5: adds `tag_exact_and_lex_scan` and `NativeRrfFuser`.
/// 6: inverted parallel `valid` + integer-interned `tag_exact_and_lex_scan`.
/// 7: `tag_exact_and_lex_scan` supports `tag_idf_enabled` and `tag_df_cap`.
/// 8: adds Tantivy Block-Max WAND BM25 sidecar (`bm25_build_from_sqlite`, `bm25_search`, `clear_bm25_pool`).
/// 9: adds Rust-held tier handles (`NativeTier`, `tag_exact_and_lex_scan_h`,
///    `tag_prefix_scan_h`, `tier_union_len`) and `NativeLazyRrf`.
/// 10: opt-in v2 multi-field Tantivy schema (`bm25_build_from_sqlite(schema=)`)
///     and per-field boosts on `bm25_search(exact_boost=, stem_boost=, meta_boost=)`.
pub const ABI_VERSION: u32 = 10;

#[cfg(feature = "python")]
mod py {
    use std::collections::HashMap;

    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyBytes, PyFloat, PyInt, PyString};
    use rusqlite::types::Value as SqlValue;

    use crate::authority::{row_boost, Col};

    fn py_to_sql_values(params: &Bound<'_, PyAny>) -> PyResult<Vec<SqlValue>> {
        let mut out = Vec::with_capacity(params.len().unwrap_or(0));
        for item in params.try_iter()? {
            let v = item?;
            if v.is_none() {
                out.push(SqlValue::Null);
            } else if let Ok(b) = v.cast::<PyBool>() {
                out.push(SqlValue::Integer(if b.is_true() { 1 } else { 0 }));
            } else if let Ok(i) = v.cast::<PyInt>() {
                out.push(SqlValue::Integer(i.extract::<i64>()?));
            } else if let Ok(f) = v.cast::<PyFloat>() {
                out.push(SqlValue::Real(f.extract::<f64>()?));
            } else if let Ok(s) = v.cast::<PyString>() {
                out.push(SqlValue::Text(s.to_str()?.to_string()));
            } else if let Ok(b) = v.cast::<PyBytes>() {
                out.push(SqlValue::Blob(b.as_bytes().to_vec()));
            } else {
                return Err(pyo3::exceptions::PyTypeError::new_err(
                    "unsupported SQL parameter type",
                ));
            }
        }
        Ok(out)
    }

    fn col<'a>(v: &'a Bound<'_, PyAny>) -> Col<'a> {
        if v.is_none() {
            return Col::Missing;
        }
        match v.cast::<PyString>() {
            // to_str fails on lone surrogates: leave those to Python.
            Ok(s) => match s.to_str() {
                Ok(t) => Col::Text(t),
                Err(_) => Col::Other,
            },
            Err(_) => Col::Other,
        }
    }

    /// Per-row authority boost; `None` where Python must decide.
    ///
    /// `rows` items are indexable as (gene_id, source_id, promoter,
    /// epigenetics): `sqlite3.Row` or tuples.
    #[pyfunction]
    fn authority_boosts(
        rows: &Bound<'_, PyAny>,
        lower_terms: Vec<String>,
        now: f64,
        window: f64,
    ) -> PyResult<Vec<Option<f64>>> {
        let mut out = Vec::with_capacity(rows.len().unwrap_or(0));
        for row in rows.try_iter()? {
            let row = row?;
            let s = row.get_item(1)?;
            let p = row.get_item(2)?;
            let e = row.get_item(3)?;
            out.push(row_boost(col(&s), col(&p), col(&e), &lower_terms, now, window));
        }
        Ok(out)
    }

    /// Read the authority heads from `db_path` and score them in Rust.
    ///
    /// Runs `sql_prefix` + placeholders + `)` over `gene_ids` in contiguous
    /// batches of `batch`, exactly as the Python fetch does, with the GIL
    /// released. Returns `(hits, access_maybe)` where `hits` holds
    /// `(row_position, gene_id, boost)` for rows with a positive boost and
    /// `(row_position, gene_id, None)` for rows Python must decide, and
    /// `access_maybe` holds gene_ids whose 5th column (`recent_accesses` empty
    /// check) is 0 when `include_access_rate=true`.
    #[pyfunction]
    #[pyo3(signature = (db_path, sql_prefix, gene_ids, lower_terms, now, window, cache_size, batch, include_access_rate=false, workers=0))]
    #[allow(clippy::too_many_arguments)]
    fn authority_scan(
        py: Python<'_>,
        db_path: String,
        sql_prefix: String,
        gene_ids: Vec<String>,
        lower_terms: Vec<String>,
        now: f64,
        window: f64,
        cache_size: i64,
        batch: usize,
        include_access_rate: bool,
        workers: usize,
    ) -> PyResult<(Vec<(usize, String, Option<f64>)>, Vec<String>)> {
        let res = py.detach(|| {
            crate::scan::scan(
                &db_path,
                &sql_prefix,
                &gene_ids,
                &lower_terms,
                now,
                window,
                cache_size,
                batch,
                include_access_rate,
                workers,
            )
        });
        match res {
            Ok(sr) => Ok((
                sr.hits.into_iter().map(|h| (h.pos, h.gene_id, h.boost)).collect(),
                sr.access_maybe,
            )),
            Err(msg) => Err(pyo3::exceptions::PyRuntimeError::new_err(msg)),
        }
    }

    /// Run exact-tag postings fetch + validity filter + per-term sort + term_df
    /// in Rust with the GIL released.
    #[pyfunction]
    fn tag_postings_scan(
        py: Python<'_>,
        db_path: String,
        rows_sql: String,
        rows_params: &Bound<'_, PyAny>,
        valid_sql: String,
        valid_params: &Bound<'_, PyAny>,
        cache_size: i64,
    ) -> PyResult<(HashMap<String, Vec<String>>, Option<HashMap<String, usize>>)> {
        let rp = py_to_sql_values(rows_params)?;
        let vp = py_to_sql_values(valid_params)?;
        let res = py.detach(|| {
            crate::tags::tag_postings(&db_path, &rows_sql, &rp, &valid_sql, &vp, cache_size)
        });
        match res {
            Ok(pr) => Ok((pr.postings, pr.term_df)),
            Err(msg) => Err(pyo3::exceptions::PyRuntimeError::new_err(msg)),
        }
    }

    /// Run Tier-2 prefix-tag SQL in Rust and score `match_count * weight` with
    /// the GIL released.
    #[pyfunction]
    fn tag_prefix_scan(
        py: Python<'_>,
        db_path: String,
        sql: String,
        params: &Bound<'_, PyAny>,
        weight: f64,
        cache_size: i64,
    ) -> PyResult<Vec<(String, f64)>> {
        let sp = py_to_sql_values(params)?;
        let res = py.detach(|| crate::tags::tag_prefix(&db_path, &sql, &sp, weight, cache_size));
        match res {
            Ok(rows) => Ok(rows),
            Err(msg) => Err(pyo3::exceptions::PyRuntimeError::new_err(msg)),
        }
    }

    /// Run exact-tag postings fetch + inverted parallel validity check +
    /// Tier-1 scoring + lex_anchor scoring in one Rust pass with GIL released.
    #[pyfunction]
    #[pyo3(signature = (db_path, rows_sql, rows_params, valid_prefix_sql, valid_prefix_params, query_terms, tag_exact_weight, lex_anchor_weight, total_genes_est, cache_size, batch=500, workers=1, tag_idf_enabled=false, tag_df_cap=0.0, skip_validation=false, exclude=Vec::new()))]
    #[allow(clippy::too_many_arguments)]
    fn tag_exact_and_lex_scan(
        py: Python<'_>,
        db_path: String,
        rows_sql: String,
        rows_params: &Bound<'_, PyAny>,
        valid_prefix_sql: String,
        valid_prefix_params: &Bound<'_, PyAny>,
        query_terms: Vec<String>,
        tag_exact_weight: f64,
        lex_anchor_weight: f64,
        total_genes_est: usize,
        cache_size: i64,
        batch: usize,
        workers: usize,
        tag_idf_enabled: bool,
        tag_df_cap: f64,
        skip_validation: bool,
        exclude: Vec<String>,
    ) -> PyResult<(Vec<(String, f64)>, Vec<(String, f64)>)> {
        let rp = py_to_sql_values(rows_params)?;
        let vp = py_to_sql_values(valid_prefix_params)?;
        let res = py.detach(|| {
            crate::tags::tag_exact_and_lex(
                &db_path,
                &rows_sql,
                &rp,
                &valid_prefix_sql,
                &vp,
                &query_terms,
                tag_exact_weight,
                lex_anchor_weight,
                total_genes_est,
                cache_size,
                batch,
                workers,
                tag_idf_enabled,
                tag_df_cap,
                skip_validation,
                &exclude,
            )
        });
        match res {
            Ok(r) => Ok((r.tag_exact, r.lex_anchor)),
            Err(msg) => Err(pyo3::exceptions::PyRuntimeError::new_err(msg)),
        }
    }

    /// A tier's `(gene_id, score)` pairs held in Rust, original order. Holds
    /// either gene_id strings (`kind == "str"`) or tag index sidecar document
    /// numbers (`kind == "ord"`); every method gives the same answer for both.
    #[pyclass(name = "NativeTier", frozen)]
    struct PyTier {
        inner: crate::tier::Tier,
    }

    #[pymethods]
    impl PyTier {
        fn __len__(&self) -> usize {
            self.inner.len()
        }

        /// `"str"` (gene_id strings) or `"ord"` (sidecar document numbers).
        #[getter]
        fn kind(&self) -> &'static str {
            self.inner.kind()
        }

        /// Materialize as a Python list (the legacy return shape).
        fn to_list(&self, py: Python<'_>) -> Vec<(String, f64)> {
            let inner = self.inner.clone();
            py.detach(|| inner.to_pairs().as_ref().clone())
        }

        /// `[(index, score) | None]`: first occurrence of each id.
        fn lookup(&self, py: Python<'_>, ids: Vec<String>) -> Vec<Option<(usize, f64)>> {
            let inner = self.inner.clone();
            py.detach(|| inner.lookup(&ids))
        }
    }

    fn tier(pairs: Vec<(String, f64)>) -> PyTier {
        PyTier { inner: crate::tier::Tier::Str(std::sync::Arc::new(pairs)) }
    }

    fn ord_tier(idx: &std::sync::Arc<crate::tagidx::TagIdx>, pairs: Vec<(u32, f64)>) -> PyTier {
        PyTier {
            inner: crate::tier::Tier::Ord { idx: idx.clone(), pairs: std::sync::Arc::new(pairs) },
        }
    }

    /// `tag_prefix_scan` returning a `NativeTier` handle.
    #[pyfunction]
    fn tag_prefix_scan_h(
        py: Python<'_>,
        db_path: String,
        sql: String,
        params: &Bound<'_, PyAny>,
        weight: f64,
        cache_size: i64,
    ) -> PyResult<PyTier> {
        let sp = py_to_sql_values(params)?;
        py.detach(|| crate::tags::tag_prefix(&db_path, &sql, &sp, weight, cache_size))
            .map(tier)
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)
    }

    /// `tag_exact_and_lex_scan` returning `(NativeTier, NativeTier)` handles.
    #[pyfunction]
    #[pyo3(signature = (db_path, rows_sql, rows_params, valid_prefix_sql, valid_prefix_params, query_terms, tag_exact_weight, lex_anchor_weight, total_genes_est, cache_size, batch=500, workers=1, tag_idf_enabled=false, tag_df_cap=0.0, skip_validation=false, exclude=Vec::new()))]
    #[allow(clippy::too_many_arguments)]
    fn tag_exact_and_lex_scan_h(
        py: Python<'_>,
        db_path: String,
        rows_sql: String,
        rows_params: &Bound<'_, PyAny>,
        valid_prefix_sql: String,
        valid_prefix_params: &Bound<'_, PyAny>,
        query_terms: Vec<String>,
        tag_exact_weight: f64,
        lex_anchor_weight: f64,
        total_genes_est: usize,
        cache_size: i64,
        batch: usize,
        workers: usize,
        tag_idf_enabled: bool,
        tag_df_cap: f64,
        skip_validation: bool,
        exclude: Vec<String>,
    ) -> PyResult<(PyTier, PyTier)> {
        let rp = py_to_sql_values(rows_params)?;
        let vp = py_to_sql_values(valid_prefix_params)?;
        let res = py.detach(|| {
            crate::tags::tag_exact_and_lex(
                &db_path, &rows_sql, &rp, &valid_prefix_sql, &vp, &query_terms,
                tag_exact_weight, lex_anchor_weight, total_genes_est, cache_size,
                batch, workers, tag_idf_enabled, tag_df_cap, skip_validation, &exclude,
            )
        });
        match res {
            Ok(r) => Ok((tier(r.tag_exact), tier(r.lex_anchor))),
            Err(msg) => Err(pyo3::exceptions::PyRuntimeError::new_err(msg)),
        }
    }

    /// EXPERIMENTAL probe: `(cov, prox)` per id, reading `content` from the store.
    #[pyfunction]
    fn coverage_scan(
        py: Python<'_>,
        db_path: String,
        ids: Vec<String>,
        query: String,
        cache_size: i64,
    ) -> PyResult<Vec<(f64, f64)>> {
        py.detach(|| crate::coverage::coverage_scan(&db_path, &ids, &query, cache_size))
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)
    }

    /// EXPERIMENTAL probe: `(cov, prox)` per given document text.
    #[pyfunction]
    fn coverage_features(py: Python<'_>, query: String, docs: Vec<String>) -> Vec<(f64, f64)> {
        py.detach(|| crate::coverage::coverage_features(&query, &docs))
    }

    /// Build the tag index sidecar; `(n_docs, n_tags, n_postings, n_skipped, bytes)`.
    #[pyfunction]
    fn tagidx_build(py: Python<'_>, db_path: String, out_path: String, gen: i64) -> PyResult<(u64, u64, u64, u64, u64)> {
        py.detach(|| crate::tagidx::build(&db_path, &out_path, gen))
            .map(|s| (s.n_docs, s.n_tags, s.n_postings, s.n_skipped, s.bytes))
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)
    }

    /// Tier 1 + lex_anchor from the sidecar (generation `gen` or an error).
    #[pyfunction]
    #[pyo3(signature = (idx_path, gen, query_terms, tag_exact_weight, lex_anchor_weight, total_genes_est, tag_idf_enabled=false, tag_df_cap=0.0, handles=false, exclude=Vec::new()))]
    #[allow(clippy::too_many_arguments)]
    fn tagidx_exact_and_lex(
        py: Python<'_>,
        idx_path: String,
        gen: i64,
        query_terms: Vec<String>,
        tag_exact_weight: f64,
        lex_anchor_weight: f64,
        total_genes_est: usize,
        tag_idf_enabled: bool,
        tag_df_cap: f64,
        handles: bool,
        exclude: Vec<String>,
    ) -> PyResult<Py<PyAny>> {
        let ix = py
            .detach(|| crate::tagidx::get(&idx_path, gen))
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)?;
        if handles {
            // Document numbers end to end; strings only for ids asked for.
            let (te, la) = py.detach(|| {
                ix.exact_and_lex_ord(
                    &query_terms, tag_exact_weight, lex_anchor_weight, total_genes_est,
                    tag_idf_enabled, tag_df_cap, &exclude,
                )
            });
            Ok((ord_tier(&ix, te), ord_tier(&ix, la)).into_pyobject(py)?.into_any().unbind())
        } else {
            let r = py.detach(|| {
                ix.exact_and_lex(
                    &query_terms, tag_exact_weight, lex_anchor_weight, total_genes_est,
                    tag_idf_enabled, tag_df_cap, &exclude,
                )
            });
            Ok((r.tag_exact, r.lex_anchor).into_pyobject(py)?.into_any().unbind())
        }
    }

    /// Tier 2 from the sidecar: `bounds` are the prefix SQL's `[lo, hi)` pairs.
    #[pyfunction]
    #[pyo3(signature = (idx_path, gen, bounds, weight, handle=false, exclude=Vec::new()))]
    fn tagidx_prefix(
        py: Python<'_>,
        idx_path: String,
        gen: i64,
        bounds: Vec<(String, String)>,
        weight: f64,
        handle: bool,
        exclude: Vec<String>,
    ) -> PyResult<Py<PyAny>> {
        let ix = py
            .detach(|| crate::tagidx::get(&idx_path, gen))
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)?;
        if handle {
            let pairs = py.detach(|| ix.prefix_ord(&bounds, weight, &exclude));
            Ok(Py::new(py, ord_tier(&ix, pairs))?.into_any())
        } else {
            let pairs = py.detach(|| ix.prefix(&bounds, weight, &exclude));
            Ok(pairs.into_pyobject(py)?.into_any().unbind())
        }
    }

    /// Feature marker: the tag scans and sidecar readers accept `exclude`
    /// (the snapshot's cold documents). Additive; `native.has("tag_clean_exclude")`.
    #[pyfunction]
    fn tag_clean_exclude() -> bool {
        true
    }

    /// Drop the cached sidecar map for `path` (all with None).
    #[pyfunction]
    #[pyo3(signature = (path=None))]
    fn tagidx_release(path: Option<String>) {
        crate::tagidx::release(path.as_deref());
    }

    /// Feature marker: the tag_exact_and_lex scans accept `skip_validation`
    /// (additive; `native.has("tag_scan_skip_validation")`, no ABI bump).
    #[pyfunction]
    fn tag_scan_skip_validation() -> bool {
        true
    }

    /// Distinct gene_ids across tiers.
    #[pyfunction]
    fn tier_union_len(py: Python<'_>, tiers: Vec<Py<PyTier>>) -> usize {
        let lists: Vec<crate::tier::Tier> = tiers.iter().map(|t| t.get().inner.clone()).collect();
        py.detach(|| crate::tier::union_len_tiers(&lists))
    }

    /// RRF that keeps tiers and scores only the ids asked for (exact vs
    /// `NativeRrfFuser`). Tiers come in as handles or plain lists.
    #[pyclass(name = "NativeLazyRrf")]
    struct PyLazyRrf {
        inner: crate::tier::LazyRrf,
    }

    #[pymethods]
    impl PyLazyRrf {
        #[new]
        fn new(k: usize, gate_top_m: usize, gate_min_score: f64) -> Self {
            Self { inner: crate::tier::LazyRrf::new(k, gate_top_m, gate_min_score) }
        }

        fn add_tier(&mut self, pairs: Vec<(String, f64)>, weight: f64) -> PyResult<()> {
            self.inner
                .add_tier(std::sync::Arc::new(pairs), weight)
                .map_err(pyo3::exceptions::PyValueError::new_err)
        }

        fn add_tier_handle(&mut self, tier: &Bound<'_, PyTier>, weight: f64) -> PyResult<()> {
            self.inner
                .add(tier.get().inner.clone(), weight)
                .map_err(pyo3::exceptions::PyValueError::new_err)
        }

        fn scores_for_ids(&self, py: Python<'_>, ids: Vec<String>) -> Vec<(String, f64)> {
            let inner = &self.inner;
            py.detach(|| inner.scores_for_ids(&ids))
        }

        fn all_scores(&self) -> PyResult<HashMap<String, f64>> {
            self.inner
                .to_eager()
                .map(|f| f.all_scores())
                .map_err(pyo3::exceptions::PyValueError::new_err)
        }

        fn top_k(&self, limit: usize) -> PyResult<Vec<(String, f64)>> {
            self.inner
                .to_eager()
                .map(|f| f.top_k(limit))
                .map_err(pyo3::exceptions::PyValueError::new_err)
        }

        fn __len__(&self) -> PyResult<usize> {
            self.inner
                .to_eager()
                .map(|f| f.len())
                .map_err(pyo3::exceptions::PyValueError::new_err)
        }
    }

    #[pyclass(name = "NativeRrfFuser")]
    struct PyRrfFuser {
        inner: crate::rrf::RrfAccumulator,
    }

    #[pymethods]
    impl PyRrfFuser {
        #[new]
        fn new(k: usize, gate_top_m: usize, gate_min_score: f64) -> Self {
            Self {
                inner: crate::rrf::RrfAccumulator::new(k, gate_top_m, gate_min_score),
            }
        }

        fn add_tier(&mut self, py: Python<'_>, pairs: Vec<(String, f64)>, weight: f64) -> PyResult<()> {
            let inner = &mut self.inner;
            py.detach(|| inner.add_tier(pairs, weight))
                .map_err(pyo3::exceptions::PyValueError::new_err)
        }

        fn all_scores(&self) -> HashMap<String, f64> {
            self.inner.all_scores()
        }

        fn scores_for_ids(&self, ids: Vec<String>) -> Vec<(String, f64)> {
            self.inner.scores_for_ids(&ids)
        }

        fn top_k(&self, limit: usize) -> Vec<(String, f64)> {
            self.inner.top_k(limit)
        }

        fn __len__(&self) -> usize {
            self.inner.len()
        }
    }

    /// Drop pooled scan connections: one store path's, or all with `None`.
    #[pyfunction]
    #[pyo3(signature = (path=None))]
    fn clear_scan_pool(path: Option<String>) {
        match path {
            Some(p) => crate::scan::clear_pool_path(&p),
            None => crate::scan::clear_pool(),
        }
    }

    /// Build a Tantivy Block-Max WAND BM25 sidecar index from SQLite `genes`.
    #[pyfunction]
    #[pyo3(signature = (db_path, index_dir, num_threads=4, heap_mb=512, schema="v1"))]
    fn bm25_build_from_sqlite(
        py: Python<'_>,
        db_path: String,
        index_dir: String,
        num_threads: usize,
        heap_mb: usize,
        schema: &str,
    ) -> PyResult<(usize, f64)> {
        let version = crate::bm25::SchemaVersion::parse(schema)
            .map_err(pyo3::exceptions::PyValueError::new_err)?;
        let res = py.detach(|| {
            crate::bm25::build_from_sqlite(&db_path, &index_dir, num_threads, heap_mb, version)
        });
        res.map_err(pyo3::exceptions::PyRuntimeError::new_err)
    }

    /// Search a Tantivy Block-Max WAND BM25 sidecar index with OR-joined terms.
    /// Returns `[(gene_id, -bm25_score), ...]` matching SQLite FTS5 `rank` sign.
    /// `exact_boost` / `stem_boost` / `meta_boost` weight the fields of a v2
    /// index (0 drops a field); v1 indexes ignore them.
    #[pyfunction]
    #[pyo3(signature = (index_dir, terms, limit, exact_boost=1.0, stem_boost=1.0, meta_boost=1.0))]
    fn bm25_search(
        py: Python<'_>,
        index_dir: String,
        terms: Vec<String>,
        limit: usize,
        exact_boost: f32,
        stem_boost: f32,
        meta_boost: f32,
    ) -> PyResult<Vec<(String, f64)>> {
        let boosts = crate::bm25::Boosts { exact: exact_boost, stem: stem_boost, meta: meta_boost };
        let res = py.detach(|| crate::bm25::search(&index_dir, &terms, limit, boosts));
        res.map_err(pyo3::exceptions::PyRuntimeError::new_err)
    }

    /// Search several indexes with their combined statistics; see
    /// `bm25::search_shards`. One hit list per index, in input order.
    #[pyfunction]
    #[pyo3(signature = (index_dirs, terms, limit, exact_boost=1.0, stem_boost=1.0, meta_boost=1.0))]
    fn bm25_search_shards(
        py: Python<'_>,
        index_dirs: Vec<String>,
        terms: Vec<String>,
        limit: usize,
        exact_boost: f32,
        stem_boost: f32,
        meta_boost: f32,
    ) -> PyResult<Vec<Vec<(String, f64)>>> {
        let boosts = crate::bm25::Boosts { exact: exact_boost, stem: stem_boost, meta: meta_boost };
        py.detach(|| crate::bm25::search_shards(&index_dirs, &terms, limit, boosts))
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)
    }

    /// Install a finished index directory; see `bm25::swap_dir`.
    #[pyfunction]
    fn bm25_swap_dir(py: Python<'_>, tmp_dir: String, index_dir: String, old_dir: String) -> PyResult<()> {
        py.detach(|| crate::bm25::swap_dir(&tmp_dir, &index_dir, &old_dir))
            .map_err(pyo3::exceptions::PyOSError::new_err)
    }

    /// Documents written since a BM25 sidecar was built; see `bm25::Overlay`.
    #[pyclass(name = "Bm25Overlay", frozen)]
    struct PyBm25Overlay {
        inner: crate::bm25::Overlay,
    }

    #[pymethods]
    impl PyBm25Overlay {
        #[new]
        fn new(py: Python<'_>, index_dir: String) -> PyResult<Self> {
            py.detach(|| crate::bm25::Overlay::new(&index_dir))
                .map(|inner| PyBm25Overlay { inner })
                .map_err(pyo3::exceptions::PyRuntimeError::new_err)
        }

        fn __len__(&self, py: Python<'_>) -> usize {
            py.detach(|| self.inner.len())
        }

        /// `docs` are `(gene_id, content, complement, source_id)` rows.
        fn apply(
            &self,
            py: Python<'_>,
            changed: Vec<String>,
            docs: Vec<(String, String, String, String)>,
        ) -> PyResult<()> {
            py.detach(|| {
                let docs: Vec<crate::bm25::OverlayDoc> = docs
                    .into_iter()
                    .map(|(gene_id, content, complement, source_id)| crate::bm25::OverlayDoc {
                        gene_id, content, complement, source_id,
                    })
                    .collect();
                self.inner.apply(&changed, &docs)
            })
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)
        }

        #[pyo3(signature = (terms, limit, exact_boost=1.0, stem_boost=1.0, meta_boost=1.0))]
        fn search(
            &self,
            py: Python<'_>,
            terms: Vec<String>,
            limit: usize,
            exact_boost: f32,
            stem_boost: f32,
            meta_boost: f32,
        ) -> PyResult<Vec<(String, f64)>> {
            let boosts = crate::bm25::Boosts { exact: exact_boost, stem: stem_boost, meta: meta_boost };
            py.detach(|| self.inner.search(&terms, limit, boosts))
                .map_err(pyo3::exceptions::PyRuntimeError::new_err)
        }
    }

    /// Drop cached Tantivy readers: one index_dir, or all with `None`.
    #[pyfunction]
    #[pyo3(signature = (index_dir=None))]
    fn clear_bm25_pool(index_dir: Option<String>) {
        crate::bm25::clear_pool(index_dir.as_deref());
    }

    #[pymodule]
    fn cymatix_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("ABI_VERSION", crate::ABI_VERSION)?;
        m.add("__version__", env!("CARGO_PKG_VERSION"))?;
        m.add_function(wrap_pyfunction!(authority_boosts, m)?)?;
        m.add_function(wrap_pyfunction!(authority_scan, m)?)?;
        m.add_function(wrap_pyfunction!(tag_postings_scan, m)?)?;
        m.add_function(wrap_pyfunction!(tag_prefix_scan, m)?)?;
        m.add_function(wrap_pyfunction!(tag_exact_and_lex_scan, m)?)?;
        m.add_function(wrap_pyfunction!(bm25_build_from_sqlite, m)?)?;
        m.add_function(wrap_pyfunction!(bm25_search, m)?)?;
        m.add_function(wrap_pyfunction!(bm25_search_shards, m)?)?;
        m.add_function(wrap_pyfunction!(clear_bm25_pool, m)?)?;
        m.add_function(wrap_pyfunction!(bm25_swap_dir, m)?)?;
        m.add_class::<PyBm25Overlay>()?;
        m.add_function(wrap_pyfunction!(clear_scan_pool, m)?)?;
        m.add_class::<PyRrfFuser>()?;
        m.add_class::<PyTier>()?;
        m.add_class::<PyLazyRrf>()?;
        m.add_function(wrap_pyfunction!(tag_prefix_scan_h, m)?)?;
        m.add_function(wrap_pyfunction!(tag_exact_and_lex_scan_h, m)?)?;
        m.add_function(wrap_pyfunction!(tier_union_len, m)?)?;
        m.add_function(wrap_pyfunction!(tagidx_build, m)?)?;
        m.add_function(wrap_pyfunction!(tagidx_exact_and_lex, m)?)?;
        m.add_function(wrap_pyfunction!(tagidx_prefix, m)?)?;
        m.add_function(wrap_pyfunction!(tagidx_release, m)?)?;
        m.add_function(wrap_pyfunction!(tag_clean_exclude, m)?)?;
        m.add_function(wrap_pyfunction!(coverage_scan, m)?)?;
        m.add_function(wrap_pyfunction!(coverage_features, m)?)?;
    m.add_function(wrap_pyfunction!(tag_scan_skip_validation, m)?)?;
        Ok(())
    }
}
