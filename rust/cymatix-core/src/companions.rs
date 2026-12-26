//! More chunks of the files already chosen, for answers with whole documents
//! (`cymatix_context/companions.py`). Never a new file.

use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};

use indexmap::{IndexMap, IndexSet};

use crate::document::Document;
use crate::pytext::{lower, py_sum};

#[rustfmt::skip]
pub(crate) const STOP_WORDS: &[&str] = &[
    "a", "an", "and", "are", "as", "at", "be", "been", "by", "can", "could", "did", "do", "does",
    "for", "from", "has", "have", "how", "if", "in", "into", "is", "it", "its", "of", "on", "or",
    "our", "should", "that", "the", "their", "these", "they", "this", "to", "was", "we", "were",
    "what", "when", "where", "which", "who", "why", "will", "with", "would", "you", "your",
];

/// `\uXXXX`, `\n` and `\"` as they stand in JSON text are read as what they
/// mean.
pub(crate) fn unescape(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(at) = rest.find("\\u") {
        out.push_str(&rest[..at]);
        let code = rest
            .get(at + 2..at + 6)
            .filter(|hex| hex.bytes().all(|b| b.is_ascii_hexdigit()))
            .and_then(|hex| u32::from_str_radix(hex, 16).ok());
        match code {
            Some(code) => {
                // Half a surrogate pair is no character, and part of no word.
                out.push(char::from_u32(code).unwrap_or('\u{fffd}'));
                rest = &rest[at + 6..];
            }
            None => {
                out.push_str("\\u");
                rest = &rest[at + 2..];
            }
        }
    }
    out.push_str(rest);
    out.replace("\\n", " ").replace("\\\"", "\"")
}

fn words(text: &str) -> Vec<String> {
    lower(&unescape(text))
        .split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit()))
        .filter(|w| w.len() > 1 && !STOP_WORDS.contains(w))
        .map(String::from)
        .collect()
}

/// Picks up to `max` of `documents` from the sources of `seeds`, the most
/// useful first. `accept` may refuse one, for example because it does not fit.
pub fn rank_companions(
    query: &str,
    seeds: &[&Document],
    documents: Vec<Document>,
    max: usize,
    mut accept: impl FnMut(&Document) -> bool,
) -> Vec<Document> {
    let mut source_rank: HashMap<&str, usize> = HashMap::new();
    let mut positions: HashMap<&str, Vec<i64>> = HashMap::new();
    for (rank, seed) in seeds.iter().enumerate() {
        if let Some(source) = seed.source_id.as_deref().filter(|s| !s.is_empty()) {
            source_rank.entry(source).or_insert(rank + 1);
            let at = seed.sequence_index.unwrap_or(0);
            positions.entry(source).or_default().push(at);
        }
    }
    let present: HashSet<&str> = seeds.iter().map(|d| d.gene_id.as_str()).collect();
    let source = |d: &Document| d.source_id.clone().unwrap_or_default();
    let candidates: IndexMap<String, Document> = documents
        .into_iter()
        .filter(|d| {
            !present.contains(d.gene_id.as_str()) && source_rank.contains_key(source(d).as_str())
        })
        .map(|d| (d.gene_id.clone(), d))
        .collect();
    let mut candidates: Vec<Document> = candidates.into_values().collect();

    // BM25 among the candidates.
    let counts: HashMap<String, HashMap<String, usize>> = candidates
        .iter()
        .map(|d| {
            let mut count = HashMap::new();
            for word in words(&d.content) {
                *count.entry(word).or_insert(0) += 1;
            }
            (d.gene_id.clone(), count)
        })
        .collect();
    let terms: IndexSet<String> = words(query).into_iter().collect();
    let n = candidates.len() as f64;
    let length = |id: &str| counts[id].values().sum::<usize>() as f64;
    let mean = candidates.iter().map(|d| length(&d.gene_id)).sum::<f64>() / n.max(1.0);
    let scores: HashMap<String, f64> = candidates
        .iter()
        .map(|d| {
            let count = &counts[&d.gene_id];
            let score = py_sum(terms.iter().filter_map(|term| {
                let tf = *count.get(term)? as f64;
                let df = counts.values().filter(|c| c.contains_key(term)).count() as f64;
                let rarity = (1.0 + (n - df + 0.5) / (df + 0.5)).ln();
                let size = 0.25 + 0.75 * length(&d.gene_id) / mean.max(1.0);
                Some(rarity * tf * 2.2 / (tf + 1.2 * size))
            }));
            let rank = source_rank[source(d).as_str()] as f64;
            (d.gene_id.clone(), score / (1.0 + 0.25 * (rank - 1.0)))
        })
        .collect();

    let mut added: HashMap<String, usize> = HashMap::new();
    let mut chosen = Vec::new();
    while !candidates.is_empty() && chosen.len() < max {
        // Each chunk taken from a source makes the next from it less useful.
        let worth = |d: &Document| {
            let taken = added.get(&source(d)).copied().unwrap_or(0) as f64;
            scores[&d.gene_id] / (1.0 + taken)
        };
        let distance = |d: &Document| {
            let at = d.sequence_index.unwrap_or(0);
            let near = positions[source(d).as_str()].iter();
            near.map(|p| (at - p).abs()).min()
        };
        let best = (0..candidates.len())
            .min_by(|i, j| {
                let (a, b) = (&candidates[*i], &candidates[*j]);
                worth(b)
                    .partial_cmp(&worth(a))
                    .unwrap_or(Ordering::Equal)
                    .then_with(|| {
                        source_rank[source(a).as_str()].cmp(&source_rank[source(b).as_str()])
                    })
                    .then_with(|| distance(a).cmp(&distance(b)))
                    .then_with(|| a.gene_id.cmp(&b.gene_id))
            })
            .expect("there are candidates");
        let document = candidates.remove(best);
        if accept(&document) {
            *added.entry(source(&document)).or_insert(0) += 1;
            chosen.push(document);
        }
    }
    chosen
}
