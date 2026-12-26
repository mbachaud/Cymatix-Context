//! Native Rust Reciprocal Rank Fusion (RRF) accumulator (#552, ABI v5).
//!
//! Exact port of `cymatix_context.retrieval.fusion.Fuser`:
//! - Sorts each tier by `(-score, gene_id)` (score descending, gene_id ascending;
//!   `-0.0 == +0.0` ties broken by `gene_id` ascending). Rejects `NaN` scores so
//!   Python handles them if ever encountered.
//! - Accumulates `weight / (k + rank)` (1-based rank) into a Rust `HashMap`,
//!   honoring `gate_top_m` and `gate_min_score` identically.
//! - `scores_for_ids` projects only the requested subset (e.g., the 50
//!   bm25_shortlist IDs) without converting 150k+ scores across PyO3.

use std::cmp::Ordering;
use std::collections::HashMap;

#[derive(Debug, Clone)]
pub struct RrfAccumulator {
    k: f64,
    gate_top_m: usize,
    gate_min_score: f64,
    scores: HashMap<String, f64>,
}

impl RrfAccumulator {
    pub fn new(k: usize, gate_top_m: usize, gate_min_score: f64) -> Self {
        Self {
            k: k as f64,
            gate_top_m,
            gate_min_score,
            scores: HashMap::new(),
        }
    }

    pub fn add_tier(&mut self, mut pairs: Vec<(String, f64)>, weight: f64) -> Result<(), String> {
        if weight == 0.0 || pairs.is_empty() {
            return Ok(());
        }
        if pairs.iter().any(|(_, s)| s.is_nan()) {
            return Err("NaN score in RRF tier".into());
        }
        pairs.sort_by(|a, b| {
            // Descending score, ascending gene_id. partial_cmp treats -0.0 == +0.0.
            b.1.partial_cmp(&a.1)
                .unwrap_or(Ordering::Equal)
                .then_with(|| a.0.cmp(&b.0))
        });

        let k = self.k;
        let top_m = self.gate_top_m;
        let min_score = self.gate_min_score;
        for (idx, (gid, score)) in pairs.into_iter().enumerate() {
            let rank = idx + 1;
            if top_m != 0 && rank > top_m {
                break;
            }
            if min_score != 0.0 && score < min_score {
                break;
            }
            let contrib = weight / (k + (rank as f64));
            *self.scores.entry(gid).or_insert(0.0) += contrib;
        }
        Ok(())
    }

    pub fn all_scores(&self) -> HashMap<String, f64> {
        self.scores.clone()
    }

    pub fn scores_for_ids(&self, ids: &[String]) -> Vec<(String, f64)> {
        ids.iter()
            .map(|gid| (gid.clone(), self.scores.get(gid).copied().unwrap_or(0.0)))
            .collect()
    }

    pub fn top_k(&self, limit: usize) -> Vec<(String, f64)> {
        if limit == 0 || self.scores.is_empty() {
            return Vec::new();
        }
        let mut items: Vec<(String, f64)> =
            self.scores.iter().map(|(g, &s)| (g.clone(), s)).collect();
        items.sort_by(|a, b| {
            b.1.partial_cmp(&a.1)
                .unwrap_or(Ordering::Equal)
                .then_with(|| a.0.cmp(&b.0))
        });
        items.truncate(limit);
        items
    }

    pub fn len(&self) -> usize {
        self.scores.len()
    }

    pub fn is_empty(&self) -> bool {
        self.scores.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rrf_tie_break_and_gates_match_spec() {
        let mut f = RrfAccumulator::new(60, 0, 0.0);
        f.add_tier(
            vec![
                ("g03".into(), 3.0),
                ("g01".into(), 3.0),
                ("g02".into(), 6.0),
                ("g05".into(), -0.0),
                ("g04".into(), 0.0),
            ],
            3.0,
        )
        .unwrap();
        // Order: g02 (r=1), g01 (r=2), g03 (r=3), g04 (r=4), g05 (r=5)
        let top = f.top_k(5);
        let ids: Vec<&str> = top.iter().map(|(g, _)| g.as_str()).collect();
        assert_eq!(ids, vec!["g02", "g01", "g03", "g04", "g05"]);
        assert_eq!(top[0].1, 3.0 / 61.0);
        assert_eq!(top[1].1, 3.0 / 62.0);
        assert_eq!(f.len(), 5);

        let sub = f.scores_for_ids(&["g02".into(), "missing".into()]);
        assert_eq!(
            sub,
            vec![("g02".into(), 3.0 / 61.0), ("missing".into(), 0.0)]
        );
    }

    #[test]
    fn rrf_gates_stop_at_prefix() {
        let mut f = RrfAccumulator::new(60, 2, 1.5);
        f.add_tier(
            vec![
                ("a".into(), 5.0),
                ("b".into(), 2.0),
                ("c".into(), 2.0),
                ("d".into(), 1.0),
            ],
            1.0,
        )
        .unwrap();
        assert_eq!(f.len(), 2);
        let top = f.top_k(5);
        assert_eq!(
            top,
            vec![("a".into(), 1.0 / 61.0), ("b".into(), 1.0 / 62.0)]
        );
    }
}
