//! A calibration each store makes for itself, from the questions it was asked
//! and without right answers (`[know] self_calibrate`).
//!
//! Every question is looked at twice: as answered, and with the best match and
//! its copies left out, as if the store did not have them. If answers without
//! the best match look as good as those with it, looking good means nothing in
//! this store, and it never says know. Otherwise the share of wrong ones above
//! a score follows from how many of the second kind get there, as in the
//! target-decoy method of mass spectrometry. The best of many wrong documents
//! beats the second best, though, so a third look without the next best one
//! measures that step, and the estimate allows for it. Measured in
//! `docs/benchmarks/2026-12-26-know-self-calibration.md`.

use std::collections::{HashMap, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use indexmap::IndexMap;
use rusqlite::OptionalExtension;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::assemble::sha256_hex;
use crate::config::Config;
use crate::document::Document;
use crate::dump::StageDump;
use crate::kernels::bm25;
use crate::know::{Basis, Known, MtimeCache};
use crate::marks::{self, Marked, Marks};
use crate::packet::{build_packet, PacketRequest};
use crate::refine::refine;
use crate::sidecars;
use crate::store::{Reader, Store, StoreError};
use crate::window::{build_window, WindowRequest};

/// How many numbers describe how well an answer matches.
pub const SIGNALS: usize = 9;
/// With fewer questions a store does not judge itself: by chance it would too
/// often promise too much.
pub const FEWEST_QUESTIONS: usize = 200;
/// The newest ones count.
pub(crate) const MOST_QUESTIONS: usize = 500;
/// Of those it calls known, at least this share should be right.
pub(crate) const TARGET: f64 = 0.85;
/// Of answers without the best match, at most this share may be called known.
const MOST_ABSENT: f64 = 0.15;
/// A cut has to let through at least this many questions.
const LEAST_KNOWN: usize = 20;
/// The store changed when it has this much more or fewer documents.
const CHANGED: f64 = 0.10;
/// Changes when the signals or the fit do.
const VERSION: u32 = 4;

// -- How well an answer matches -------------------------------------------------

/// What full text found out about a question.
#[derive(Debug, Clone, Default)]
pub struct Matched {
    /// The words it searched for.
    pub words: Vec<String>,
    /// How well documents match them.
    pub scores: HashMap<String, f64>,
    /// The documents chosen for the answer. It may bring others along, which
    /// say nothing about the match. Empty when it brings none.
    pub chosen: HashSet<String>,
    /// Several searches were merged. A store is calibrated with single ones, so
    /// only what the question found by itself can be judged.
    pub is_merged: bool,
    /// That, best first, with the score of each. Empty when it found nothing.
    pub found: IndexMap<String, f64>,
    /// The documents of `found` that an answer to the question alone would
    /// have brought. `None` until [`Matched::read_own`], and when nothing asks
    /// for them.
    pub own: Option<Vec<Document>>,
}

impl Matched {
    /// Reads what the question found by itself, if a verdict will need it.
    pub fn read_own(
        &mut self,
        reader: &Reader<'_>,
        query: &str,
        config: &Config,
        way: Way,
        now: f64,
    ) -> Result<(), StoreError> {
        let is_asked = || {
            let made = config.know.own.get();
            made.is_some_and(|made| made.can_know(way, config))
        };
        if !self.is_merged || !config.know.judges_itself() || !is_asked() {
            return Ok(());
        }
        let ids: Vec<String> = self.found.keys().take(2 * way.seats()).cloned().collect();
        let documents = reader.documents(&ids, now)?.into_values().collect();
        self.own = Some(match way {
            Way::Context => {
                let scores = &mut self.found.clone();
                refine(reader, query, documents, scores, way.seats(), config)?
            }
            Way::Packet => documents,
        });
        Ok(())
    }
}

/// One document of an answer, as far as the signals look at it.
#[derive(Debug, Clone, PartialEq)]
pub struct Evidence {
    pub id: String,
    pub source: String,
    /// Per word of the question: 1 in the text, 2 in the name of the source,
    /// 3 in both.
    pub has: Vec<u8>,
    /// In words.
    pub length: usize,
    /// How well full text matched it; 0 when another search found it.
    pub score: f64,
}

impl Evidence {
    /// What is left without the first one and its copies: those of the same
    /// source, and those as long with the same words of the question.
    pub fn without_first(all: &[Self]) -> Vec<Self> {
        let Some(first) = all.first() else {
            return Vec::new();
        };
        let is_copy = |e: &Self| {
            let longer = e.length.max(first.length) as f64;
            let alike = e.length.abs_diff(first.length) as f64 <= 0.05 * longer;
            (!e.source.is_empty() && e.source == first.source) || (alike && e.has == first.has)
        };
        all.iter()
            .skip(1)
            .filter(|e| !is_copy(e))
            .cloned()
            .collect()
    }
}

/// `counts`: how many of the `total` documents have each word of the question.
/// `None` when there is nothing to go by.
pub fn signals(counts: &[u64], total: u64, found: &[Evidence]) -> Option<[f64; SIGNALS]> {
    if counts.is_empty() || found.is_empty() {
        return None;
    }
    let weight = |count: &u64| {
        let (n, count) = (total as f64, (*count).min(total) as f64);
        (1.0 + (n - count + 0.5) / (count + 0.5)).ln()
    };
    let weights: Vec<f64> = counts.iter().map(weight).collect();
    let whole: f64 = weights.iter().sum();
    let covered = |e: &Evidence| {
        let there = weights.iter().zip(&e.has).filter(|(_, has)| **has > 0);
        there.map(|(w, _)| w).sum::<f64>() / whole
    };
    let covered: Vec<f64> = found.iter().map(covered).collect();
    let best = (1..covered.len()).fold(0, |a, b| if covered[b] > covered[a] { b } else { a });
    let mut others = covered.clone();
    others.remove(best);

    // The rarest words that the store has at all.
    let mut rare: Vec<usize> = (0..counts.len()).filter(|i| counts[*i] > 0).collect();
    rare.sort_by_key(|i| counts[*i]);
    rare.truncate(3);
    let has_rare = rare.iter().filter(|i| found[0].has[**i] > 0).count();

    let mut scores: Vec<f64> = found.iter().map(|e| e.score.abs()).collect();
    let first = scores[0];
    scores.sort_by(|a, b| b.total_cmp(a));
    let top = scores[0];
    let falls_to = |score: Option<&f64>| match score {
        Some(score) if top > 0.0 => 1.0 - score / top,
        _ => 0.0,
    };
    Some([
        covered[0],
        covered[best],
        has_rare as f64 / rare.len().max(1) as f64,
        top / whole,
        falls_to(scores.get(1)),
        falls_to(scores.last()),
        median(&mut others).map_or(0.0, |other| covered[best] - other),
        f64::from(u8::from(first == top)),
        (counts.len() as f64).ln(),
    ])
}

fn median(of: &mut [f64]) -> Option<f64> {
    of.sort_by(f64::total_cmp);
    let half = of.len() / 2;
    match of.len() {
        0 => None,
        n if n % 2 == 1 => Some(of[half]),
        _ => Some((of[half - 1] + of[half]) / 2.0),
    }
}

/// A question and what was found for it.
struct Seen {
    counts: Vec<u64>,
    total: u64,
    found: Vec<Evidence>,
}

/// `None` without a full-text index to count words with.
fn see<'d>(
    reader: &Reader<'_>,
    config: &Config,
    matched: &Matched,
    documents: impl Iterator<Item = &'d Document>,
) -> Result<Option<Seen>, StoreError> {
    let mut words: Vec<String> = Vec::new();
    for word in bm25::stems(&matched.words.join(" ")) {
        if !words.contains(&word) {
            words.push(word);
        }
    }
    let Some(index) = sidecars::text_index(reader, config)? else {
        return Ok(None);
    };
    let Some((counts, total)) = index.doc_freqs(&words)? else {
        return Ok(None);
    };
    let evidence = |d: &Document| {
        let text = bm25::stems(&format!("{} {}", d.content, d.complement));
        let source = d.source_id.clone().unwrap_or_default();
        let name: HashSet<String> = bm25::stems(&source).into_iter().collect();
        let length = text.len();
        let text: HashSet<String> = text.into_iter().collect();
        let has = |w: &String| u8::from(text.contains(w)) + 2 * u8::from(name.contains(w));
        Evidence {
            has: words.iter().map(has).collect(),
            id: d.gene_id.clone(),
            source,
            length,
            score: matched.scores.get(&d.gene_id).copied().unwrap_or(0.0),
        }
    };
    let found = documents.map(evidence).collect();
    Ok(Some(Seen {
        counts,
        total,
        found,
    }))
}

// -- The rule --------------------------------------------------------------------

/// The signals of one question with its best match, without it, and without
/// the next best one as well.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Look {
    pub target: [f64; SIGNALS],
    pub decoy: [f64; SIGNALS],
    pub second: [f64; SIGNALS],
}

/// When an answer is called known.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Rule {
    mean: [f64; SIGNALS],
    scale: [f64; SIGNALS],
    betas: [f64; SIGNALS],
    intercept: f64,
    /// From this rate on. `None`: this store cannot tell, and never says know.
    pub cut: Option<f64>,
    /// The estimated share of right ones among those called known.
    pub right: f64,
    /// The share called known without their best match.
    pub absent_know: f64,
    /// The share of questions called known.
    pub know: f64,
    /// The rates of the questions it was made from, sorted.
    #[serde(default)]
    past: Vec<f64>,
}

impl Rule {
    pub fn fit(looks: &[Look]) -> Self {
        const FOLDS: usize = 3;
        // Each question is rated by a fit that has not seen it.
        let [mut targets, mut decoys, mut seconds] = [(); 3].map(|()| Vec::new());
        for fold in 0..FOLDS {
            let rest = looks.iter().enumerate().filter(|(i, _)| i % FOLDS != fold);
            let rule = Self::logistic(&rest.map(|(_, look)| look).collect::<Vec<_>>());
            for i in (fold..looks.len()).step_by(FOLDS) {
                targets.push(rule.rate(&looks[i].target));
                decoys.push(rule.rate(&looks[i].decoy));
                seconds.push(rule.rate(&looks[i].second));
            }
        }
        for rates in [&mut targets, &mut decoys, &mut seconds] {
            rates.sort_by(f64::total_cmp);
        }
        let mut rule = Self::logistic(&looks.iter().collect::<Vec<_>>());
        rule.set_cut(&targets, &decoys, &seconds);
        rule.past = targets;
        rule
    }

    /// All sorted.
    fn set_cut(&mut self, targets: &[f64], decoys: &[f64], seconds: &[f64]) {
        const STEEPEST: f64 = 5.0;
        if targets.len() < LEAST_KNOWN {
            return;
        }
        let n = targets.len() as f64;
        // Scores in the lower half of those without the best match are nearly
        // all misses. How many answers are down there tells how many misses
        // there are; the upper 90% bound of that counts.
        let half = decoys.len() / 2;
        let low = match decoys.len() % 2 {
            1 => decoys[half],
            _ => (decoys[half - 1] + decoys[half]) / 2.0,
        };
        let below = |of: &[f64], x: f64| of.partition_point(|s| *s < x);
        let expected = below(decoys, low).max(1) as f64;
        let share = (below(targets, low) as f64 / expected).min(1.0);
        let misses = share + 1.28 * (share.max(1.0 / expected) / expected).sqrt();
        let misses = misses.min(1.0);
        // The lowest cut that keeps both promises.
        for cut in targets {
            let known = targets.len() - below(targets, *cut);
            let absent = decoys.len() - below(decoys, *cut);
            let fewer = seconds.len() - below(seconds, *cut);
            let step = (absent as f64 + 1.0) / (fewer as f64 + 1.0);
            let wrong = misses * (absent as f64 + 1.0) * step.clamp(1.0, STEEPEST);
            let right = 1.0 - wrong / known as f64;
            let absent = absent as f64 / n;
            if known >= LEAST_KNOWN && right >= TARGET && absent <= MOST_ABSENT {
                self.cut = Some(*cut);
                (self.right, self.absent_know, self.know) = (right, absent, known as f64 / n);
                return;
            }
        }
    }

    /// Tells answers from answers without their best match: a logistic
    /// regression with a ridge, as scikit-learn's with `C = 0.3`.
    fn logistic(looks: &[&Look]) -> Self {
        const RIDGE: f64 = 1.0 / 0.3;
        const N: usize = SIGNALS + 1;
        let targets = looks.iter().map(|l| (&l.target, 1.0));
        let rows: Vec<(&[f64; SIGNALS], f64)> = targets
            .chain(looks.iter().map(|l| (&l.decoy, 0.0)))
            .collect();
        let count = rows.len().max(1) as f64;
        let mean = std::array::from_fn(|i| rows.iter().map(|(x, _)| x[i]).sum::<f64>() / count);
        let scale = std::array::from_fn(|i| {
            let square = |(x, _): &(&[f64; SIGNALS], f64)| (x[i] - mean[i]).powi(2);
            let deviation = (rows.iter().map(square).sum::<f64>() / count).sqrt();
            // One that never varies says nothing.
            if deviation > 1e-12 {
                deviation
            } else {
                1.0
            }
        });
        let mut rule = Self {
            mean,
            scale,
            betas: [0.0; SIGNALS],
            intercept: 0.0,
            cut: None,
            right: 0.0,
            absent_know: 0.0,
            know: 0.0,
            past: Vec::new(),
        };
        for _ in 0..50 {
            // One step of Newton's method. The last place is the intercept.
            let mut slope = [0.0; N];
            let mut curve = [[0.0; N]; N];
            for (x, y) in &rows {
                let p = rule.rate(x);
                let x: [f64; N] = std::array::from_fn(|i| match i {
                    SIGNALS => 1.0,
                    i => (x[i] - mean[i]) / scale[i],
                });
                for i in 0..N {
                    slope[i] += (p - y) * x[i];
                    for j in 0..N {
                        curve[i][j] += p * (1.0 - p) * x[i] * x[j];
                    }
                }
            }
            for i in 0..SIGNALS {
                slope[i] += RIDGE * rule.betas[i];
                curve[i][i] += RIDGE;
            }
            curve[SIGNALS][SIGNALS] += 1e-9;
            let step = solve(curve, slope);
            for i in 0..SIGNALS {
                rule.betas[i] -= step[i];
            }
            rule.intercept -= step[SIGNALS];
            if step.iter().all(|s| s.abs() < 1e-10) {
                break;
            }
        }
        rule
    }

    /// 0 to 1: how much an answer looks like one with its best match.
    pub fn rate(&self, x: &[f64; SIGNALS]) -> f64 {
        let part = |i: usize| self.betas[i] * (x[i] - self.mean[i]) / self.scale[i];
        let z = self.intercept + (0..SIGNALS).map(part).sum::<f64>();
        1.0 / (1.0 + (-z).exp())
    }

    /// How sure the store is, when it calls the answer known.
    pub fn known(&self, x: &[f64; SIGNALS]) -> Option<f64> {
        self.cut
            .filter(|cut| self.rate(x) >= *cut)
            .map(|_| self.right)
    }

    /// Where a rate stands among those of past questions, never quite 0 or 1.
    pub fn place(&self, rate: f64) -> f64 {
        let below = self.past.partition_point(|past| *past < rate);
        (below as f64 + 0.5) / (self.past.len() as f64 + 1.0)
    }
}

/// Gaussian elimination with the largest pivot. The matrix has a ridge, so
/// there is one.
#[allow(clippy::needless_range_loop)]
fn solve<const N: usize>(mut a: [[f64; N]; N], mut b: [f64; N]) -> [f64; N] {
    for i in 0..N {
        let largest = (i..N).max_by(|x, y| a[*x][i].abs().total_cmp(&a[*y][i].abs()));
        let largest = largest.expect("i is below N");
        a.swap(i, largest);
        b.swap(i, largest);
        for row in i + 1..N {
            let factor = a[row][i] / a[i][i];
            for column in i..N {
                a[row][column] -= factor * a[i][column];
            }
            b[row] -= factor * b[i];
        }
    }
    for i in (0..N).rev() {
        let known: f64 = (i + 1..N).map(|j| a[i][j] * b[j]).sum();
        b[i] = (b[i] - known) / a[i][i];
    }
    b
}

// -- What is kept ------------------------------------------------------------------

/// The two kinds of answers. They search differently, so each has its rule.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Way {
    /// `/context`
    Context,
    /// `/context/packet`
    Packet,
}

impl Way {
    /// The signals look at this many documents, with the best match and
    /// without it: a longer list alone would make a difference.
    fn seats(self) -> usize {
        match self {
            Self::Context => 12,
            Self::Packet => 8,
        }
    }
}

/// One store, or one shard of a lane. Which one it is follows from its first
/// document.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Part {
    pub first: String,
    pub documents: i64,
}

impl Part {
    fn of(reader: &Reader<'_>) -> Result<Self, StoreError> {
        let sql = "SELECT gene_id FROM genes ORDER BY rowid LIMIT 1";
        let first = reader.connection().query_row(sql, [], |row| row.get(0));
        Ok(Self {
            first: first.optional()?.unwrap_or_default(),
            documents: reader.corpus_size()?,
        })
    }
}

/// Kept beside the store, in `<store>.know.json`. It holds no question and no
/// text.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Calibration {
    v: u32,
    /// The program that made it.
    engine: Option<String>,
    /// A hash of the settings that change answers.
    settings: String,
    pub made_at: f64,
    /// How many questions it was made from.
    pub questions: usize,
    /// What it was made with. More than one for a lane that serves shards.
    pub parts: Vec<Part>,
    context: Rule,
    packet: Rule,
    /// What people's marks say. `None` before somebody looked at them.
    pub marks: Option<Marks>,
}

/// `<store>.know.json`
pub fn file_of(store: &Path) -> PathBuf {
    let mut path = store.as_os_str().to_owned();
    path.push(".know.json");
    path.into()
}

fn engine() -> Option<String> {
    option_env!("CYMATIX_BUILD_COMMIT").map(String::from)
}

fn settings_of(config: &Config) -> String {
    let settings = json!([
        config.retrieval,
        config.budget,
        config.abstain,
        config.classifier,
        config.cymatics,
        config.synonym_map,
    ]);
    sha256_hex(&settings.to_string())
}

impl Calibration {
    pub fn new(
        reader: &Reader<'_>,
        config: &Config,
        questions: usize,
        now: f64,
        context: Rule,
        packet: Rule,
    ) -> Result<Self, StoreError> {
        Ok(Self {
            v: VERSION,
            engine: engine(),
            settings: settings_of(config),
            made_at: now,
            questions,
            parts: vec![Part::of(reader)?],
            context,
            packet,
            marks: None,
        })
    }

    /// Whether any answer can be called known.
    fn can_know(&self, way: Way, config: &Config) -> bool {
        let marked = self.marks.as_ref().map(|marks| marks.of(way));
        let is_checked = marked.is_some_and(|marked| marked.share > 0.0);
        let is_silent = marked.is_some_and(|marked| marked.is_silent);
        let estimates = !config.know.require_marks && !is_silent;
        is_checked || (estimates && self.rule(way).cut.is_some())
    }

    /// How sure the store is, when it calls the answer known.
    fn known(&self, way: Way, config: &Config, x: &[f64; SIGNALS]) -> Option<Known> {
        let marked = self.marks.as_ref().map(|marks| marks.of(way));
        let checked = marked.and_then(|marked| self.checked(way, marked, x));
        let checked = checked.map(|confidence| Known {
            confidence,
            basis: Basis::Checked,
        });
        let is_silent = marked.is_some_and(|marked| marked.is_silent);
        if checked.is_some() || config.know.require_marks || is_silent {
            return checked;
        }
        self.rule(way).known(x).map(|confidence| Known {
            confidence,
            basis: Basis::Estimated,
        })
    }

    /// How sure the marks make it, when they let the answer through.
    fn checked(&self, way: Way, marked: &Marked, x: &[f64; SIGNALS]) -> Option<f64> {
        let rule = self.rule(way);
        let rate = rule.rate(x);
        let is_known = match marked.is_own_cut {
            true => rate >= rule.cut?,
            false => {
                marked.share > 0.0 && rate.is_finite() && rule.place(rate) >= 1.0 - marked.share
            }
        };
        is_known.then_some(marked.expected)
    }

    /// To show it. The rates of past questions are many numbers that say little.
    pub fn as_json(&self) -> Value {
        let mut shown = json!(self);
        for way in ["context", "packet"] {
            if let Some(rule) = shown[way].as_object_mut() {
                rule.remove("past");
            }
        }
        shown
    }

    pub fn rule(&self, way: Way) -> &Rule {
        match way {
            Way::Context => &self.context,
            Way::Packet => &self.packet,
        }
    }

    /// `None` without a file, or with one that cannot be read: then the store
    /// has to calibrate itself again.
    pub fn load(store: &Path) -> Option<Self> {
        let path = file_of(store);
        let text = std::fs::read_to_string(&path).ok()?;
        serde_json::from_str(&text)
            .inspect_err(|e| log::warn!("ignoring the calibration {}: {e}", path.display()))
            .ok()
    }

    /// Writes the file anew, as a whole.
    pub fn save(&self, store: &Path) -> std::io::Result<()> {
        let path = file_of(store);
        let mut half = path.clone().into_os_string();
        half.push(".tmp");
        let text = serde_json::to_string_pretty(self).expect("numbers have a form");
        std::fs::write(&half, text)?;
        std::fs::rename(&half, &path).inspect_err(|_| _ = std::fs::remove_file(&half))
    }

    /// Whether it was made by this program with this store and these settings.
    pub fn fits(&self, reader: &Reader<'_>, config: &Config) -> Result<bool, StoreError> {
        let part = Part::of(reader)?;
        Ok(self.v == VERSION
            && self.engine == engine()
            && self.settings == settings_of(config)
            && matches!(&self.parts[..], [only] if only.first == part.first))
    }

    /// Whether it should be made again, now that there are this many
    /// questions.
    fn is_outdated(&self, reader: &Reader<'_>, questions: usize) -> Result<bool, StoreError> {
        let before: i64 = self.parts.iter().map(|part| part.documents).sum();
        let change = (reader.corpus_size()? - before).abs() as f64;
        Ok(change > CHANGED * before as f64 || questions >= 2 * self.questions)
    }
}

/// The calibration of an open store. All copies of its settings share it.
#[derive(Debug, Clone, Default)]
pub struct Own(Arc<Mutex<State>>);

#[derive(Debug, Default)]
struct State {
    calibration: Option<Arc<Calibration>>,
    /// Questions since the start, for those that no log has.
    asked: VecDeque<String>,
}

/// It is no setting, so it does not make two of them different.
impl PartialEq for Own {
    fn eq(&self, _: &Self) -> bool {
        true
    }
}

impl Own {
    fn state(&self) -> MutexGuard<'_, State> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn get(&self) -> Option<Arc<Calibration>> {
        self.state().calibration.clone()
    }

    pub fn set(&self, calibration: Calibration) {
        self.state().calibration = Some(Arc::new(calibration));
    }

    /// Remembers a question to calibrate with.
    pub fn note(&self, question: &str) {
        let asked = &mut self.state().asked;
        // Asked again, it only becomes the newest.
        if let Some(at) = asked.iter().position(|known| known == question) {
            asked.remove(at);
        } else if asked.len() >= MOST_QUESTIONS {
            asked.pop_front();
        }
        asked.push_back(question.to_string());
    }
}

// -- Judging an answer ----------------------------------------------------------------

/// How sure the store is of this answer, when it calls it known. `None` also
/// when it is not to calibrate itself or has not yet.
pub fn known(
    reader: &Reader<'_>,
    config: &Config,
    way: Way,
    matched: &Matched,
    documents: &[&Document],
) -> Option<Known> {
    // It was not made for those who may see only a part.
    if !config.know.judges_itself() || reader.is_limited() {
        return None;
    }
    let calibration = config.know.own.get()?;
    if !calibration.can_know(way, config) {
        return None;
    }
    let signals = judged(reader, config, way, matched, documents)?;
    calibration.known(way, config, &signals)
}

/// The signals of an answer. `None` when there is nothing to judge.
pub fn judged(
    reader: &Reader<'_>,
    config: &Config,
    way: Way,
    matched: &Matched,
    documents: &[&Document],
) -> Option<[f64; SIGNALS]> {
    let own: Vec<&Document>;
    let documents = match (matched.is_merged, &matched.own) {
        (false, _) => documents,
        (true, None) => return None,
        (true, Some(found)) => {
            // What was rated has to be in the answer.
            let best = &found.first()?.gene_id;
            documents.iter().find(|d| d.gene_id == *best)?;
            own = found.iter().collect();
            &own
        }
    };
    let is_chosen = |d: &&Document| {
        matched.is_merged || matched.chosen.is_empty() || matched.chosen.contains(&d.gene_id)
    };
    let documents = documents.iter().copied().filter(is_chosen);
    let seen = see(reader, config, matched, documents.take(way.seats()))
        .inspect_err(|e| log::warn!("could not rate a match: {e}"))
        .ok()??;
    signals(&seen.counts, seen.total, &seen.found)
}

// -- Calibrating ----------------------------------------------------------------------

/// The newest questions, each once: those of this run and those in the log.
fn questions(reader: &Reader<'_>, own: &Own) -> Result<Vec<String>, StoreError> {
    let mut found: Vec<String> = own.state().asked.iter().rev().cloned().collect();
    if reader.features().has_table("health_log") {
        let sql = "SELECT query FROM health_log WHERE query != '' ORDER BY id DESC LIMIT ?";
        let mut find = reader.connection().prepare_cached(sql)?;
        for question in find.query_map([10 * MOST_QUESTIONS as i64], |row| row.get(0))? {
            found.push(question?);
        }
    }
    let mut seen = HashSet::new();
    found.retain(|question| seen.insert(question.clone()));
    found.truncate(MOST_QUESTIONS);
    // In which order they came must make no difference to the fit.
    found.sort_unstable();
    Ok(found)
}

/// Calibrates the store when that is due. After every question `rest` gets the
/// time that took, to wait as long; when it says no, everything is left as it
/// was. Returns whether there is a new calibration.
pub fn calibrate(
    store: &Store,
    config: &Config,
    now: f64,
    rest: &dyn Fn(Duration) -> bool,
) -> Result<bool, StoreError> {
    if !config.know.judges_itself() {
        return Ok(false);
    }
    let is_new = fit_rules(store, config, now, rest)?;
    Ok(look_at_marks(store, config, now, rest)? || is_new)
}

/// Marks are looked at whenever they or the rules have changed.
fn look_at_marks(
    store: &Store,
    config: &Config,
    now: f64,
    rest: &dyn Fn(Duration) -> bool,
) -> Result<bool, StoreError> {
    let own = &config.know.own;
    let Some(made) = own.get() else {
        return Ok(false);
    };
    // With other settings answers would be rated that the rules never saw.
    if !made.fits(&store.reader()?, config)? {
        return Ok(false);
    }
    let Some(marks) = marks::judge(store, config, &made, now, rest)? else {
        return Ok(false);
    };
    for (name, way) in [("/context", Way::Context), ("/context/packet", Way::Packet)] {
        let marked = marks.of(way);
        log::info!(
            "{name}: {} marks let {:.0}% of the questions be known{}",
            marked.counted,
            100.0 * marked.share,
            match marked.is_silent {
                true => ", and the store's own estimate is wrong too often",
                false => "",
            }
        );
    }
    own.set(Calibration {
        marks: Some(marks),
        ..Calibration::clone(&made)
    });
    Ok(true)
}

fn fit_rules(
    store: &Store,
    config: &Config,
    now: f64,
    rest: &dyn Fn(Duration) -> bool,
) -> Result<bool, StoreError> {
    let own = &config.know.own;
    let reader = store.reader()?;
    let questions = questions(&reader, own)?;
    if questions.len() < FEWEST_QUESTIONS || sidecars::text_index(&reader, config)?.is_none() {
        return Ok(false);
    }
    if let Some(made) = own.get() {
        if made.fits(&reader, config)? && !made.is_outdated(&reader, questions.len())? {
            return Ok(false);
        }
    }
    // A question must not hold the store as it was for minutes.
    drop(reader);
    let mut rules = Vec::new();
    for way in [Way::Context, Way::Packet] {
        let mut looks = Vec::new();
        for question in &questions {
            let started = Instant::now();
            let reader = store.reader()?;
            looks.extend(look_at(&reader, config, way, question, now)?);
            drop(reader);
            if !rest(started.elapsed()) {
                return Ok(false);
            }
        }
        rules.push(Rule::fit(&looks));
    }
    let (packet, context) = (rules.pop().expect("two"), rules.pop().expect("two"));
    let reader = store.reader()?;
    let made = Calibration::new(&reader, config, questions.len(), now, context, packet)?;
    for (name, rule) in [
        ("/context", &made.context),
        ("/context/packet", &made.packet),
    ] {
        match rule.cut {
            Some(_) => log::info!(
                "{name} says know for about {:.0}% of the questions, and {:.0}% of these should be right",
                100.0 * rule.know,
                100.0 * rule.right
            ),
            None => log::info!("{name} never says know: scores in this store do not tell hits from misses"),
        }
    }
    own.set(made);
    Ok(true)
}

/// `None` when a question finds too little to compare. Leaves out what the
/// store learned: from this very question it may know which documents to bring,
/// and then the answer looks good without its best match, too.
pub fn look_at(
    reader: &Reader<'_>,
    config: &Config,
    way: Way,
    question: &str,
    now: f64,
) -> Result<Option<Look>, StoreError> {
    let answer = answer_to(reader, config, way, question, now)?;
    Ok(answer.map(|(look, _)| look))
}

/// The same with the documents of the answer.
pub(crate) fn answer_to(
    reader: &Reader<'_>,
    config: &Config,
    way: Way,
    question: &str,
    now: f64,
) -> Result<Option<(Look, Vec<String>)>, StoreError> {
    // Only single searches teach something: this one would be merged in.
    let mut config = config.clone();
    config.retrieval.filing_search_enabled = false;
    let config = &config;
    let _plain = reader.without_learning();
    let stages = ["refined", "retrieved"].map(String::from);
    let mut dump = StageDump::new(Some(stages.to_vec()));
    let (matched, delivered) = match way {
        Way::Context => {
            let request = WindowRequest {
                query: question,
                caller_class: "generic",
                ..WindowRequest::default()
            };
            let window = build_window(reader, &request, config, now, Some(&mut dump))?;
            (window.matched, window.gene_ids)
        }
        Way::Packet => {
            let request = PacketRequest {
                query: question,
                rephrasings: &[],
                party: None,
                task: "explain",
                max_genes: 8,
                raw: false,
                max_item_chars: None,
            };
            // Whether files changed does not matter here.
            let cache = MtimeCache::below(Vec::new());
            let packet = build_packet(reader, &request, config, now, &cache, Some(&mut dump));
            let Ok(packet) = packet else { return Ok(None) };
            let delivered = packet.delivery.map(|d| d.delivered_gene_ids);
            (packet.matched, delivered.unwrap_or_default())
        }
    };
    // The answer first, in its order, then what was found and left out.
    let mut ids: Vec<String> = Vec::new();
    let stages = dump.as_json()["stages"].take();
    let refined = stages["refined"].as_array().into_iter().flatten();
    let refined = refined.filter_map(|pair| pair[0].as_str());
    let retrieved = stages["retrieved"].as_array().into_iter().flatten();
    for id in refined.chain(retrieved.filter_map(|id| id.as_str())) {
        if !ids.iter().any(|known| known == id) {
            ids.push(id.to_string());
        }
    }
    let documents = reader.documents(&ids, now)?;
    let Some(seen) = see(reader, config, &matched, documents.values())? else {
        return Ok(None);
    };
    let left = Evidence::without_first(&seen.found);
    let further = Evidence::without_first(&left);
    let mut answer = seen.found;
    answer.retain(|e| delivered.contains(&e.id));
    let look = |found: &[Evidence]| {
        let found = &found[..found.len().min(way.seats())];
        signals(&seen.counts, seen.total, found)
    };
    let Some(target) = look(&answer) else {
        return Ok(None);
    };
    let look = Look {
        target,
        // Nothing is left: as bad as it gets.
        decoy: look(&left).unwrap_or_default(),
        second: look(&further).unwrap_or_default(),
    };
    Ok(Some((look, delivered)))
}
