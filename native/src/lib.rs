//! Optional Rust kernels for cymatix-context (EXPERIMENTAL, issue #552).
//!
//! Every kernel decides an input only where it reproduces the Python
//! reference exactly and answers "undecided" (`None`) otherwise, so the
//! Python caller can fall back per item. See `cymatix_context/native.py`.

pub mod authority;
pub mod scan;

/// Bump together with `ABI_VERSION` in `cymatix_context/native.py`.
/// 2: adds `authority_scan`.
pub const ABI_VERSION: u32 = 2;

#[cfg(feature = "python")]
mod py {
    use pyo3::prelude::*;
    use pyo3::types::PyString;

    use crate::authority::{row_boost, Col};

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
    /// released. Returns `(row_position, gene_id, boost)` for rows with a
    /// positive boost and `(row_position, gene_id, None)` for rows Python
    /// must decide; `Err(message)` for anything that stops the scan (the
    /// Python shim turns that into a fallback).
    #[pyfunction]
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
    ) -> PyResult<Vec<(usize, String, Option<f64>)>> {
        let res = py.detach(|| {
            crate::scan::scan(&db_path, &sql_prefix, &gene_ids, &lower_terms, now, window, cache_size, batch)
        });
        match res {
            Ok(hits) => Ok(hits.into_iter().map(|h| (h.pos, h.gene_id, h.boost)).collect()),
            Err(msg) => Err(pyo3::exceptions::PyRuntimeError::new_err(msg)),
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

    #[pymodule]
    fn cymatix_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("ABI_VERSION", crate::ABI_VERSION)?;
        m.add("__version__", env!("CARGO_PKG_VERSION"))?;
        m.add_function(wrap_pyfunction!(authority_boosts, m)?)?;
        m.add_function(wrap_pyfunction!(authority_scan, m)?)?;
        m.add_function(wrap_pyfunction!(clear_scan_pool, m)?)?;
        Ok(())
    }
}
