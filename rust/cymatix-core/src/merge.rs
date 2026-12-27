//! A question asked together with rephrasings of it. Documents often say a
//! thing in other words than the question does, so each wording is searched
//! for, and the results are merged by rank. The caller writes the rephrasings:
//! no model runs here.

use std::borrow::Cow;
use std::collections::HashMap;

use crate::config::Config;
use crate::rank::by_score;

/// More rephrasings than this are refused.
pub const MOST: usize = 8;
/// Each wording can rank at least this many full-text hits.
const SHORTLIST: i64 = 200;
/// How much of each order counts.
const DEPTH: usize = 100;
/// The first place counts `1 / PRIOR`, the next `1 / (PRIOR + 1)`. Chosen on half
/// of the questions of 24 benchmarks, against 10, 20, 40 and 60.
const PRIOR: usize = 5;
/// What the list of the filing a question names counts, next to one wording.
pub(crate) const FILING: f64 = 2.0;

/// Those that say something the question and the ones before them do not.
pub fn new_wordings<'a>(query: &str, rephrasings: &'a [String]) -> Vec<&'a str> {
    let mut new: Vec<&str> = Vec::new();
    for text in rephrasings {
        let text = text.trim();
        if !text.is_empty() && text != query.trim() && !new.contains(&text) {
            new.push(text);
        }
    }
    new
}

/// The settings each of several wordings is searched with.
pub(crate) fn settings(config: &Config) -> Cow<'_, Config> {
    if config.retrieval.bm25_shortlist_size >= SHORTLIST {
        return Cow::Borrowed(config);
    }
    let mut config = config.clone();
    config.retrieval.bm25_shortlist_size = SHORTLIST;
    Cow::Owned(config)
}

/// Adds up what each document's places in the lists count. Best first; equal
/// ones by id.
pub fn by_rank(lists: &[Vec<String>]) -> Vec<(String, f64)> {
    weighted(lists.iter().map(|list| (list.as_slice(), 1.0)))
}

/// The same with lists that count more or less than others.
pub(crate) fn weighted<'a>(
    lists: impl IntoIterator<Item = (&'a [String], f64)>,
) -> Vec<(String, f64)> {
    let mut scores: HashMap<&str, f64> = HashMap::new();
    for (list, weight) in lists {
        for (at, id) in list.iter().take(DEPTH).enumerate() {
            *scores.entry(id).or_insert(0.0) += weight / (PRIOR + at) as f64;
        }
    }
    let mut merged: Vec<(String, f64)> = scores
        .into_iter()
        .map(|(id, score)| (id.to_string(), score))
        .collect();
    merged.sort_by(by_score);
    merged
}
