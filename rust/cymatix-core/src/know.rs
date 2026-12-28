//! Whether an answer can be trusted (`scoring/know_decision.py`,
//! `scoring/know_calibration.py`, `retrieval/freshness.py`). Every answer
//! gets exactly one of a know and a miss.

use std::collections::{BTreeSet, HashMap};
use std::path::{Component, Path, PathBuf};
use std::sync::{LazyLock, Mutex, PoisonError};

use indexmap::IndexMap;
use regex::Regex;
use rusqlite::params_from_iter;
use rusqlite::types::Value as Sql;
use serde::Serialize;
use toml::value::Datetime;

use crate::config::{Config, Know};
use crate::document::Document;
use crate::files::{is_network_path, seconds};
use crate::health::source_coverage;
use crate::know_own::{known, Way};
use crate::metrics;
use crate::paths::{file_tokens, path_tokens};
use crate::pytext;
use crate::signals;
use crate::store::{Reader, StoreError};
use crate::tiers::party_scope;
use crate::window::Window;

// -- Verdicts ---------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Serialize)]
#[serde(untagged)]
pub enum Verdict {
    Know(KnowBlock),
    Miss(MissBlock),
}

/// The answer is in the documents. Fields are in the order Python sends them.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct KnowBlock {
    pub found: bool,
    pub confidence: f64,
    pub top_score: f64,
    pub score_gap: f64,
    /// Always false: the dense search it compared with is gone.
    pub lexical_dense_agree: bool,
    /// A word of the question that names the first document's file or folder.
    pub gene_id_match: Option<String>,
    pub coordinate_confidence: f64,
    /// The first document is fresh, but one below it is not.
    pub soft_stale: bool,
    /// What it rests on. Nothing is said about numbers in the settings.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub basis: Option<Basis>,
}

/// What a know rests on, when the store rates its own answers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Basis {
    /// The store alone vouches for it. That can be wrong for a whole store.
    Estimated,
    /// People marked enough answers like it.
    Checked,
}

/// How sure the store is of an answer, and why.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Known {
    pub confidence: f64,
    pub basis: Basis,
}

/// The answer is not in the documents, or they cannot be trusted.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MissBlock {
    pub miss: bool,
    /// `abstain`, `denatured`, `no_promoter_match`, `sparse`, `superseded`,
    /// `stale` or `unverified`
    pub reason: &'static str,
    pub top_score: f64,
    pub ratio: f64,
    /// Other tools to try, best first.
    pub escalate_to: Vec<&'static str>,
    /// Sources to read again, for the last three reasons.
    pub refresh_targets: Vec<String>,
    /// False when nothing could rate the match or check its source: then the
    /// agent may answer what the documents state.
    pub do_not_answer_from_genome: bool,
}

/// How far the best score is ahead of the next.
#[derive(Debug, Clone, Copy, Default)]
pub struct ScoreGap {
    pub top: f64,
    pub gap: f64,
    pub ratio: f64,
}

impl ScoreGap {
    pub fn of(scores: &IndexMap<String, f64>) -> Self {
        let mut sorted: Vec<f64> = scores.values().copied().collect();
        sorted.sort_by(|a, b| b.total_cmp(a));
        match sorted[..] {
            [] => Self::default(),
            [top, second, ..] => Self {
                top,
                gap: top - second,
                ratio: if second > 0.0 { top / second } else { top },
            },
            [top] => Self {
                top,
                gap: top,
                ratio: top,
            },
        }
    }
}

pub struct KnowInput<'a> {
    pub query: &'a str,
    /// The health status of the answer.
    pub status: &'a str,
    /// How many documents it has.
    pub delivered: usize,
    pub scores: ScoreGap,
    /// See [`coordinate_confidence`]; `None` without documents.
    pub coordinate: Option<f64>,
    pub freshness_min: Option<f64>,
    /// About the first document: its source, whether that changed, and the
    /// source of a document that replaces it.
    pub top_source: Option<&'a str>,
    pub freshness: Freshness,
    pub successor: Option<String>,
}

/// The verdict, which also counts it.
pub fn decide(input: &KnowInput<'_>, calibration: &Know) -> Verdict {
    decide_with(input, calibration, None)
}

/// The same when the store may have rated the match itself: `known` is how
/// sure it is then ([`crate::know_own`]).
pub fn decide_with(input: &KnowInput<'_>, calibration: &Know, known: Option<Known>) -> Verdict {
    let verdict = judge(input, calibration, known);
    let (outcome, reason) = match &verdict {
        Verdict::Know(know) => {
            metrics::measure("cymatix_know_confidence", know.confidence, &[]);
            ("know", "none")
        }
        Verdict::Miss(miss) if miss.reason == "abstain" => ("abstain", miss.reason),
        Verdict::Miss(miss) => ("miss", miss.reason),
    };
    let labels = [("outcome", outcome), ("reason", reason)];
    metrics::count("cymatix_know_decision_total", 1, &labels);
    verdict
}

fn judge(input: &KnowInput<'_>, calibration: &Know, known: Option<Known>) -> Verdict {
    let rated = !calibration.is_shipped();
    let miss = |reason, escalate_to, refresh_targets| {
        // Nothing was found wrong with the documents: their source is gone,
        // or only the shipped calibration, which rates nothing, was there.
        let allowed = reason == "unverified" || (reason == "sparse" && !rated);
        Verdict::Miss(MissBlock {
            miss: true,
            reason,
            top_score: input.scores.top,
            ratio: input.scores.ratio,
            escalate_to,
            refresh_targets,
            do_not_answer_from_genome: !allowed,
        })
    };
    let escalate = |reason| miss(reason, escalation(input.query, reason), Vec::new());
    match input.status {
        "abstain" => return escalate("abstain"),
        "denatured" => return escalate("denatured"),
        _ if input.delivered == 0 => return escalate("no_promoter_match"),
        _ => {}
    }
    if let Some(successor) = input.successor.as_deref().filter(|s| !s.is_empty()) {
        if Some(successor) != input.top_source {
            return miss("superseded", Vec::new(), vec![successor.to_string()]);
        }
    }
    let source = input.top_source.filter(|s| !s.is_empty());
    let gone = source.filter(|_| input.freshness == Freshness::Missing);
    if let Some(source) = source.filter(|_| input.freshness == Freshness::Stale) {
        return miss("stale", Vec::new(), vec![source.to_string()]);
    }
    let unverified = |source: &str| miss("unverified", Vec::new(), vec![source.to_string()]);
    if let Some(source) = gone.filter(|_| !rated) {
        return unverified(source);
    }
    let confidence = known.map_or_else(|| confidence(input, calibration), |k| k.confidence);
    // Where marks are required, no number in the settings replaces them.
    let is_known = confidence >= calibration.emit_floor && !calibration.require_marks;
    if known.is_none() && !is_known {
        return escalate("sparse");
    }
    if let Some(source) = gone {
        return unverified(source);
    }
    Verdict::Know(KnowBlock {
        found: true,
        confidence,
        top_score: input.scores.top,
        score_gap: input.scores.gap,
        lexical_dense_agree: false,
        gene_id_match: matching_name(input.query, input.top_source),
        coordinate_confidence: input.coordinate.map_or(0.0, unit),
        soft_stale: input.freshness_min.is_some_and(|f| f < 0.5),
        basis: known.map(|known| known.basis),
    })
}

/// `max(0.0, min(1.0, x))`
fn unit(x: f64) -> f64 {
    x.clamp(0.0, 1.0)
}

/// `compute_confidence`: a logistic over how the scores and sources look.
fn confidence(input: &KnowInput<'_>, calibration: &Know) -> f64 {
    let positive = |x: f64, default: f64| if x > 0.0 { x } else { default };
    let s_ref = positive(calibration.s_ref, 1.0);
    let g_ref = positive(calibration.g_ref, 0.5);
    let values = [
        ("top_score", Some((input.scores.top / s_ref).tanh())),
        ("score_gap", Some((input.scores.gap / g_ref).tanh())),
        // Nothing can produce this one any more.
        ("lexical_dense_agree", None),
        ("coordinate_confidence", input.coordinate.map(unit)),
        ("freshness_min", input.freshness_min.map(unit)),
    ];
    let mut z = calibration.betas[0];
    for (i, (name, value)) in values.into_iter().enumerate() {
        // An input the calibration never saw counts as unknown.
        let fitted = calibration.fitted_inputs.as_ref();
        let usable = fitted.is_none_or(|names| names.iter().any(|n| n == name));
        let unknown = calibration.neutral.as_ref().map_or(0.0, |n| n[i]);
        z += calibration.betas[i + 1] * value.filter(|_| usable).unwrap_or(unknown);
    }
    if z >= 0.0 {
        1.0 / (1.0 + (-z).exp())
    } else {
        z.exp() / (1.0 + z.exp())
    }
}

/// Which tools to try instead, best first.
fn escalation(query: &str, reason: &str) -> Vec<&'static str> {
    if is_code(query) {
        return vec!["grep", "rag"];
    }
    let (_, entities) = signals::extract(query);
    match reason {
        "no_promoter_match" if !entities.is_empty() => vec!["rag", "web"],
        "denatured" => vec!["grep", "ask_human"],
        "abstain" if pytext::split_ws(query).len() <= 3 => vec!["ask_human", "rag"],
        _ => vec!["rag"],
    }
}

/// Whether a query holds a dotted name, a keyword or a source file name.
pub fn is_code(query: &str) -> bool {
    static DOTTED: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_]").expect("valid"));
    static KEYWORD: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?i)(?:^| )(?:def|class|import|function|fn|let|var|const) ").expect("valid")
    });
    static FILE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"(?i)\b\w[\w\-]*\.(?:py|ts|tsx|js|jsx|go|rs|md|toml|yaml|yml|json|sql|sh|c|cpp|h|hpp|java|rb|php|lua|kt|swift|cs|fs|m|r|jl|nim|zig|dart)\b",
        )
        .expect("valid")
    });
    if DOTTED.is_match(query) {
        return true;
    }
    // Python and this regex engine differ on some letters and spaces.
    let plain: String = query
        .chars()
        .map(|c| match c {
            'ı' | 'İ' => 'i',
            'ſ' => 's',
            '\u{212a}' => 'k',
            c if pytext::is_space(c) => ' ',
            c if c.is_ascii() => c,
            c if pytext::is_word(c) => 'é',
            _ => '~',
        })
        .collect();
    KEYWORD.is_match(&plain) || FILE.is_match(&plain)
}

/// The keywords of a query, for comparing with names in paths.
fn query_words(query: &str) -> Vec<String> {
    let (domains, entities) = signals::extract(query);
    let words: BTreeSet<String> = domains.into_iter().chain(entities).collect();
    words.into_iter().collect()
}

/// The longest word of the query that is part of the file name, or else of
/// the path. A wrong match would mislead, so short and common folder names do
/// not count.
fn matching_name(query: &str, source: Option<&str>) -> Option<String> {
    const COMMON: [&str; 7] = ["src", "lib", "app", "bin", "var", "tmp", "out"];
    let source = source.filter(|s| !s.is_empty())?;
    let mut words = query_words(query);
    // Equally long words stay in alphabetical order.
    words.sort_by_key(|w| std::cmp::Reverse(w.len()));
    let (file, path) = (file_tokens(source), path_tokens(source));
    let in_file = words.iter().find(|w| file.contains(*w));
    let in_path = || {
        let telling = |w: &&String| w.len() >= 4 && !COMMON.contains(&w.as_str());
        words.iter().filter(telling).find(|w| path.contains(*w))
    };
    in_file.or_else(in_path).cloned()
}

/// The share of documents whose path, and whose file name, holds a word of
/// the query.
pub fn coordinate_signals(query: &str, documents: &[&Document]) -> (f64, f64) {
    source_coverage(&query_words(query), documents)
}

/// Both shares as one number. The file name counts for more: the right folder
/// with the wrong file is the common silent miss.
pub fn coordinate_confidence((folder, file): (f64, f64)) -> f64 {
    0.4 * folder + 0.6 * file
}

/// The verdict for a `/context` answer to this party.
pub fn decide_for_window(
    reader: &Reader<'_>,
    window: &Window,
    query: &str,
    party: Option<&str>,
    config: &Config,
    now: f64,
    cache: &MtimeCache,
) -> Verdict {
    let documents: Vec<&Document> = window.documents.iter().collect();
    let first = documents.first();
    let freshness = first.map_or(Freshness::Unknown, |d| revalidate(d, now, cache));
    let demoted = match freshness {
        Freshness::Fresh => None,
        Freshness::Stale => Some("stale"),
        Freshness::Missing => Some("missing"),
        Freshness::Unknown => Some("unknown"),
    };
    let successor = first.and_then(|d| successor(reader, &d.gene_id, party));
    let replaced = successor.is_some().then_some("superseded");
    for status in demoted
        .filter(|_| first.is_some())
        .into_iter()
        .chain(replaced)
    {
        let labels = [("status", status)];
        metrics::count("cymatix_freshness_demotion_total", 1, &labels);
    }
    let elsewhere = config.context.freshness_basis == "source";
    let input = KnowInput {
        query,
        status: window.health.status,
        delivered: window.health.genes_expressed,
        scores: ScoreGap::of(&window.scores),
        coordinate: first
            .is_some()
            .then(|| coordinate_confidence(coordinate_signals(query, &documents))),
        freshness_min: window.health.freshness_min,
        top_source: first.and_then(|d| d.source_id.as_deref()),
        // A store from another machine: its files were never here.
        freshness: match freshness {
            Freshness::Missing if elsewhere => Freshness::Unknown,
            freshness => freshness,
        },
        successor,
    };
    let known = known(reader, config, Way::Context, &window.matched, &documents);
    decide_with(&input, &config.know, known)
}

// -- Freshness --------------------------------------------------------------

/// How a document's source file compares with when it was last checked.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Freshness {
    Fresh,
    Stale,
    Missing,
    /// Not a file, never checked, or the disk gave an error.
    Unknown,
}

/// When source files were changed, kept for a minute each. `None` stands for
/// a file that is not there.
#[derive(Default)]
pub struct MtimeCache {
    kept: Mutex<HashMap<String, (Option<f64>, f64)>>,
    /// Files anywhere else count as missing, without a look.
    only_below: Option<Vec<PathBuf>>,
}

impl MtimeCache {
    /// For callers who must not find out which files there are.
    pub fn below(folders: Vec<PathBuf>) -> Self {
        Self {
            only_below: Some(folders),
            ..Self::default()
        }
    }

    fn may_look_at(&self, path: &str) -> bool {
        let path = Path::new(path);
        let is_direct = !path.components().any(|part| part == Component::ParentDir);
        self.only_below.as_ref().is_none_or(|folders| {
            is_direct && folders.iter().any(|folder| path.starts_with(folder))
        })
    }

    pub fn clear(&self) {
        let mut kept = self.kept.lock().unwrap_or_else(PoisonError::into_inner);
        kept.clear();
    }

    const SECONDS: f64 = 60.0;
    const MOST: usize = 4096;

    /// Fails when the disk does.
    fn modified(&self, path: &str, now: f64) -> std::io::Result<Option<f64>> {
        if !self.may_look_at(path) {
            return Ok(None);
        }
        let lock = || self.kept.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some((modified, at)) = lock().get(path) {
            if now - at < Self::SECONDS {
                return Ok(*modified);
            }
        }
        let modified = match std::fs::metadata(path) {
            Ok(file) => Some(seconds(file.modified()?)),
            Err(e) if is_missing(&e) => None,
            Err(e) => return Err(e),
        };
        let mut kept = lock();
        if kept.len() >= Self::MOST {
            kept.retain(|_, (_, at)| now - *at < Self::SECONDS);
            if kept.len() >= Self::MOST {
                kept.clear();
            }
        }
        kept.insert(path.to_string(), (modified, now));
        Ok(modified)
    }
}

/// What Python raises `FileNotFoundError` for. On Windows that is also a path
/// that is too long or malformed.
fn is_missing(e: &std::io::Error) -> bool {
    const BAD_PATHNAME: i32 = 161;
    const FILENAME_EXCED_RANGE: i32 = 206;
    let windows = [Some(BAD_PATHNAME), Some(FILENAME_EXCED_RANGE)];
    e.kind() == std::io::ErrorKind::NotFound
        || (cfg!(windows) && windows.contains(&e.raw_os_error()))
}

/// `revalidate_source`
pub fn revalidate(document: &Document, now: f64, cache: &MtimeCache) -> Freshness {
    let source = document.source_id.as_deref().unwrap_or_default();
    revalidate_source(source, document.last_verified_at, now, cache)
}

/// As [`revalidate`], for a path.
pub fn revalidate_source(
    source: &str,
    last_verified_at: Option<f64>,
    now: f64,
    cache: &MtimeCache,
) -> Freshness {
    let is_url = pytext::char_prefix(source, 32).contains("://");
    if source.is_empty() || is_url || is_network_path(source) {
        return Freshness::Unknown;
    }
    match (cache.modified(source, now), last_verified_at) {
        (Err(e), _) => {
            log::warn!("could not check a source file for changes: {e}");
            Freshness::Unknown
        }
        (Ok(None), _) => Freshness::Missing,
        (Ok(Some(_)), None) => Freshness::Unknown,
        (Ok(Some(modified)), Some(verified)) if modified <= verified => Freshness::Fresh,
        _ => Freshness::Stale,
    }
}

/// The source of a document that says it replaces this one, if this party may
/// find that document.
fn successor(reader: &Reader<'_>, id: &str, party: Option<&str>) -> Option<String> {
    if !reader.features().has_gene_column("supersedes") {
        return None;
    }
    let find = || -> Result<Option<String>, StoreError> {
        let party = party_scope(reader, party)?;
        // The filter is in the query, so a hidden one does not mask another.
        let sql = format!(
            "SELECT g.gene_id, g.source_id FROM genes g WHERE g.supersedes = ?{}{}",
            party.clause(),
            if reader.is_limited() { "" } else { " LIMIT 1" }
        );
        let params = std::iter::once(Sql::Text(id.to_string())).chain(party.params());
        let mut find = reader.connection().prepare_cached(&sql)?;
        let found = find.query_map(params_from_iter(params), |row| {
            Ok((row.get(0)?, row.get(1)?))
        })?;
        let mut found: Vec<(String, Option<String>)> = found.collect::<Result<_, _>>()?;
        reader.keep_visible(&mut found, |(id, _)| id)?;
        Ok(found.into_iter().next().and_then(|(_, source)| source))
    };
    find().unwrap_or_else(|e| {
        log::warn!("could not look for a newer document: {e}");
        None
    })
}

// -- Calibration ------------------------------------------------------------

/// Whole days since an ISO 8601 date; `None` when it is missing or no date.
pub fn calibration_age_days(calibrated_at: Option<&str>, now: f64) -> Option<i64> {
    let at: Datetime = pytext::strip(calibrated_at?).parse().ok()?;
    let date = at.date?;
    let (hour, minute, second) = at.time.map_or((0, 0, 0.0), |t| {
        let second = f64::from(t.second.unwrap_or(0));
        let part = f64::from(t.nanosecond.unwrap_or(0)) / 1e9;
        (i64::from(t.hour), i64::from(t.minute), second + part)
    });
    let ahead = match at.offset {
        Some(toml::value::Offset::Custom { minutes }) => i64::from(minutes),
        _ => 0, // UTC, also when it does not say
    };
    let days = days_since_1970(date.year.into(), date.month.into(), date.day.into());
    let seconds = (days * 86_400 + hour * 3600 + (minute - ahead) * 60) as f64 + second;
    Some(((now - seconds).max(0.0) / 86_400.0) as i64)
}

/// In the Gregorian calendar, with years that start in March.
fn days_since_1970(year: i64, month: i64, day: i64) -> i64 {
    let (year, month) = if month > 2 {
        (year, month - 3)
    } else {
        (year - 1, month + 9)
    };
    let leap_days = year.div_euclid(4) - year.div_euclid(100) + year.div_euclid(400);
    365 * year + leap_days + (153 * month + 2) / 5 + day - 1 - 719_468
}

/// What to tell an agent about the calibration behind the verdicts.
pub fn calibration_warnings(calibration: &Know, age: Option<i64>) -> Vec<&'static str> {
    let mut out = Vec::new();
    if is_calibration_stale(calibration, age) {
        out.push("calibration_stale");
    }
    // Fitted on other inputs than this server has.
    if let Some(fitted) = &calibration.fitted_inputs {
        let live = [
            "top_score",
            "score_gap",
            "coordinate_confidence",
            "freshness_min",
        ];
        let same = live.iter().all(|name| fitted.iter().any(|f| f == name))
            && fitted.iter().all(|f| live.contains(&f.as_str()));
        if !same {
            out.push("calibration_profile_mismatch");
        }
    }
    out
}

pub fn is_calibration_stale(calibration: &Know, age: Option<i64>) -> bool {
    age.is_some_and(|days| days > calibration.stale_after_days)
}
