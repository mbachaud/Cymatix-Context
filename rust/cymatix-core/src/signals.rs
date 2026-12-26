//! What a query asks for: its class, its keywords and its search terms.
//! No model is involved.

use std::borrow::Cow;
use std::collections::{BTreeSet, HashSet};

use indexmap::{IndexMap, IndexSet};
use serde_json::Value;

use crate::paths::path_tokens;
use crate::pytext;

pub type SynonymMap = IndexMap<String, Vec<String>>;

// -- Classifier (`query_classifier.py`) -------------------------------------

#[derive(Debug, Clone, PartialEq)]
pub struct Classified {
    pub cls: &'static str,
    /// At most this many documents.
    pub cap: Option<usize>,
    pub decoder: Option<&'static str>,
    /// Which rules matched.
    pub signals: Vec<String>,
}

pub fn classify(query: &str) -> Classified {
    let text = pytext::char_prefix(query, 2000);
    let lower = pytext::lower(text);

    // The rules run in this order; the first that matches decides.
    let arithmetic = arithmetic_signals(&lower);
    if arithmetic.len() >= 2 {
        return Classified {
            cls: "arithmetic",
            cap: Some(2),
            decoder: Some("minimal"),
            signals: arithmetic,
        };
    }
    if let Some(signals) = factual_signals(&lower) {
        return Classified {
            cls: "factual",
            cap: Some(5),
            decoder: Some("condensed"),
            signals,
        };
    }
    let procedural: Vec<_> = ["how do i", "how to", "steps", "walk me through"]
        .into_iter()
        .filter(|phrase| lower.contains(phrase))
        .map(|phrase| format!("keyword:{phrase}"))
        .collect();
    if !procedural.is_empty() {
        return Classified {
            cls: "procedural",
            cap: Some(6),
            decoder: Some("full"),
            signals: procedural,
        };
    }
    let multi_hop = multi_hop_signals(&lower, text);
    if !multi_hop.is_empty() {
        return Classified {
            cls: "multi_hop",
            cap: Some(8),
            decoder: Some("full"),
            signals: multi_hop,
        };
    }
    Classified {
        cls: "default",
        cap: None,
        decoder: None,
        signals: Vec::new(),
    }
}

/// Two of these make a query arithmetic. (Python's "one operator and one
/// keyword" rule is the same thing.)
fn arithmetic_signals(lower: &str) -> Vec<String> {
    let operators = ["+", "-", "*", "/", "%"]
        .into_iter()
        .filter(|op| lower.contains(op))
        .map(|op| format!("operator:{op}"));
    let keywords = ["calculate", "total", "sum"]
        .into_iter()
        .filter(|word| contains_word(lower, word))
        .chain(
            ["critical path"]
                .into_iter()
                .filter(|phrase| lower.contains(phrase)),
        )
        .map(|word| format!("keyword:{word}"));
    operators.chain(keywords).collect()
}

/// `\bword\b`, for a `word` that starts and ends with a word character.
fn contains_word(text: &str, word: &str) -> bool {
    text.match_indices(word).any(|(at, _)| {
        let before = text[..at].chars().next_back();
        let after = text[at + word.len()..].chars().next();
        !before.is_some_and(pytext::is_word) && !after.is_some_and(pytext::is_word)
    })
}

/// A short question that opens with a question word.
fn factual_signals(lower: &str) -> Option<Vec<String>> {
    let words = pytext::split_ws(lower);
    let first = words.first()?.trim_end_matches(|c| "?.,!:;".contains(c));
    let is_question = ["who", "what", "where", "when", "which"].contains(&first);
    (is_question && words.len() < 15)
        .then(|| vec![format!("wh:{first}"), format!("length:{}", words.len())])
}

fn multi_hop_signals(lower: &str, raw: &str) -> Vec<String> {
    let mut signals: Vec<_> = ["and then", "because", "after that", "compare", " vs "]
        .into_iter()
        .filter(|phrase| lower.contains(phrase))
        .map(|phrase| format!("connective:{}", phrase.trim()))
        .collect();
    let words = pytext::split_ws(raw);
    if words.windows(4).any(is_between_x_and_y) {
        signals.push("connective:between-x-and-y".into());
    }
    if words.len() > 25 {
        signals.push(format!("length:{}", words.len()));
    }
    signals
}

/// `\bbetween\s+\S+\s+and\s+\S+`, ignoring case, over four words in a row.
fn is_between_x_and_y(words: &[&str]) -> bool {
    let Some(at) = words[0].len().checked_sub("between".len()) else {
        return false;
    };
    let ends_in_between = words[0]
        .get(at..)
        .is_some_and(|end| end.eq_ignore_ascii_case("between"));
    ends_in_between
        && !words[0][..at]
            .chars()
            .next_back()
            .is_some_and(pytext::is_word)
        && words[2].eq_ignore_ascii_case("and")
}

/// The decoder prompt for a query class and a kind of calling model.
/// `None` keeps the configured one.
pub fn decoder_mode(class: &str, caller_class: &str) -> Option<&'static str> {
    if caller_class == "small_moe" {
        return Some(match class {
            "arithmetic" | "factual" => "answer_slate_only",
            _ => "condensed_with_slate",
        });
    }
    match class {
        "arithmetic" => Some("minimal"),
        "factual" => Some("condensed"),
        "procedural" | "multi_hop" => Some("full"),
        _ => None,
    }
}

// -- Keywords (`accel.py`) --------------------------------------------------

#[rustfmt::skip]
const STOP_WORDS: &[&str] = &[
    "the", "a", "an", "is", "are", "was", "were", "be", "been",
    "have", "has", "had", "do", "does", "did", "will", "would",
    "could", "should", "may", "might", "can", "shall", "to",
    "of", "in", "for", "on", "with", "at", "by", "from", "as",
    "into", "about", "like", "after", "before", "between",
    "and", "or", "but", "not", "no", "if", "then", "than",
    "what", "which", "who", "whom", "this", "that", "these",
    "how", "when", "where", "why", "all", "each", "every",
    "it", "its", "i", "me", "my", "we", "our", "you", "your",
    "he", "she", "they", "them", "his", "her", "their",
    "so", "just", "also", "very", "too", "more", "most",
    "some", "any", "other", "up", "out", "over", "only",
];

/// Adds the plain year after a fiscal year: filings print `2018` where people
/// ask for `FY2018`, `FY'18` or `FY18`. What was asked stays, as other
/// documents print that. Only in capitals: `fy2018` may be a name in code.
pub fn with_fiscal_years(query: &str) -> Cow<'_, str> {
    let mut out = String::new();
    let mut copied = 0;
    for (at, _) in query.match_indices("FY") {
        if query[..at].chars().next_back().is_some_and(pytext::is_word) {
            continue;
        }
        let rest = &query[at + 2..];
        let year = rest.strip_prefix(char::is_whitespace).unwrap_or(rest);
        let spaced = year.len() < rest.len();
        let year = year.strip_prefix(['\'', '\u{2019}']).unwrap_or(year);
        let digits = year.bytes().take_while(u8::is_ascii_digit).count();
        let century = match digits {
            // `FY 2018` has the plain year already.
            4 if !spaced => "",
            2 => "20",
            _ => continue,
        };
        let end = query.len() - year.len() + digits;
        out.push_str(&query[copied..end]);
        out.push(' ');
        out.push_str(century);
        out.push_str(&year[..digits]);
        copied = end;
    }
    if copied == 0 {
        return Cow::Borrowed(query);
    }
    out.push_str(&query[copied..]);
    Cow::Owned(out)
}

/// `accel.extract_query_signals`: the first five keywords as domains, and
/// every longer keyword, with its parts and singular or plural, as entities.
pub fn extract(query: &str) -> (Vec<String>, Vec<String>) {
    let lower = pytext::lower(query);
    let keywords: Vec<&str> = lower
        .split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit() || "_/-".contains(c)))
        .filter(|word| word.len() > 2 && !STOP_WORDS.contains(word))
        .collect();
    let entities = with_variants(&keywords)
        .into_iter()
        .filter(|word| word.len() >= 4)
        .collect();
    let domains = keywords.iter().take(5).map(|w| w.to_string()).collect();
    (domains, entities)
}

/// As [`extract`], for `/context/packet`: a query without any keyword is
/// searched for as a whole.
pub fn extract_for_packet(query: &str) -> (Vec<String>, Vec<String>) {
    let (mut domains, entities) = extract(query);
    if domains.is_empty() && entities.is_empty() {
        let whole = pytext::lower(pytext::strip(query));
        if pytext::char_len(&whole) > 2 {
            domains.push(whole);
        }
    }
    (domains, entities)
}

/// `accel.expand_query_terms`, for words that are ASCII already.
fn with_variants(words: &[&str]) -> IndexSet<String> {
    let mut out = IndexSet::new();
    let mut add = |word: &str| {
        if word.len() > 2 && !STOP_WORDS.contains(&word) {
            out.insert(word.to_string());
        }
    };
    for word in words {
        let parts = word
            .split(|c| "_-/".contains(c))
            .filter(|part| !part.is_empty());
        let candidates: Vec<&str> = std::iter::once(*word).chain(parts).collect();
        candidates.iter().for_each(|c| add(c));
        candidates
            .iter()
            .filter_map(|c| other_number(c))
            .for_each(|c| add(&c));
    }
    out
}

/// The plural of a singular, or the singular of a plural.
fn other_number(word: &str) -> Option<String> {
    if word.len() <= 3 {
        return None;
    }
    if let (Some(stem), true) = (word.strip_suffix("ies"), word.len() > 4) {
        return Some(format!("{stem}y"));
    }
    match word.strip_suffix('s') {
        Some(stem) if !word.ends_with("ss") && !word.ends_with("us") => Some(stem.to_string()),
        _ => Some(format!("{word}s")),
    }
}

/// Adds words from the caller's open project and files, sorted. A hint of the
/// wrong shape is ignored as a whole.
pub fn with_session_context(mut entities: Vec<String>, hint: Option<&Value>) -> Vec<String> {
    let known: HashSet<String> = entities.iter().map(|e| pytext::lower(e)).collect();
    let words = hint.and_then(hint_words).unwrap_or_default();
    entities.extend(words.into_iter().filter(|w| !known.contains(w)));
    entities
}

fn hint_words(hint: &Value) -> Option<BTreeSet<String>> {
    let hint = hint.as_object()?;
    let mut words = BTreeSet::new();
    if let Some(project) = hint.get("active_project").filter(|p| is_true(p)) {
        words.append(&mut path_tokens(&py_str(project)));
    }
    for key in ["active_files", "active_projects"] {
        let Some(paths) = hint.get(key).filter(|p| is_true(p)) else {
            continue;
        };
        match paths {
            Value::Array(paths) => {
                for path in paths {
                    words.append(&mut path_tokens(&py_str(path)));
                }
            }
            // Python walks a mapping by key, and a string by character:
            // single characters never count.
            Value::Object(paths) => {
                for path in paths.keys() {
                    words.append(&mut path_tokens(path));
                }
            }
            Value::String(_) => {}
            _ => return None,
        }
    }
    Some(words)
}

/// `bool(value)`
pub fn is_true(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(fields) => !fields.is_empty(),
    }
}

/// `int(value)`; `None` where Python raises. Beyond 64 bits it stays at the
/// end of the range, and every caller has a smaller limit.
pub fn py_int(value: &Value) -> Option<i64> {
    match value {
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|x| x as i64)),
        Value::String(s) => pytext::parse_int(s),
        _ => None,
    }
}

/// `str(value)`. Close enough for lists and mappings, of which only the words
/// are used.
pub fn py_str(value: &Value) -> String {
    match value {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::String(s) => s.clone(),
        Value::Number(n) => match n.as_f64() {
            Some(x) if n.is_f64() => pytext::repr_f64(x),
            _ => n.to_string(),
        },
        Value::Array(items) => {
            let items: Vec<_> = items.iter().map(py_repr).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Object(fields) => {
            let fields: Vec<_> = fields
                .iter()
                .map(|(k, v)| format!("'{k}': {}", py_repr(v)))
                .collect();
            format!("{{{}}}", fields.join(", "))
        }
    }
}

fn py_repr(value: &Value) -> String {
    match value {
        Value::String(s) => format!("'{s}'"),
        other => py_str(other),
    }
}

/// `KnowledgeStore._expand_terms`: lower case, with synonyms, sorted.
pub fn expand_terms(terms: &[String], synonyms: &SynonymMap) -> Vec<String> {
    let mut out = BTreeSet::new();
    for term in terms {
        let term = pytext::lower(term);
        out.extend(synonyms.get(&term).into_iter().flatten().cloned());
        out.insert(term);
    }
    out.into_iter().collect()
}

// -- Full-text terms (`query_title.py`) -------------------------------------

#[rustfmt::skip]
const SEARCH_STOP_WORDS: &[&str] = &[
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was",
    "were", "not", "but", "can", "all", "one", "has", "had", "you", "your",
    "they", "their", "will", "would", "could", "should", "about", "into",
    "than", "then", "them", "these", "those", "which", "when", "where", "what",
    "who", "how", "why", "also", "been", "being", "some", "such", "only", "more",
    "does", "did", "any", "its", "out", "our", "his", "her", "she", "him",
];

const MIN_TITLE_TERMS: usize = 3;
const MAX_TITLE_TERMS: usize = 16;
const MAX_TITLE_WORDS: usize = 20;
const SPEAKING: &[&str] = &["i", "we", "you", "please", "hi", "hello"];

/// Distinct words of three or more ASCII letters, digits or underscores.
fn plain_words(text: &str) -> IndexSet<String> {
    text.split(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
        .filter(|word| word.len() >= 3)
        .map(str::to_ascii_lowercase)
        .collect()
}

/// The words full-text search looks for in a raw query.
pub fn search_terms(text: &str) -> Vec<String> {
    plain_words(text)
        .into_iter()
        .filter(|word| !SEARCH_STOP_WORDS.contains(&word.as_str()))
        .collect()
}

/// The full-text terms of a request. `/context/packet` has no query text; it
/// and a query without plain words search for the expanded terms.
pub fn fts_terms(text: Option<&str>, query_terms: &[String]) -> Vec<String> {
    let terms = search_terms(text.unwrap_or_default());
    if !terms.is_empty() {
        return terms;
    }
    let unique: IndexSet<_> = query_terms
        .iter()
        .filter(|term| pytext::char_len(term) > 2)
        .cloned()
        .collect();
    unique.into_iter().collect()
}

/// False for a paragraph and for a sentence spoken to the reader, as prompts
/// open with. A spoken line must also end in a full stop: "I keep getting
/// TypeError" is an issue title.
fn reads_like_a_title(line: &str) -> bool {
    let words = pytext::split_ws(line);
    let (Some(first), Some(last)) = (words.first(), words.last()) else {
        return false;
    };
    let first = pytext::lower(first);
    let opener = pytext::strip_chars(&first, ",!")
        .split(['\'', '\u{2019}'])
        .next()
        .unwrap_or_default();
    words.len() <= MAX_TITLE_WORDS && !(SPEAKING.contains(&opener) && last.ends_with('.'))
}

/// The terms in the first line of a long query with several lines, such as a
/// bug report; empty for any other query.
pub fn title_terms(text: &str, terms: &[String], min_terms: i64) -> Vec<String> {
    let mut lines = pytext::splitlines(text)
        .into_iter()
        .filter(|line| !pytext::strip(line).is_empty());
    let (Some(first), Some(_)) = (lines.next(), lines.next()) else {
        return Vec::new();
    };
    if (terms.len() as i64) < min_terms || !reads_like_a_title(first) {
        return Vec::new();
    }
    let allowed: HashSet<&String> = terms.iter().collect();
    let title: Vec<_> = plain_words(first)
        .into_iter()
        .filter(|word| allowed.contains(word))
        .take(MAX_TITLE_TERMS)
        .collect();
    if title.len() < MIN_TITLE_TERMS || terms.len() < 2 * title.len() {
        return Vec::new();
    }
    title
}
