//! Query-term coverage + proximity features for a candidate pool (EXPERIMENTAL probe).
//!
//! Model-free rerank signals over full chunk text, ported from
//! `F:/tmp/speed-deep-2026-12-03/coverage_probe.py` (the Python reference the
//! parity test pins):
//!
//! * tokens: Unicode lowercase, then maximal ASCII `[a-z0-9]+` runs, length > 2,
//!   minus a fixed English stopword list;
//! * `cov`: IDF-weighted fraction of distinct query terms present, where
//!   `idf(t) = ln(1 + P / max(df_pool(t), 1))` over the P candidates;
//! * `prox`: `1 / (1 + w)`, `w` = shortest token window containing one position
//!   of every present term (0 for a single term, `prox = 0` with none).

use std::collections::{HashMap, HashSet};

use rusqlite::params_from_iter;

use crate::kernels::scan::with_conn;

const STOP: &[&str] = &[
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do", "does", "for", "from",
    "has", "have", "how", "i", "if", "in", "into", "is", "it", "its", "of", "on", "or", "that",
    "the", "their", "them", "then", "there", "these", "they", "this", "to", "was", "we", "were",
    "what", "when", "where", "which", "who", "why", "will", "with", "you", "your", "about",
    "after", "all", "also", "any", "been", "before", "both", "did", "each", "had", "he", "her",
    "his", "more", "most", "no", "not", "only", "other", "our", "out", "over", "so", "some",
    "such", "than", "too", "very", "would", "should", "could", "may", "might", "must", "shall",
];

pub fn terms(text: &str, stop: &HashSet<&str>) -> Vec<String> {
    let lower = text.to_lowercase();
    let mut out = Vec::new();
    let mut cur = String::new();
    for ch in lower.chars() {
        if ch.is_ascii_lowercase() || ch.is_ascii_digit() {
            cur.push(ch);
        } else if !cur.is_empty() {
            if cur.len() > 2 && !stop.contains(cur.as_str()) {
                out.push(std::mem::take(&mut cur));
            } else {
                cur.clear();
            }
        }
    }
    if cur.len() > 2 && !stop.contains(cur.as_str()) {
        out.push(cur);
    }
    out
}

fn min_window(positions: &[Vec<usize>]) -> usize {
    let need = positions.len();
    if need <= 1 {
        return 0;
    }
    let mut events: Vec<(usize, usize)> = positions
        .iter()
        .enumerate()
        .flat_map(|(t, ps)| ps.iter().map(move |&p| (p, t)))
        .collect();
    events.sort_unstable();
    let mut cnt = vec![0usize; need];
    let (mut have, mut best, mut lo) = (0usize, usize::MAX, 0usize);
    for hi in 0..events.len() {
        let t = events[hi].1;
        cnt[t] += 1;
        if cnt[t] == 1 {
            have += 1;
        }
        while have == need {
            best = best.min(events[hi].0 - events[lo].0);
            let tl = events[lo].1;
            cnt[tl] -= 1;
            if cnt[tl] == 0 {
                have -= 1;
            }
            lo += 1;
        }
    }
    best
}

/// CPython >= 3.12 `sum()` over floats: Neumaier-compensated, starting from 0.
fn py_sum<I: IntoIterator<Item = f64>>(xs: I) -> f64 {
    let (mut f, mut c) = (0.0f64, 0.0f64);
    for x in xs {
        let t = f + x;
        if f.abs() >= x.abs() {
            c += (f - t) + x;
        } else {
            c += (x - t) + f;
        }
        f = t;
    }
    if c != 0.0 && c.is_finite() {
        f += c;
    }
    f
}

/// `(cov, prox)` per document, in input order.
pub fn coverage_features(query: &str, docs: &[String]) -> Vec<(f64, f64)> {
    let stop: HashSet<&str> = STOP.iter().copied().collect();
    let mut qt: Vec<String> = Vec::new();
    for t in terms(query, &stop) {
        if !qt.contains(&t) {
            qt.push(t);
        }
    }
    let qidx: HashMap<&str, usize> = qt
        .iter()
        .enumerate()
        .map(|(i, t)| (t.as_str(), i))
        .collect();
    // Per doc: positions of each query term.
    let per_doc: Vec<Vec<Vec<usize>>> = docs
        .iter()
        .map(|d| {
            let mut pos = vec![Vec::new(); qt.len()];
            for (j, tok) in terms(d, &stop).iter().enumerate() {
                if let Some(&i) = qidx.get(tok.as_str()) {
                    pos[i].push(j);
                }
            }
            pos
        })
        .collect();
    let p = docs.len() as f64;
    let idf: Vec<f64> = (0..qt.len())
        .map(|i| {
            let df = per_doc.iter().filter(|pd| !pd[i].is_empty()).count().max(1) as f64;
            (1.0 + p / df).ln()
        })
        .collect();
    let tot: f64 = {
        // Python: sum(idf.values()) or 1.0, summed in query-term order.
        let s = py_sum(idf.iter().copied());
        if s == 0.0 {
            1.0
        } else {
            s
        }
    };
    per_doc
        .iter()
        .map(|pd| {
            let present: Vec<usize> = (0..qt.len()).filter(|&i| !pd[i].is_empty()).collect();
            let cov = py_sum(present.iter().map(|&i| idf[i])) / tot;
            let prox = if present.is_empty() {
                0.0
            } else {
                let ps: Vec<Vec<usize>> = present.iter().map(|&i| pd[i].clone()).collect();
                1.0 / (1.0 + min_window(&ps) as f64)
            };
            (cov, prox)
        })
        .collect()
}

/// Read `content` for `ids` from the store and return their features in `ids` order
/// (a missing row scores as an empty document).
pub fn coverage_scan(
    path: &str,
    ids: &[String],
    query: &str,
    cache_size: i64,
) -> Result<Vec<(f64, f64)>, String> {
    let mut by_id: HashMap<String, String> = HashMap::with_capacity(ids.len());
    with_conn(path, cache_size, |conn| {
        for chunk in ids.chunks(400) {
            let sql = format!(
                "SELECT gene_id, content FROM genes WHERE gene_id IN ({})",
                vec!["?"; chunk.len()].join(",")
            );
            let mut stmt = conn.prepare(&sql)?;
            let mut rows = stmt.query(params_from_iter(chunk.iter()))?;
            while let Some(r) = rows.next()? {
                let g: String = r.get(0)?;
                let c: Option<String> = r.get(1)?;
                by_id.insert(g, c.unwrap_or_default());
            }
        }
        Ok(())
    })?;
    let docs: Vec<String> = ids
        .iter()
        .map(|g| by_id.remove(g).unwrap_or_default())
        .collect();
    Ok(coverage_features(query, &docs))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tokens_and_features_match_hand_computation() {
        let stop: HashSet<&str> = STOP.iter().copied().collect();
        assert_eq!(
            terms("The Kelvin-scale ID x9 FOO2bar", &stop),
            vec!["kelvin", "scale", "foo2bar"]
        );
        let docs = vec![
            "alpha beta gamma".to_string(),
            "alpha xx yy zz beta".to_string(),
            "nothing here".to_string(),
        ];
        let f = coverage_features("alpha beta", &docs);
        let idf_a = (1.0f64 + 3.0 / 2.0).ln();
        assert_eq!(f[0], (1.0, 1.0 / 2.0));
        // "xx"/"yy"/"zz" are dropped (len <= 2), so the window is 1 token.
        assert_eq!(f[1], (1.0, 1.0 / 2.0));
        assert_eq!(f[2], (0.0, 0.0));
        let g = coverage_features("alpha gamma", &docs);
        let idf_g = (1.0f64 + 3.0 / 1.0).ln();
        assert_eq!(g[1].0, idf_a / (idf_a + idf_g));
        assert_eq!(g[1].1, 1.0);
    }
}
