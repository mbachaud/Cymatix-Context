//! Rust-held tier results + lazy RRF over a target set (ABI v9, speed work).
//!
//! The tag tiers on a 947k store each produce ~100k+ `(gene_id, score)`
//! pairs. When the BM25 shortlist restricts the final ranking to ~50
//! documents, Python only needs (a) those documents' tier scores and
//! (b) their RRF rank in each tier. Keeping the pairs in Rust avoids
//! turning them into Python objects twice (out of the scan, back into the
//! fuser) and avoids sorting/hashing every pair.
//!
//! `LazyRrf::scores_for_ids` is exact against `rrf::RrfAccumulator`: the
//! rank of a target occurrence is its position in the stable
//! `(score desc, gene_id asc)` sort, gates are applied per rank exactly as
//! the eager loop's `break`s, and each id's contributions are summed from
//! `0.0` in tier order (the eager accumulator's float order).

use std::cmp::Ordering;
use std::collections::HashMap;
use std::sync::Arc;

use crate::rrf::RrfAccumulator;

pub type Pairs = Arc<Vec<(String, f64)>>;

/// First index and score of each requested id in `pairs` (None if absent).
pub fn lookup(pairs: &[(String, f64)], ids: &[String]) -> Vec<Option<(usize, f64)>> {
    let mut want: HashMap<&str, usize> = HashMap::with_capacity(ids.len());
    for (i, id) in ids.iter().enumerate() {
        want.entry(id.as_str()).or_insert(i);
    }
    let mut out: Vec<Option<(usize, f64)>> = vec![None; ids.len()];
    let mut remaining = want.len();
    for (idx, (gid, score)) in pairs.iter().enumerate() {
        if remaining == 0 {
            break;
        }
        if let Some(&slot) = want.get(gid.as_str()) {
            if out[slot].is_none() {
                out[slot] = Some((idx, *score));
                remaining -= 1;
            }
        }
    }
    // Duplicate requested ids share the first slot's answer.
    for (i, id) in ids.iter().enumerate() {
        let first = want[id.as_str()];
        if first != i {
            out[i] = out[first];
        }
    }
    out
}

fn norm_bits(x: f64) -> u64 {
    // -0.0 and +0.0 compare Equal under partial_cmp: one bucket.
    if x == 0.0 { 0u64 } else { x.to_bits() }
}

/// 1-based stable-sort rank of every occurrence of every target id.
/// Returns `(target_slot, rank, score)` per occurrence.
fn target_ranks(pairs: &[(String, f64)], targets: &[String]) -> Vec<(usize, usize, f64)> {
    let mut slot_of: HashMap<&str, usize> = HashMap::with_capacity(targets.len());
    for (i, t) in targets.iter().enumerate() {
        slot_of.entry(t.as_str()).or_insert(i);
    }
    // Occurrences: (slot, orig_idx, score, gid)
    let mut occ: Vec<(usize, usize, f64, &str)> = Vec::new();
    for (idx, (gid, score)) in pairs.iter().enumerate() {
        if let Some(&slot) = slot_of.get(gid.as_str()) {
            occ.push((slot, idx, *score, gid.as_str()));
        }
    }
    if occ.is_empty() {
        return Vec::new();
    }
    // Sorted target scores (ascending) for the strictly-greater count.
    let mut order: Vec<usize> = (0..occ.len()).collect();
    order.sort_by(|&a, &b| occ[a].2.partial_cmp(&occ[b].2).unwrap_or(Ordering::Equal));
    let sorted_scores: Vec<f64> = order.iter().map(|&i| occ[i].2).collect();
    let m = occ.len();
    let mut hits = vec![0usize; m + 1];
    let mut ahead = vec![0usize; m];
    let mut buckets: HashMap<u64, Vec<usize>> = HashMap::new();
    for (i, o) in occ.iter().enumerate() {
        buckets.entry(norm_bits(o.2)).or_default().push(i);
    }
    for (idx, (gid, score)) in pairs.iter().enumerate() {
        let x = *score;
        // Targets with score < x are ahead-of by this entry.
        let pos = sorted_scores.partition_point(|&ts| ts < x);
        hits[pos] += 1;
        if let Some(b) = buckets.get(&norm_bits(x)) {
            for &oi in b {
                let o = &occ[oi];
                match gid.as_str().cmp(o.3) {
                    Ordering::Less => ahead[oi] += 1,
                    Ordering::Equal if idx < o.1 => ahead[oi] += 1,
                    _ => {}
                }
            }
        }
    }
    // Entry with pos p is ahead of sorted targets 0..p.
    let mut suffix = 0usize;
    let mut greater_sorted = vec![0usize; m];
    for i in (0..m).rev() {
        suffix += hits[i + 1];
        greater_sorted[i] = suffix;
    }
    for (rank_pos, &oi) in order.iter().enumerate() {
        ahead[oi] += greater_sorted[rank_pos];
    }
    occ.iter()
        .enumerate()
        .map(|(i, o)| (o.0, ahead[i] + 1, o.2))
        .collect()
}

/// RRF accumulator that keeps tiers and scores only requested ids.
#[derive(Debug, Clone)]
pub struct LazyRrf {
    k: f64,
    gate_top_m: usize,
    gate_min_score: f64,
    tiers: Vec<(Pairs, f64)>,
}

impl LazyRrf {
    pub fn new(k: usize, gate_top_m: usize, gate_min_score: f64) -> Self {
        Self { k: k as f64, gate_top_m, gate_min_score, tiers: Vec::new() }
    }

    pub fn add_tier(&mut self, pairs: Pairs, weight: f64) -> Result<(), String> {
        if weight == 0.0 || pairs.is_empty() {
            return Ok(());
        }
        if pairs.iter().any(|(_, s)| s.is_nan()) {
            return Err("NaN score in RRF tier".into());
        }
        self.tiers.push((pairs, weight));
        Ok(())
    }

    pub fn scores_for_ids(&self, ids: &[String]) -> Vec<(String, f64)> {
        let mut acc = vec![0.0f64; ids.len()];
        for (pairs, weight) in &self.tiers {
            // Per id, contributions in this tier in stable-sort order.
            let mut ranks = target_ranks(pairs, ids);
            ranks.sort_by_key(|r| r.1);
            for (slot, rank, score) in ranks {
                if self.gate_top_m != 0 && rank > self.gate_top_m {
                    continue;
                }
                if self.gate_min_score != 0.0 && score < self.gate_min_score {
                    continue;
                }
                acc[slot] += weight / (self.k + (rank as f64));
            }
        }
        // Duplicate requested ids echo the first slot's sum.
        let mut first: HashMap<&str, usize> = HashMap::new();
        ids.iter()
            .enumerate()
            .map(|(i, id)| {
                let f = *first.entry(id.as_str()).or_insert(i);
                (id.clone(), acc[f])
            })
            .collect()
    }

    /// Full eager replay (fallback / debugging).
    pub fn to_eager(&self) -> Result<RrfAccumulator, String> {
        let mut f = RrfAccumulator::new(self.k as usize, self.gate_top_m, self.gate_min_score);
        for (pairs, weight) in &self.tiers {
            f.add_tier(pairs.as_ref().clone(), *weight)?;
        }
        Ok(f)
    }
}

/// Number of distinct ids across several pair lists.
pub fn union_len(lists: &[Pairs]) -> usize {
    let cap = lists.iter().map(|l| l.len()).max().unwrap_or(0);
    let mut seen: std::collections::HashSet<&str> = std::collections::HashSet::with_capacity(cap);
    for l in lists {
        for (g, _) in l.iter() {
            seen.insert(g.as_str());
        }
    }
    seen.len()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(v: &[(&str, f64)]) -> Pairs {
        Arc::new(v.iter().map(|(g, s)| (g.to_string(), *s)).collect())
    }

    fn ids(v: &[&str]) -> Vec<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    fn check(k: usize, top: usize, min: f64, tiers: &[(Pairs, f64)], q: &[&str]) {
        let mut lazy = LazyRrf::new(k, top, min);
        let mut eager = RrfAccumulator::new(k, top, min);
        for (t, w) in tiers {
            lazy.add_tier(t.clone(), *w).unwrap();
            eager.add_tier(t.as_ref().clone(), *w).unwrap();
        }
        let q = ids(q);
        let a = lazy.scores_for_ids(&q);
        let b = eager.scores_for_ids(&q);
        for ((ga, sa), (gb, sb)) in a.iter().zip(b.iter()) {
            assert_eq!(ga, gb);
            assert_eq!(sa.to_bits(), sb.to_bits(), "id {ga}: lazy {sa} eager {sb}");
        }
    }

    #[test]
    fn lazy_matches_eager_with_ties_zero_signs_and_gates() {
        let t1 = p(&[("g03", 3.0), ("g01", 3.0), ("g02", 6.0), ("g05", -0.0), ("g04", 0.0), ("g06", 3.0)]);
        let t2 = p(&[("g01", 1.0), ("g04", 2.0), ("g07", 2.0), ("g03", 0.5)]);
        let t3 = p(&[("g06", 9.0), ("g05", 9.0)]);
        let tiers = vec![(t1, 3.0), (t2, 0.7), (t3, 1.0)];
        let q = ["g01", "g03", "g05", "g04", "g06", "missing", "g01"];
        check(20, 0, 0.0, &tiers, &q);
        check(60, 2, 0.0, &tiers, &q);
        check(60, 0, 1.5, &tiers, &q);
        check(60, 3, 0.5, &tiers, &q);
    }

    #[test]
    fn lazy_matches_eager_with_duplicate_pairs() {
        let t = p(&[("a", 2.0), ("b", 2.0), ("a", 2.0), ("c", 5.0), ("a", 1.0)]);
        check(20, 0, 0.0, &[(t.clone(), 1.0)], &["a", "b", "c"]);
        check(20, 2, 0.0, &[(t, 1.0)], &["a", "b", "c"]);
    }

    #[test]
    fn lazy_matches_eager_randomized() {
        // Deterministic LCG; integer-ish scores force many ties.
        let mut s: u64 = 0x9E37_79B9_7F4A_7C15;
        let mut next = || {
            s = s.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            s >> 33
        };
        for round in 0..30 {
            let n = 200 + (round * 37) % 400;
            let mut tiers = Vec::new();
            for _ in 0..4 {
                let mut v: Vec<(String, f64)> = Vec::new();
                for i in 0..n {
                    if next() % 3 == 0 {
                        continue;
                    }
                    let gid = format!("g{:04}", (i * 7 + next() as usize) % (n * 2));
                    v.push((gid, (next() % 6) as f64 * 1.5));
                }
                tiers.push((Arc::new(v), 1.0 + (next() % 3) as f64));
            }
            let q: Vec<String> = (0..60).map(|_| format!("g{:04}", next() as usize % (n * 2))).collect();
            let qr: Vec<&str> = q.iter().map(|x| x.as_str()).collect();
            check(20, 0, 0.0, &tiers, &qr);
            check(20, 25, 0.0, &tiers, &qr);
            check(20, 0, 3.0, &tiers, &qr);
        }
    }

    #[test]
    fn lookup_first_occurrence_and_union() {
        let t = p(&[("a", 1.0), ("b", 2.0), ("a", 3.0)]);
        assert_eq!(lookup(&t, &ids(&["a", "z", "b", "a"])), vec![Some((0, 1.0)), None, Some((1, 2.0)), Some((0, 1.0))]);
        let u = p(&[("b", 1.0), ("c", 1.0)]);
        assert_eq!(union_len(&[t, u]), 3);
    }
}
