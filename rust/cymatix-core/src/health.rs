//! How well the delivered documents ground an answer (`_compute_health`).

use std::collections::{BTreeSet, HashSet};

use indexmap::IndexMap;
use serde::Serialize;

use crate::config::Config;
use crate::document::Document;
use crate::paths::{file_tokens, path_tokens};
use crate::pytext::{self, py_sum, round_to};

/// The `context_health` block. Fields are in the order Python writes them.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Health {
    pub ellipticity: f64,
    pub coverage: f64,
    pub density: f64,
    pub freshness: f64,
    pub logical_coherence: f64,
    pub genes_available: i64,
    pub genes_expressed: usize,
    /// `aligned`, `sparse`, `stale`, `denatured`, or `abstain`
    pub status: &'static str,
    pub freshness_min: Option<f64>,
    pub freshness_top1: Option<f64>,
    pub freshness_weighted: Option<f64>,
    pub coordinate_crispness: f64,
    pub neighborhood_density: f64,
    pub resolution_confidence: f64,
    pub top_score_raw: f64,
    pub top_dominance: f64,
    pub path_token_coverage: f64,
    pub file_token_coverage: f64,
}

impl Health {
    /// For an answer without documents.
    pub fn empty(genes_available: i64, status: &'static str) -> Self {
        Self {
            ellipticity: 0.0,
            coverage: 0.0,
            density: 0.0,
            freshness: 0.0,
            logical_coherence: 0.0,
            genes_available,
            genes_expressed: 0,
            status,
            freshness_min: None,
            freshness_top1: None,
            freshness_weighted: None,
            coordinate_crispness: 0.0,
            neighborhood_density: 0.0,
            resolution_confidence: 0.0,
            top_score_raw: 0.0,
            top_dominance: 0.0,
            path_token_coverage: 0.0,
            file_token_coverage: 0.0,
        }
    }
}

/// `documents` are the delivered ones, best first; `terms` are lower case.
pub fn measure(
    terms: &[String],
    documents: &[&Document],
    final_chars: usize,
    scores: &IndexMap<String, f64>,
    genes_available: i64,
    config: &Config,
) -> Health {
    let count = documents.len();
    let coverage = term_coverage(terms, documents);

    let max_genes = config.budget.max_genes_per_turn;
    let used = (count as f64 / max_genes.max(1) as f64).max(0.25);
    let room = (config.budget.expression_tokens * 4) as f64 * used;
    let density = (final_chars as f64 / room.max(1.0)).min(1.0);

    let decays: Vec<f64> = documents.iter().map(|d| d.decay_score).collect();
    let score = |d: &&Document| scores.get(&d.gene_id).copied().unwrap_or(0.0);
    let weights: Vec<f64> = documents.iter().map(|d| score(d).max(0.0)).collect();
    let total = py_sum(weights.iter().copied());
    let weighted = py_sum(weights.iter().zip(&decays).map(|(w, d)| {
        if total <= 0.0 {
            1.0 / count as f64 * d
        } else {
            w / total * d
        }
    }));
    let lowest = decays.iter().copied().fold(f64::INFINITY, f64::min);
    let lowest = if count == 0 { 0.0 } else { lowest };
    let first = decays.first().copied().unwrap_or(0.0);

    let product = coverage.max(0.01) * density.max(0.01) * weighted.max(0.01);
    let ellipticity = product.powf(1.0 / 3.0);
    let status = if count > 0 && (first < 0.4 || weighted < 0.5) {
        "stale"
    } else if ellipticity >= 0.7 {
        "aligned"
    } else if ellipticity >= 0.3 {
        "sparse"
    } else {
        "denatured"
    };

    let shape = ScoreShape::of(documents, scores, max_genes);
    let (in_path, in_file) = source_coverage(terms, documents);
    let resolution = (0.4 * in_path + 0.6 * in_file) * coverage.max(0.05).sqrt();
    let short = |x: f64| round_to(x, 4);
    Health {
        ellipticity: short(ellipticity),
        coverage: short(coverage),
        density: short(density),
        freshness: short(weighted),
        logical_coherence: 0.0,
        genes_available,
        genes_expressed: count,
        status,
        freshness_min: Some(short(lowest)),
        freshness_top1: Some(short(first)),
        freshness_weighted: Some(short(weighted)),
        coordinate_crispness: short(shape.crispness),
        neighborhood_density: short(shape.neighbourhood),
        resolution_confidence: short(resolution),
        top_score_raw: short(shape.top),
        top_dominance: short(shape.dominance),
        path_token_coverage: short(in_path),
        file_token_coverage: short(in_file),
    }
}

/// The share of terms that are a tag or a fact, or stand in the first 2,000
/// characters of a document.
fn term_coverage(terms: &[String], documents: &[&Document]) -> f64 {
    if terms.is_empty() {
        return 0.0;
    }
    let mut tags: HashSet<String> = HashSet::new();
    let mut text = String::new();
    for document in documents {
        let all = document.domains.iter().chain(&document.entities);
        tags.extend(all.chain(&document.key_values).map(|t| pytext::lower(t)));
        text.push(' ');
        text += &pytext::lower(pytext::char_prefix(&document.content, 2000));
    }
    let found = terms
        .iter()
        .filter(|t| tags.contains(*t) || text.contains(t.as_str()))
        .count();
    found as f64 / terms.len() as f64
}

/// The share of documents with a term in their path, and in their file name.
pub(crate) fn source_coverage(terms: &[String], documents: &[&Document]) -> (f64, f64) {
    if documents.is_empty() || terms.is_empty() {
        return (0.0, 0.0);
    }
    let hits = |tokens: fn(&str) -> BTreeSet<String>| {
        let hit = |d: &&&Document| {
            let source = d.source_id.as_deref().unwrap_or_default();
            tokens(source).iter().any(|t| terms.contains(t))
        };
        documents.iter().filter(hit).count() as f64 / documents.len() as f64
    };
    (hits(path_tokens), hits(file_tokens))
}

/// Whether one document stands out by its score.
#[derive(Default)]
struct ScoreShape {
    top: f64,
    /// How far the last document falls behind the first.
    crispness: f64,
    /// The share of documents with at least 30 % of the top score.
    neighbourhood: f64,
    /// The top score against the mean of all that were ranked.
    dominance: f64,
}

impl ScoreShape {
    fn of(documents: &[&Document], scores: &IndexMap<String, f64>, max_genes: i64) -> Self {
        if documents.is_empty() || scores.is_empty() {
            return Self::default();
        }
        let falling = |mut values: Vec<f64>| {
            values.sort_by(|a, b| b.total_cmp(a));
            values
        };
        let delivered = documents
            .iter()
            .map(|d| scores.get(&d.gene_id).copied().unwrap_or(0.0));
        let delivered = falling(delivered.collect());
        let all = falling(scores.values().copied().collect());
        let top = delivered[0];
        let mut shape = Self {
            top,
            ..Self::default()
        };
        if top > 1e-9 {
            let last = (delivered.len() as i64 - 1).min(max_genes - 1);
            let tail = if last > 0 {
                delivered[last as usize]
            } else {
                0.0
            };
            shape.crispness = ((top - tail) / (top + 1e-9)).max(0.0);
            let strong = delivered.iter().filter(|s| **s >= 0.3 * top).count();
            shape.neighbourhood = strong as f64 / delivered.len() as f64;
        }
        let pool = if all.len() > delivered.len() {
            &all
        } else {
            &delivered
        };
        let mean = py_sum(pool.iter().copied()) / pool.len() as f64;
        if mean > 1e-9 {
            shape.dominance = top / mean;
        }
        shape
    }
}
