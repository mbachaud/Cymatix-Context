//! From fused scores to the final order (`rerank_combinators.py`,
//! `coverage_rerank.py`).

use std::cmp::Ordering;
use std::collections::HashMap;

use indexmap::IndexMap;

use crate::document::Document;
use crate::kernels::coverage::coverage_features;

/// Weight of the fused position in the coverage rerank.
const RANK_PRIOR: f64 = 20.0;

/// How boosts change the fused order.
pub struct Combine<'a> {
    /// One of [`crate::config::COMBINATORS`].
    pub combinator: &'a str,
    pub k: f64,
    pub tier_weight: f64,
    /// Scores this close, relative to the best of them, count as equal.
    pub band_delta: f64,
    /// Query terms in each document, for `eps_band_coverage`.
    pub coverage: Option<&'a HashMap<String, f64>>,
}

/// Best first; equal scores by id.
pub fn by_score(a: &(String, f64), b: &(String, f64)) -> Ordering {
    // `partial_cmp`: 0.0 and -0.0 are equal, as in Python.
    b.1.partial_cmp(&a.1)
        .unwrap_or(Ordering::Equal)
        .then_with(|| a.0.cmp(&b.0))
}

fn ids(pairs: &[(String, f64)]) -> Vec<String> {
    pairs.iter().map(|(id, _)| id.clone()).collect()
}

/// `combine_rerank`: the final scores, and all ids in their final order.
pub fn combine(
    fused: &[(String, f64)],
    total: &HashMap<String, f64>,
    by_class: &IndexMap<&'static str, IndexMap<String, f64>>,
    how: &Combine<'_>,
) -> (IndexMap<String, f64>, Vec<String>) {
    let boost = |id: &str| total.get(id).copied().unwrap_or(0.0);
    let mut scored: Vec<(String, f64)> = fused.to_vec();
    match how.combinator {
        "additive" => {
            for (id, score) in &mut scored {
                *score += boost(id);
            }
        }
        "fused_tier" => {
            // Each kind of boost ranks like a search tier of its own.
            let place: HashMap<String, usize> = ids(&scored).into_iter().zip(0..).collect();
            for members in by_class.values() {
                let mut ranked: Vec<_> = members
                    .iter()
                    .filter(|(id, boost)| **boost > 0.0 && place.contains_key(*id))
                    .map(|(id, boost)| (id.clone(), *boost))
                    .collect();
                ranked.sort_by(by_score);
                for (rank, (id, _)) in ranked.iter().enumerate() {
                    scored[place[id]].1 += how.tier_weight / (how.k + (rank + 1) as f64);
                }
            }
        }
        _ => {}
    }
    scored.sort_by(by_score);
    let order = if how.combinator.starts_with("eps_band") {
        let covered = |id: &str| {
            let covered = how.coverage.and_then(|c| c.get(id));
            covered.copied().unwrap_or(0.0)
        };
        by_bands(&scored, how.band_delta, boost, covered)
    } else {
        ids(&scored)
    };
    (scored.into_iter().collect(), order)
}

/// Nearly equal scores form a band, and boosts decide the order inside it.
/// `ranked` is best first.
fn by_bands(
    ranked: &[(String, f64)],
    delta: f64,
    boost: impl Fn(&str) -> f64,
    covered: impl Fn(&str) -> f64,
) -> Vec<String> {
    let descending = |a: f64, b: f64| b.partial_cmp(&a).unwrap_or(Ordering::Equal);
    let mut order = Vec::with_capacity(ranked.len());
    let mut rest = ranked;
    while let Some((_, best)) = rest.first() {
        let size = if *best <= 0.0 {
            1 // nothing lifts a document out of the zero tail
        } else {
            let threshold = best * (1.0 - delta);
            rest.iter().take_while(|(_, s)| *s >= threshold).count()
        };
        // Zero only for a negative delta, where Python would never end.
        let (band, after) = rest.split_at(size.max(1));
        let mut band = band.to_vec();
        band.sort_by(|a, b| {
            descending(covered(&a.0), covered(&b.0))
                .then_with(|| descending(boost(&a.0), boost(&b.0)))
                .then_with(|| by_score(a, b))
        });
        order.extend(ids(&band));
        rest = after;
    }
    order
}

/// Reorders the head of the ranking by how much of the query each document
/// covers. `documents` are the head's, in ranked order; the result is their
/// new order.
pub fn coverage_order(query: &str, documents: &[&Document]) -> Vec<String> {
    let contents: Vec<String> = documents.iter().map(|d| d.content.clone()).collect();
    let mut scored: Vec<(String, f64)> = coverage_features(query, &contents)
        .into_iter()
        .zip(documents)
        .enumerate()
        .map(|(at, ((covered, _), document))| {
            let prior = RANK_PRIOR / (RANK_PRIOR + at as f64 + 1.0);
            (document.gene_id.clone(), covered + prior)
        })
        .collect();
    scored.sort_by(by_score);
    ids(&scored)
}

/// Gives the scores of `order` to its members again, best first, so that
/// sorting by score later keeps this order.
pub fn permute_scores(scores: &mut IndexMap<String, f64>, order: &[String]) {
    let members: Vec<&String> = order.iter().filter(|id| scores.contains_key(*id)).collect();
    let mut values: Vec<f64> = members.iter().map(|id| scores[*id]).collect();
    values.sort_by(|a, b| b.partial_cmp(a).unwrap_or(Ordering::Equal));
    for (id, value) in members.into_iter().zip(values) {
        scores[id] = value;
    }
}
