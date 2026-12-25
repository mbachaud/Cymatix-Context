//! Sentences, names and noun phrases by word lists and rules alone, no model
//! (`tagger_rules.py`).

use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

use indexmap::IndexMap;
use serde::Deserialize;

use crate::pytext::{is_space, is_word, lower, strip};

/// Python's word lists, exported by `scripts/parity/tagger_vectors.py`.
#[derive(Deserialize)]
pub(super) struct Words {
    abbreviations: HashSet<String>,
    /// Capitalised words that name nothing on their own.
    not_entity: HashSet<String>,
    /// Lower-case words allowed inside a name ("Bank of America").
    connectors: HashSet<String>,
    determiners: HashSet<String>,
    /// Words no noun phrase contains.
    chunk_break: HashSet<String>,
    /// Words that are capitalised only because they start a sentence.
    openers: HashSet<String>,
    org_suffixes: HashSet<String>,
    pub(super) topics: HashSet<String>,
    /// Words before `=` that name no setting.
    pub(super) skipped_keys: HashSet<String>,
    pub(super) type_names: HashSet<String>,
    pub(super) mail_headers: HashSet<String>,
    pub(super) stop_words: HashSet<String>,
    /// Label to names.
    entities: IndexMap<String, Vec<String>>,
}

pub(super) static WORDS: LazyLock<Words> =
    LazyLock::new(|| serde_json::from_str(include_str!("words.json")).expect("valid words.json"));

/// Words the operator adds.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct ExtraWords {
    /// `(label, name)`
    pub entities: Vec<(String, String)>,
    /// Lower-case topics.
    pub terms: Vec<String>,
}

impl ExtraWords {
    /// From `CYMATIX_TAGGER_EXTRA_ENTITIES` ("PRODUCT:AcmeApp,ORG:AcmeCorp")
    /// and `CYMATIX_TAGGER_EXTRA_TERMS` ("acmeapp,acmecorp").
    pub fn from_env(env: &dyn Fn(&str) -> Option<String>) -> ExtraWords {
        let mut extra = ExtraWords::default();
        let pairs = env("CYMATIX_TAGGER_EXTRA_ENTITIES").unwrap_or_default();
        for pair in pairs.split(',').map(strip).filter(|p| !p.is_empty()) {
            match pair.split_once(':').map(|(l, n)| (strip(l), strip(n))) {
                Some((label, name)) if !label.is_empty() && !name.is_empty() => extra
                    .entities
                    .push((label.to_uppercase(), name.to_string())),
                _ => log::warn!(
                    "skipping malformed CYMATIX_TAGGER_EXTRA_ENTITIES entry {pair:?} (expected 'Label:Text')"
                ),
            }
        }
        let terms = env("CYMATIX_TAGGER_EXTRA_TERMS").unwrap_or_default();
        extra.terms = terms
            .split(',')
            .map(|term| lower(strip(term)))
            .filter(|term| !term.is_empty())
            .collect();
        extra
    }
}

/// Positions are bytes; Python's are characters. They are only compared with
/// each other.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Sentence<'t> {
    pub text: &'t str,
    pub start: usize,
}

impl Sentence<'_> {
    pub fn end(&self) -> usize {
        self.start + self.text.len()
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Entity<'t> {
    /// Its words, one space between them.
    pub text: String,
    /// "PERSON", "ORG", "PRODUCT", or whatever label the operator gave.
    pub label: &'t str,
    pub start: usize,
    pub end: usize,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Phrase<'t> {
    pub text: &'t str,
    /// Its last word.
    pub root: &'t str,
}

#[derive(Debug, Default, PartialEq)]
pub struct Reading<'t> {
    pub sentences: Vec<Sentence<'t>>,
    pub entities: Vec<Entity<'t>>,
    pub phrases: Vec<Phrase<'t>>,
}

/// The rules, with the known names ready to look up.
pub struct Rules {
    /// First byte to `(name, label)`, longest name first.
    names: HashMap<u8, Vec<(String, String)>>,
}

impl Rules {
    pub fn new(extra: &ExtraWords) -> Rules {
        let mut by_label = WORDS.entities.clone();
        for (label, name) in &extra.entities {
            by_label
                .entry(label.clone())
                .or_default()
                .push(name.clone());
        }
        // The first label a name appears under counts.
        let mut labels: IndexMap<String, String> = IndexMap::new();
        for (label, names) in by_label {
            for name in names {
                let small = lower(&name);
                for spelling in [name, small] {
                    labels.entry(spelling).or_insert_with(|| label.clone());
                }
            }
        }
        let mut names: HashMap<u8, Vec<(String, String)>> = HashMap::new();
        for (name, label) in labels {
            let first = name.as_bytes()[0];
            names.entry(first).or_default().push((name, label));
        }
        for list in names.values_mut() {
            list.sort_by_key(|(name, _)| std::cmp::Reverse(name.len()));
        }
        Rules { names }
    }

    pub fn read<'t>(&'t self, text: &'t str) -> Reading<'t> {
        let sentences = sentences(text);
        let tokens: Vec<Vec<Token>> = sentences.iter().map(tokens).collect();
        let entities = with_known_names(entities(text, &tokens), self.known_names(text));
        let phrases = tokens.iter().flat_map(|t| phrases(text, t)).collect();
        Reading {
            sentences,
            entities,
            phrases,
        }
    }

    /// Known names standing on their own, left to right.
    fn known_names<'t>(&'t self, text: &'t str) -> Vec<Entity<'t>> {
        let bytes = text.as_bytes();
        let mut found = Vec::new();
        let mut at = 0;
        while at < bytes.len() {
            let inside_word = at > 0 && bytes[at - 1].is_ascii_alphanumeric();
            let hit = (!inside_word)
                .then(|| self.names.get(&bytes[at]))
                .flatten()
                .and_then(|names| {
                    names.iter().find(|(name, _)| {
                        let end = at + name.len();
                        bytes[at..].starts_with(name.as_bytes())
                            && !bytes.get(end).is_some_and(u8::is_ascii_alphanumeric)
                    })
                });
            let Some((name, label)) = hit else {
                at += 1;
                continue;
            };
            let end = at + name.len();
            found.push(Entity {
                text: name.clone(),
                label,
                start: at,
                end,
            });
            at = end;
        }
        found
    }
}

// -- Sentences --------------------------------------------------------------

fn sentences(text: &str) -> Vec<Sentence<'_>> {
    let mut cuts = paragraph_ends(text);
    cuts.extend(sentence_ends(text));
    cuts.push(text.len());
    cuts.sort_unstable();
    let mut found = Vec::new();
    let mut start = 0;
    for cut in cuts {
        let part = &text[start..cut];
        let bare = strip(part);
        if !bare.is_empty() {
            let lead = part.len() - part.trim_start_matches(is_space).len();
            found.push(Sentence {
                text: bare,
                start: start + lead,
            });
        }
        start = cut;
    }
    found
}

/// The length of the white space `text` starts with.
fn space_len(text: &str) -> usize {
    text.len() - text.trim_start_matches(is_space).len()
}

/// Where a blank line starts: `\n[ \t]*\n\s*`
fn paragraph_ends(text: &str) -> Vec<usize> {
    let mut found = Vec::new();
    let mut at = 0;
    while let Some(next) = text[at..].find('\n') {
        let start = at + next;
        let after = text[start + 1..].trim_start_matches([' ', '\t']);
        at = text.len() - after.len();
        if after.starts_with('\n') {
            found.push(start);
            at += space_len(after);
        }
    }
    found
}

/// Behind a full stop, question or exclamation mark that ends a sentence:
/// `[.!?]+["')\]]*(?=\s+["'(\[]?[A-Z0-9])`, except after an abbreviation or a
/// single letter.
fn sentence_ends(text: &str) -> Vec<usize> {
    let mut found = Vec::new();
    let mut at = 0;
    while let Some(next) = text[at..].find(['.', '!', '?']) {
        let start = at + next;
        let rest = text[start..]
            .trim_start_matches(['.', '!', '?'])
            .trim_start_matches(['"', '\'', ')', ']']);
        at = text.len() - rest.len();
        let after = &rest[space_len(rest)..];
        let first = after.strip_prefix(['"', '\'', '(', '[']).unwrap_or(after);
        let starts_sentence = after.len() < rest.len()
            && first.starts_with(|c: char| c.is_ascii_uppercase() || c.is_ascii_digit());
        if starts_sentence && !(text[start..].starts_with('.') && ends_short(&text[..start])) {
            found.push(at);
        }
    }
    found
}

/// Whether the text ends with an abbreviation or a single letter. Python looks
/// at the last 24 characters.
fn ends_short(text: &str) -> bool {
    let bytes = text.as_bytes();
    let run = bytes
        .iter()
        .rev()
        .take(24)
        .take_while(|b| b.is_ascii_alphabetic() || **b == b'.')
        .count();
    let word = text[bytes.len() - run..].trim_matches('.');
    word.len() == 1 || WORDS.abbreviations.contains(&word.to_ascii_lowercase())
}

// -- Words ------------------------------------------------------------------

struct Token<'t> {
    text: &'t str,
    lower: String,
    start: usize,
    /// The first word of its sentence.
    first: bool,
}

impl Token<'_> {
    fn end(&self) -> usize {
        self.start + self.text.len()
    }
}

/// Words, and every other character by itself:
/// `[A-Za-z0-9](?:[A-Za-z0-9'&._-]*[A-Za-z0-9])?|[^\sA-Za-z0-9]`
fn tokens<'t>(sentence: &Sentence<'t>) -> Vec<Token<'t>> {
    let mut found = Vec::new();
    let mut seen_word = false;
    let mut rest = sentence.text;
    while let Some(c) = rest.chars().next() {
        if is_space(c) {
            rest = &rest[c.len_utf8()..];
            continue;
        }
        let len = if c.is_ascii_alphanumeric() {
            let inside =
                |c: char| c.is_ascii_alphanumeric() || matches!(c, '\'' | '&' | '.' | '_' | '-');
            let run = &rest[..rest.find(|c| !inside(c)).unwrap_or(rest.len())];
            run.trim_end_matches(|c: char| !c.is_ascii_alphanumeric())
                .len()
        } else {
            c.len_utf8()
        };
        let (text, after) = rest.split_at(len);
        let word = is_word(c) && c != '_';
        found.push(Token {
            text,
            lower: lower(text),
            start: sentence.end() - rest.len(),
            first: word && !seen_word,
        });
        seen_word |= word;
        rest = after;
    }
    found
}

/// `^[A-Z][A-Za-z0-9'&.-]*$`
fn is_capitalised(word: &str) -> bool {
    word.starts_with(|c: char| c.is_ascii_uppercase())
        && word
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'\'' | b'&' | b'.' | b'-'))
}

/// `^[A-Z][A-Z0-9&]{1,7}$`
fn is_acronym(word: &str) -> bool {
    (2..=8).contains(&word.len())
        && word.starts_with(|c: char| c.is_ascii_uppercase())
        && word
            .bytes()
            .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'&')
}

/// Words that start in lower case: `(?<![A-Za-z])[a-z][a-z'-]*`
fn lower_words(text: &str) -> HashSet<&str> {
    let bytes = text.as_bytes();
    let mut found = HashSet::new();
    let mut at = 0;
    while at < bytes.len() {
        let inside_word = at > 0 && bytes[at - 1].is_ascii_alphabetic();
        if inside_word || !bytes[at].is_ascii_lowercase() {
            at += 1;
            continue;
        }
        let len = bytes[at..]
            .iter()
            .take_while(|b| b.is_ascii_lowercase() || matches!(b, b'\'' | b'-'))
            .count();
        found.insert(&text[at..at + len]);
        at += len;
    }
    found
}

// -- Names ------------------------------------------------------------------

/// Runs of up to six capitalised words, connectors included.
fn entities<'t>(text: &str, sentences: &[Vec<Token<'t>>]) -> Vec<Entity<'t>> {
    let inside_sentences: HashSet<&str> = sentences
        .iter()
        .flatten()
        .filter(|t| !t.first && is_capitalised(t.text))
        .map(|t| t.text)
        .collect();
    let lower_words = lower_words(text);
    // Capitalised only because it starts the sentence.
    let sentence_case = |t: &Token| {
        t.first
            && !inside_sentences.contains(t.text)
            && !is_acronym(t.text)
            && (WORDS.openers.contains(&t.lower) || lower_words.contains(t.lower.as_str()))
    };
    let names = |t: &Token| is_capitalised(t.text) && !WORDS.not_entity.contains(&t.lower);
    let connects = |t: &Token| WORDS.connectors.contains(&t.lower);

    let mut found = Vec::new();
    for tokens in sentences {
        let mut at = 0;
        while at < tokens.len() {
            if !names(&tokens[at]) {
                at += 1;
                continue;
            }
            let mut end = at + 1;
            while end < tokens.len() && end - at < 6 {
                if names(&tokens[end]) {
                    end += 1;
                } else if connects(&tokens[end]) && tokens.get(end + 1).is_some_and(names) {
                    end += 2;
                } else {
                    break;
                }
            }
            let mut run = &tokens[at..end];
            at = end;
            if run.len() > 1 && sentence_case(&run[0]) {
                run = &run[1..];
                while run.first().is_some_and(connects) {
                    run = &run[1..];
                }
            }
            if let [only] = run {
                let sure =
                    !only.first || inside_sentences.contains(only.text) || is_acronym(only.text);
                if !sure || only.text.len() < 2 {
                    continue;
                }
            }
            let (Some(first), Some(last)) = (run.first(), run.last()) else {
                continue;
            };
            let organisation =
                is_acronym(first.text) || WORDS.org_suffixes.contains(last.lower.as_str());
            found.push(Entity {
                text: joined(run),
                label: if organisation { "ORG" } else { "PERSON" },
                start: first.start,
                end: last.end(),
            });
        }
    }
    found
}

fn joined(run: &[Token]) -> String {
    let mut text = String::new();
    let mut end = run[0].start;
    for token in run {
        if token.start > end {
            text.push(' ');
        }
        text.push_str(token.text);
        end = token.end();
    }
    text
}

/// Known names replace whatever overlaps them. Both lists are in text order.
fn with_known_names<'t>(mut found: Vec<Entity<'t>>, known: Vec<Entity<'t>>) -> Vec<Entity<'t>> {
    if known.is_empty() {
        return found;
    }
    found.retain(|e| {
        let next = known.partition_point(|k| k.end <= e.start);
        known.get(next).is_none_or(|k| k.start >= e.end)
    });
    found.extend(known);
    found.sort_by_key(|e| e.start);
    found
}

// -- Noun phrases -----------------------------------------------------------

/// Runs of words that are no function words, in pieces of four. The first
/// piece takes the determiner before it along.
fn phrases<'t>(text: &'t str, tokens: &[Token<'t>]) -> Vec<Phrase<'t>> {
    let determines = |t: &Token| WORDS.determiners.contains(&t.lower);
    // `^[A-Za-z][A-Za-z0-9'_-]*$`; the word before a determiner is rarely
    // part of a phrase ("report shows a loss").
    let belongs = |at: usize| {
        let token = &tokens[at];
        token.text.starts_with(|c: char| c.is_ascii_alphabetic())
            && !token.text.contains(['.', '&'])
            && !WORDS.chunk_break.contains(&token.lower)
            && !determines(token)
            && !tokens.get(at + 1).is_some_and(determines)
    };
    let mut found = Vec::new();
    let mut at = 0;
    while at < tokens.len() {
        if !belongs(at) {
            at += 1;
            continue;
        }
        let end = (at..tokens.len())
            .find(|n| !belongs(*n))
            .unwrap_or(tokens.len());
        let determiner = at.checked_sub(1).filter(|n| determines(&tokens[*n]));
        let mut start = tokens[determiner.unwrap_or(at)].start;
        for piece in tokens[at..end].chunks(4) {
            let last = &piece[piece.len() - 1];
            found.push(Phrase {
                text: &text[start.min(piece[0].start)..last.end()],
                root: last.text,
            });
            start = usize::MAX;
        }
        at = end;
    }
    found
}
