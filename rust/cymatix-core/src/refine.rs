//! Two small corrections to the order retrieval returned (`scoring/blend.py`):
//! how alike the query and each document sound as frequency spectra, and how
//! often a random walk over used-together links comes past a document. Each
//! multiplies a document's score by a little over 1 at most. The third one,
//! [`follow_topic`], only changes the order.

use std::cmp::Ordering;
use std::collections::hash_map::Entry;
use std::collections::{HashMap, HashSet};

use indexmap::IndexMap;
use md5::{Digest, Md5};
use rusqlite::OptionalExtension;
use serde_json::Value;

use crate::config::Config;
use crate::document::Document;
use crate::pyrandom::PyRandom;
use crate::pytext;
use crate::signals::SynonymMap;
use crate::store::{Reader, StoreError};
use crate::tcm::Snapshot;
use crate::tiers::Contributions;

pub(crate) const BINS: usize = 256;
pub(crate) type Spectrum = [f64; BINS];

/// A bonus counts in proportion to a typical score of this size.
const SCALE_REF: f64 = 10.0;
const SPECTRUM_CAP: f64 = 0.5;
const WALK_CAP: f64 = 1.5;
const TOPIC_CAP: f64 = 0.3;

const RAYS: usize = 100;
const BOUNCES: usize = 2;

pub fn refine(
    reader: &Reader<'_>,
    query: &str,
    documents: Vec<Document>,
    scores: &mut IndexMap<String, f64>,
    max_genes: usize,
    config: &Config,
) -> Result<Vec<Document>, StoreError> {
    let notes = &mut Contributions::new();
    refine_with_notes(reader, query, documents, scores, notes, max_genes, config)
}

/// Like [`refine`], and adds both bonuses to what the tiers gave.
pub fn refine_with_notes(
    reader: &Reader<'_>,
    query: &str,
    mut documents: Vec<Document>,
    scores: &mut IndexMap<String, f64>,
    notes: &mut Contributions,
    max_genes: usize,
    config: &Config,
) -> Result<Vec<Document>, StoreError> {
    let mut note = |id: &str, name: &'static str, bonus: f64| {
        if bonus != 0.0 {
            notes.entry(id.into()).or_default().insert(name, bonus);
        }
    };
    let blends = config.retrieval.blend_mode != "off";
    if blends && config.cymatics.enabled && documents.len() > 1 {
        let tuned = TunedQuery::new(query, &config.synonym_map, peak_width(config));
        for document in &documents {
            let bonus = tuned.likeness(document) * 0.5;
            note(&document.gene_id, "cymatics", bonus);
            // A linked document may have no score yet; it gets one, zero.
            *scores.entry(document.gene_id.clone()).or_insert(0.0) *=
                multiplier(bonus, SPECTRUM_CAP);
        }
        sort_by_score(&mut documents, scores);
    }
    documents.truncate(max_genes);
    if blends && documents.len() >= 3 {
        let start: Vec<String> = documents[..3].iter().map(|d| d.gene_id.clone()).collect();
        let boosts = walk_boosts(reader, &start)?;
        if !boosts.is_empty() {
            for document in &documents {
                if let Some(bonus) = boosts.get(&document.gene_id) {
                    note(&document.gene_id, "harmonic_bin", *bonus);
                    *scores.entry(document.gene_id.clone()).or_insert(0.0) *=
                        multiplier(*bonus, WALK_CAP);
                }
            }
            sort_by_score(&mut documents, scores);
        }
    }
    Ok(documents)
}

/// Moves documents up that fit what the session has been about.
pub fn follow_topic(
    documents: Vec<Document>,
    scores: &IndexMap<String, f64>,
    topic: &Snapshot,
    config: &Config,
) -> Vec<Document> {
    if config.retrieval.blend_mode == "off" {
        return documents;
    }
    let weigh = |d: Document| {
        let score = scores.get(&d.gene_id).copied().unwrap_or(0.0);
        (score * multiplier(topic.bonus(&d), TOPIC_CAP), d)
    };
    let mut weighed: Vec<(f64, Document)> = documents.into_iter().map(weigh).collect();
    weighed.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(Ordering::Equal));
    weighed.into_iter().map(|(_, d)| d).collect()
}

/// Best first; equal scores keep their order.
fn sort_by_score(documents: &mut [Document], scores: &IndexMap<String, f64>) {
    let score = |d: &Document| scores.get(&d.gene_id).copied().unwrap_or(0.0);
    documents.sort_by(|a, b| score(b).partial_cmp(&score(a)).unwrap_or(Ordering::Equal));
}

/// `_scale_relative_multiplier`
fn multiplier(bonus: f64, cap: f64) -> f64 {
    let share = bonus / cap;
    if share <= 0.0 {
        return 1.0;
    }
    1.0 + (cap / SCALE_REF) * share.min(1.0)
}

// -- Spectrum (`scoring/cymatics.py`, the `loops` formula) ------------------

/// The query's spectrum, and how much each frequency counts for it.
struct TunedQuery {
    spectrum: Spectrum,
    weights: Spectrum,
    width: f64,
}

impl TunedQuery {
    fn new(query: &str, synonyms: &SynonymMap, width: f64) -> Self {
        let words = spectrum_keywords(query);
        let related = |word: &String| synonyms.get(&pytext::lower(word)).into_iter().flatten();

        let mut spectrum = [0.0; BINS];
        let mut weights = [0.8; BINS];
        for word in &words {
            add_peak(&mut spectrum, word, 1.0, width);
            for synonym in related(word) {
                add_peak(&mut spectrum, synonym, 0.5, width);
            }
        }
        for word in &words {
            raise(&mut weights, word, 1.5, 3.0, width);
        }
        for synonym in words.iter().flat_map(related) {
            raise(&mut weights, synonym, 1.2, 2.0, width);
        }
        Self {
            spectrum,
            weights,
            width,
        }
    }

    /// Weighted cosine similarity, 0 to 1.
    fn likeness(&self, document: &Document) -> f64 {
        let weighted = |spectrum: &Spectrum| {
            let mut out = *spectrum;
            for (value, weight) in out.iter_mut().zip(&self.weights) {
                *value *= weight;
            }
            out
        };
        let document = spectrum_of(document, self.width);
        likeness(&weighted(&self.spectrum), &weighted(&document))
    }
}

/// Every tag of a document as a peak.
pub(crate) fn spectrum_of(document: &Document, width: f64) -> Spectrum {
    let decay = pytext::round_to(document.decay_score, 2);
    let mut spectrum = [0.0; BINS];
    for tags in [&document.domains, &document.entities] {
        let mut tags = tags.clone();
        tags.sort();
        // Python joins the tags with a bar for its cache and splits them
        // again, so a tag with a bar in it is two.
        for tag in tags.iter().flat_map(|t| t.split('|')) {
            if !tag.is_empty() {
                add_peak(&mut spectrum, tag, decay, width);
            }
        }
    }
    spectrum
}

/// Cosine similarity, 0 to 1.
pub(crate) fn likeness(a: &Spectrum, b: &Spectrum) -> f64 {
    // Added one by one, not with `py_sum`.
    let (mut dot, mut a2, mut b2) = (0.0, 0.0, 0.0);
    for (a, b) in a.iter().zip(b) {
        dot += a * b;
        a2 += a * a;
        b2 += b * b;
    }
    if a2 == 0.0 || b2 == 0.0 {
        return 0.0;
    }
    dot / (a2.sqrt() * b2.sqrt())
}

/// How wide a peak is, in bins.
pub(crate) fn peak_width(config: &Config) -> f64 {
    let narrower = 1.5 * config.budget.splice_aggressiveness;
    let set = config.cymatics.peak_width;
    set.unwrap_or_else(|| (2.0 - narrower).max(0.5))
}

/// How high a bell curve around `center` stands at `bin`.
fn bell(bin: usize, center: usize, width: f64) -> f64 {
    let distance = (bin as f64 - center as f64) / width.max(0.1);
    (-0.5 * distance * distance).exp()
}

/// A peak over all bins, never cut off.
pub(crate) fn add_peak(spectrum: &mut Spectrum, term: &str, height: f64, width: f64) {
    let center = spectrum_bin(term);
    for (bin, value) in spectrum.iter_mut().enumerate() {
        *value += height * bell(bin, center, width);
    }
}

/// Raises the weights near a term towards `top`, up to `reach` widths away.
fn raise(weights: &mut Spectrum, term: &str, top: f64, reach: f64, width: f64) {
    const BASE: f64 = 0.8;
    let center = spectrum_bin(term);
    let radius = (width * reach) as usize + 1;
    let last = (center + radius).min(BINS - 1);
    for (bin, weight) in weights
        .iter_mut()
        .enumerate()
        .take(last + 1)
        .skip(center.saturating_sub(radius))
    {
        *weight = weight.max(BASE + (top - BASE) * bell(bin, center, width));
    }
}

/// The frequency a term stands for.
pub fn spectrum_bin(term: &str) -> usize {
    let hash = Md5::new()
        .chain_update(b"cymatix")
        .chain_update(pytext::lower(term))
        .finalize();
    // Two bytes, lowest first, modulo 256: the first byte.
    hash[0] as usize
}

/// The spectrum has its own idea of a keyword, apart from
/// [`crate::signals::extract`]: up to five words, then all longer ones again.
pub fn spectrum_keywords(query: &str) -> Vec<String> {
    let lower = pytext::lower(query);
    let words: Vec<String> = pytext::split_ws(&lower)
        .into_iter()
        .map(|w| pytext::strip_chars(w, ".,;:!?'\"()[]{}<>/@#$%^&*+=~`|\\—–-"))
        .filter(|w| pytext::char_len(w) > 2 && !STOP_WORDS.contains(w))
        .map(String::from)
        .collect();
    let longer = words.iter().filter(|w| {
        // Some characters stay upper case when lowered; Python asks.
        pytext::char_len(w) > 4 || w.chars().next().is_some_and(char::is_uppercase)
    });
    words.iter().take(5).chain(longer).cloned().collect()
}

#[rustfmt::skip]
const STOP_WORDS: &[&str] = &[
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "shall",
    "should", "may", "might", "must", "can", "could", "about", "above",
    "after", "again", "all", "also", "and", "any", "because", "before",
    "between", "both", "but", "by", "came", "come", "each", "for", "from",
    "get", "got", "her", "here", "him", "his", "how", "into", "its",
    "just", "like", "make", "many", "more", "most", "much", "not", "now",
    "only", "other", "our", "out", "over", "said", "she", "some", "than",
    "that", "their", "them", "then", "there", "these", "they",
    "this", "those", "through", "too", "under", "use", "very", "want",
    "way", "what", "when", "where", "which", "who", "why", "with",
    "you", "your",
];

// -- Random walk (`scoring/ray_trace.py`) -----------------------------------

/// Walks 100 times from the start documents along their links, and boosts
/// what lies on at least a fifth of the walks. Always the same walks: the
/// random numbers start from 0.
pub fn walk_boosts(
    reader: &Reader<'_>,
    start: &[String],
) -> Result<HashMap<String, f64>, StoreError> {
    let mut links: HashMap<String, Vec<String>> = HashMap::new();
    let mut frontier = start.to_vec();
    for _ in 0..BOUNCES {
        let mut next = Vec::new();
        for id in frontier {
            if let Entry::Vacant(place) = links.entry(id) {
                let neighbours = used_together(reader, place.key())?;
                next.extend(neighbours.iter().cloned());
                place.insert(neighbours);
            }
        }
        frontier = next;
    }

    let mut random = PyRandom::new(0);
    let mut visits: HashMap<&str, usize> = HashMap::new();
    for first in start
        .iter()
        .cycle()
        .take(if start.is_empty() { 0 } else { RAYS })
    {
        let mut at = first.as_str();
        let mut seen = HashSet::from([at]);
        for _ in 0..BOUNCES {
            match links.get(at) {
                Some(neighbours) if !neighbours.is_empty() => {
                    at = &neighbours[random.choice_index(neighbours.len())];
                    seen.insert(at);
                }
                _ => break, // and no random number is used up
            }
        }
        for id in seen {
            *visits.entry(id).or_insert(0) += 1;
        }
    }
    Ok(visits
        .into_iter()
        .filter_map(|(id, count)| {
            let weight = match count as f64 / RAYS as f64 {
                share if share >= 0.70 => 1.0,
                share if share >= 0.40 => 0.5,
                share if share >= 0.20 => 0.25,
                _ => return None,
            };
            Some((id.to_string(), weight * 1.5))
        })
        .collect())
}

/// The raw link list, in stored order. Unlike `Document` this does not care
/// whether the rest of the column is valid.
pub(crate) fn used_together(reader: &Reader<'_>, id: &str) -> Result<Vec<String>, StoreError> {
    if reader.is_unlearned() {
        return Ok(Vec::new());
    }
    let signals: Option<Option<String>> = reader
        .connection()
        .prepare_cached("SELECT epigenetics FROM genes WHERE gene_id = ?")?
        .query_row([id], |row| row.get(0))
        .optional()?;
    Ok(signals
        .flatten()
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
        .and_then(|signals| serde_json::from_value(signals.get("co_activated_with")?.clone()).ok())
        .unwrap_or_default())
}
