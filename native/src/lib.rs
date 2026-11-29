//! Optional Rust kernels for cymatix-context (EXPERIMENTAL, issue #552).
//!
//! Every kernel decides an input only where it reproduces the Python
//! reference exactly and answers "undecided" (`None`) otherwise, so the
//! Python caller can fall back per item. See `cymatix_context/native.py`.

pub mod authority;

/// Bump together with `ABI_VERSION` in `cymatix_context/native.py`.
pub const ABI_VERSION: u32 = 1;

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

    #[pymodule]
    fn cymatix_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("ABI_VERSION", crate::ABI_VERSION)?;
        m.add("__version__", env!("CARGO_PKG_VERSION"))?;
        m.add_function(wrap_pyfunction!(authority_boosts, m)?)?;
        Ok(())
    }
}
