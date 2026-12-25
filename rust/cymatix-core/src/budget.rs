//! How many documents an answer gets (`pipeline/tier_logic.py` and the caps in
//! `_build_context_impl`): few when one stands out, none when nothing does.

use std::cmp::Ordering;
use std::collections::HashSet;

use indexmap::IndexMap;

use crate::config::Config;
use crate::document::Document;
use crate::metrics;
use crate::pytext;
use crate::signals::Classified;

pub enum Budgeted {
    /// No document stands out: better no answer than a wrong one.
    Abstain {
        top_score: f64,
        ratio: f64,
    },
    Keep(Kept),
}

pub struct Kept {
    pub documents: Vec<Document>,
    /// `tight`, `focused` or `broad`
    pub tier: &'static str,
    pub tokens_est: i64,
    /// How many documents there were before the caps.
    pub pool_size: usize,
    /// The cap that removed documents, if one did.
    pub applied_cap: Option<usize>,
}

/// Sizes the answer. `caller_class` is the kind of model that asks.
pub fn apply_budget(
    documents: Vec<Document>,
    scores: &IndexMap<String, f64>,
    classified: Option<&Classified>,
    caller_class: &str,
    config: &Config,
) -> Budgeted {
    let (mut documents, tier, tokens_est) = match by_confidence(documents, scores, config) {
        Tiered::Abstain { top_score, ratio } => {
            metrics::count("cymatix_budget_tier_total", 1, &[("tier", "abstain")]);
            // Only the ratio decides, as fused scores have no scale.
            let gate = [("gate", "ratio_only"), ("fusion_mode", "rrf")];
            metrics::count("cymatix_abstain_total", 1, &gate);
            return Budgeted::Abstain { top_score, ratio };
        }
        Tiered::Keep(documents, tier, tokens_est) => (documents, tier, tokens_est),
    };
    metrics::count("cymatix_budget_tier_total", 1, &[("tier", tier)]);
    let pool_size = documents.len();

    let b = &config.budget;
    let mut class_cap = classified.and_then(|c| c.cap);
    if let Some(cap) = &mut class_cap {
        *cap = (*cap).max(size(b.min_delivered_docs));
        if b.classifier_cap_ref_chars > 0 {
            // The cap in characters: more short documents, never fewer seats.
            let chars = *cap * size(b.classifier_cap_ref_chars);
            *cap = documents
                .len()
                .min(seats_within(&documents, chars).max(*cap));
        }
    }
    let mut applied_cap = None;
    let mut cut = |to: usize| {
        if documents.len() > to {
            documents.truncate(to);
            applied_cap = Some(to);
        }
    };
    if let Some(cap) = class_cap {
        cut(cap);
    }
    match caller_class {
        // A small model loses the thread in more than four, floor or not.
        "small_moe" => cut(class_cap.map_or(4, |cap| cap.min(4))),
        "frontier" if class_cap.is_none() => cut(12),
        _ => {}
    }
    Budgeted::Keep(Kept {
        documents,
        tier,
        tokens_est,
        pool_size,
        applied_cap,
    })
}

fn size(setting: i64) -> usize {
    setting.max(0) as usize
}

/// How many documents fit in `chars` characters, at least one.
fn seats_within(documents: &[Document], chars: usize) -> usize {
    let mut total = 0;
    for (i, document) in documents.iter().enumerate() {
        total += pytext::char_len(&document.content);
        if total > chars {
            return i.max(1);
        }
    }
    documents.len()
}

enum Tiered {
    Abstain { top_score: f64, ratio: f64 },
    Keep(Vec<Document>, &'static str, i64),
}

/// `apply_budget_tiers`, for fused scores: those have no absolute scale, so
/// only ratios decide and the per-class score floors are not used.
fn by_confidence(
    documents: Vec<Document>,
    all_scores: &IndexMap<String, f64>,
    config: &Config,
) -> Tiered {
    let b = &config.budget;
    let ids: HashSet<&str> = documents.iter().map(|d| d.gene_id.as_str()).collect();
    let known: Vec<f64> = all_scores
        .iter()
        .filter(|(id, _)| ids.contains(id.as_str()))
        .map(|(_, score)| *score)
        .collect();
    if documents.len() <= 3 || known.iter().all(|s| *s == 0.0) {
        return Tiered::Keep(documents, "broad", 15_000);
    }
    let score = |d: &Document| all_scores.get(&d.gene_id).copied().unwrap_or(0.0);
    let top = known.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let mean = pytext::py_sum(known.iter().copied()) / known.len() as f64;
    let ratio = top / mean.max(0.01);

    // The top against the mean, both measured from the lowest score.
    let lowest = known.iter().copied().fold(f64::INFINITY, f64::min);
    let spread = mean - lowest;
    let stands_out = if spread > 1e-9 {
        (top - lowest) / spread
    } else {
        0.0
    };
    if b.abstain_enabled && stands_out < config.abstain.ratio_threshold_rrf_norm {
        return Tiered::Abstain {
            top_score: top,
            ratio: stands_out,
        };
    }

    let floor = top * b.tier_hard_floor_frac;
    let (mut kept, mut dropped): (Vec<Document>, Vec<Document>) =
        documents.iter().cloned().partition(|d| score(d) >= floor);
    let above_floor = kept.len();
    if above_floor < 3 {
        kept = documents;
    }

    let (tier, tokens_est, seats, chars) = if ratio >= b.tier_tight_ratio && kept.len() >= 3 {
        ("tight", 6_000, 3, b.tier_tight_chars)
    } else if ratio >= b.tier_focused_ratio && kept.len() >= 6 {
        ("focused", 9_000, 6, b.tier_focused_chars)
    } else {
        return Tiered::Keep(kept, "broad", 15_000);
    };
    let seats = if chars > 0 {
        seats_within(&kept, size(chars))
    } else {
        seats
    };
    let promised = if b.tier_seat_floor_enabled {
        size(b.min_delivered_docs)
    } else {
        0
    };
    let seats = seats.max(promised.min(above_floor));
    if seats < kept.len() {
        dropped.extend(kept.split_off(seats));
    }
    if kept.len() >= 3 {
        if let Some(outsider) = pull_back(&kept, &dropped, score, b.tier_lagrange_frac) {
            *kept.last_mut().expect("three or more") = outsider;
        }
    }
    Tiered::Keep(kept, tier, tokens_est)
}

/// One of the best three dropped documents may replace the last kept one, if
/// it scores nearly as well and is used together with other documents than
/// the kept ones are.
fn pull_back(
    kept: &[Document],
    dropped: &[Document],
    score: impl Fn(&Document) -> f64,
    share: f64,
) -> Option<Document> {
    let around: HashSet<&str> = kept
        .iter()
        .flat_map(|d| std::iter::once(&d.gene_id).chain(&d.co_activated_with))
        .map(String::as_str)
        .collect();
    let threshold = kept.iter().map(&score).fold(f64::INFINITY, f64::min) * share;
    let mut ranked: Vec<&Document> = dropped.iter().collect();
    ranked.sort_by(|a, b| score(b).partial_cmp(&score(a)).unwrap_or(Ordering::Equal));
    for document in ranked.into_iter().take(3) {
        if score(document) < threshold {
            return None;
        }
        let links: HashSet<&str> = document
            .co_activated_with
            .iter()
            .map(String::as_str)
            .collect();
        let shared = links.intersection(&around).count();
        if !links.is_empty() && (shared as f64 / links.len() as f64) < 0.2 {
            return Some(document.clone());
        }
    }
    None
}
