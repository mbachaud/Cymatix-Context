//! What ingest finds out about a block of text: topics, names, facts, a
//! summary (`tagger.py`, and `_tag_pass` in `context_manager.py`).

pub mod rules;

use std::cmp::Reverse;
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

use regex::Regex;
use serde_json::{Map, Value};

use crate::chunk::{Chunk, Kind};
use crate::config::Config;
use crate::provenance::{apply_metadata, apply_provenance};
use crate::pytext::{char_len, char_prefix, lower, strip};
use crate::signals::{is_true, py_str};
use crate::upsert::{filename_stem, is_common_stem, NewDocument};
use rules::{Entity, ExtraWords, Reading, Rules, Sentence, WORDS};

const MAX_TOPICS: usize = 10;
const MAX_ENTITIES: usize = 15;
const MAX_FACTS: usize = 15;
const MAX_LABELS: usize = 30;
/// Longest intent and summary, in characters.
const LINE_CHARS: usize = 200;

/// A Python pattern. Its `\w` counts no combining marks, its `\s` also the
/// separators `\x1c` to `\x1f`. Where Python ignores case, `i` also matches
/// the Turkish `İ` and `ı`: those patterns spell their `i` as `ı`.
pub(crate) fn python(pattern: &str) -> Regex {
    let pattern = pattern
        .replace(r"\w", r"[\p{L}\p{N}_]")
        .replace(r"\s", r"[\s\x1c-\x1f]")
        .replace('ı', "[iİı]");
    Regex::new(&pattern).expect("a valid pattern")
}

/// Raise it when the same text gets other tags than before: stores built
/// before and after then do not compare. `scripts/build_bed.py` notes it.
pub const TAGGER_VERSION: i64 = 3;

/// `\w+`
static WORD: LazyLock<Regex> = LazyLock::new(|| python(r"\w+"));

/// How a block came in.
#[derive(Debug, Clone, Copy)]
pub struct Origin<'a> {
    /// "text", "code", or whatever else the caller names.
    pub content_type: &'a str,
    pub source: Option<&'a str>,
    pub metadata: Option<&'a Map<String, Value>>,
    /// How many blocks the source was cut into.
    pub total: usize,
}

pub struct Tagger {
    rules: Rules,
    topics: HashSet<String>,
    /// A synonym to the word it stands for ("redis" to "cache").
    parents: HashMap<String, String>,
}

impl Tagger {
    pub fn new(config: &Config, env: &dyn Fn(&str) -> Option<String>) -> Tagger {
        let extra = ExtraWords::from_env(env);
        let synonyms = config.synonym_map.iter();
        Tagger {
            rules: Rules::new(&extra),
            topics: WORDS.topics.iter().cloned().chain(extra.terms).collect(),
            parents: synonyms
                .flat_map(|(word, others)| others.iter().map(|o| (lower(o), lower(word))))
                .collect(),
        }
    }

    /// The document a block becomes. Refuses tags in the metadata that are no
    /// list, as Python does.
    pub fn document(
        &self,
        chunk: &Chunk,
        origin: &Origin,
        now: f64,
    ) -> Result<NewDocument, String> {
        let mut new = self.tag(
            &chunk.text,
            Kind::of_request(origin.content_type),
            origin.source,
            now,
        );
        new.tags.sequence_index = Some(chunk.index);
        new.is_fragment = chunk.is_fragment;
        let none = Map::new();
        let metadata = origin.metadata.unwrap_or(&none);
        new.tags.metadata = metadata.clone();
        apply_metadata(&mut new, metadata, origin.content_type, origin.total);
        put_first(metadata, "domains", &mut new.tags.domains, lower)?;
        put_first(metadata, "entities", &mut new.tags.entities, lower)?;
        put_first(metadata, "key_values", &mut new.key_values, str::to_string)?;
        apply_provenance(&mut new, origin.content_type, now);
        Ok(new)
    }

    /// `CpuTagger.pack`
    fn tag(&self, text: &str, kind: Kind, source: Option<&str>, now: f64) -> NewDocument {
        let reading = self.rules.read(char_prefix(text, 50_000));
        let mut entities = entities(&reading, text);
        let mut topics = self.topics(&reading, text, &entities);
        let mut named = source.map(filename_topics).unwrap_or_default();
        named.retain(|t| !topics.contains(t));
        topics.splice(0..0, named);
        topics.truncate(MAX_TOPICS);
        entities.truncate(MAX_ENTITIES);

        let mut new = NewDocument::new(text.to_string(), now);
        new.complement = complement(&reading, text);
        new.codons = match kind {
            Kind::Code => definitions(text),
            Kind::Text => labels(&reading),
        };
        new.tags.domains = topics;
        new.tags.entities = entities;
        new.tags.intent = intent(&reading, text, kind);
        new.tags.intent_class = intent_class(&new.tags.intent).into();
        new.tags.summary = summary(&reading, text);
        new.key_values = facts(char_prefix(text, 5_000));
        new.source_id = source.map(String::from);
        new
    }

    /// Known topics, the most frequent first.
    fn topics(&self, reading: &Reading, text: &str, entities: &[String]) -> Vec<String> {
        let text = lower(char_prefix(text, 20_000));
        let mut found = Unique::default();
        for word in WORD.find_iter(&text).map(|m| m.as_str()) {
            if self.topics.contains(word) && found.add(word) {
                if let Some(parent) = self.parents.get(word) {
                    found.add(parent);
                }
            }
        }
        let names = entities.iter().take(10).map(|name| lower(name));
        let roots = reading.phrases.iter().map(|phrase| lower(phrase.root));
        for word in names.chain(roots).filter(|w| self.topics.contains(w)) {
            found.add(&word);
        }
        let mut found = found.items;
        found.sort_by_cached_key(|topic| Reverse(text.matches(topic.as_str()).count()));
        found
    }
}

/// Strings in the order they came, each once.
#[derive(Default)]
struct Unique {
    items: Vec<String>,
    seen: HashSet<String>,
}

impl Unique {
    /// Whether it is new.
    fn add(&mut self, item: &str) -> bool {
        self.add_as(item, item.to_string())
    }

    /// The same for an item that counts as `key`.
    fn add_as(&mut self, item: &str, key: String) -> bool {
        let new = self.seen.insert(key);
        if new {
            self.items.push(item.to_string());
        }
        new
    }
}

/// `_merge_caller_tags`: the caller's tags come before the tagger's.
fn put_first(
    metadata: &Map<String, Value>,
    name: &str,
    tags: &mut Vec<String>,
    key: fn(&str) -> String,
) -> Result<(), String> {
    let given: Vec<String> = match metadata.get(name).filter(|v| is_true(v)) {
        None => return Ok(()),
        Some(Value::Array(items)) => items.iter().map(py_str).collect(),
        Some(Value::Object(fields)) => fields.keys().cloned().collect(),
        Some(Value::String(text)) => text.chars().map(String::from).collect(),
        Some(_) => return Err(format!("metadata.{name} is not a list")),
    };
    let mut merged = Unique::default();
    for tag in given.iter().chain(tags.iter()).map(|tag| strip(tag)) {
        if !tag.is_empty() {
            merged.add_as(tag, key(tag));
        }
    }
    *tags = merged.items;
    Ok(())
}

// -- Names ------------------------------------------------------------------

/// Parts of a mail header look like names and are none.
fn is_mail_header(name: &str) -> bool {
    let name = lower(strip(name));
    let name = name.trim_end_matches(':');
    let own = name.strip_prefix("x-").is_some_and(|rest| {
        rest.starts_with(|c: char| c.is_ascii_alphanumeric())
            && rest
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'_' | b'-'))
    });
    own || WORDS.mail_headers.contains(name)
}

/// The length of what `[A-Z][a-z]+` matches at the start.
fn capitalised_len(word: &str) -> Option<usize> {
    let rest = word.strip_prefix(|c: char| c.is_ascii_uppercase())?;
    let small = rest.bytes().take_while(u8::is_ascii_lowercase).count();
    (small > 0).then_some(1 + small)
}

/// `[A-Z][a-z]+(?:[A-Z][a-z]+)+`
fn is_camel_case(word: &str) -> bool {
    let (mut rest, mut parts) = (word, 0);
    while let Some(len) = capitalised_len(rest) {
        rest = &rest[len..];
        parts += 1;
    }
    rest.is_empty() && parts > 1
}

fn entities(reading: &Reading, text: &str) -> Vec<String> {
    const KEPT: [&str; 9] = [
        "PERSON",
        "ORG",
        "PRODUCT",
        "GPE",
        "FAC",
        "WORK_OF_ART",
        "LAW",
        "EVENT",
        "LANGUAGE",
    ];
    let mut found = Unique::default();
    let read = reading.entities.iter();
    let read = read.filter(|e| KEPT.contains(&e.label) && char_len(&e.text) > 1);
    let words = WORD
        .find_iter(char_prefix(text, 10_000))
        .map(|m| m.as_str());
    let words = words.filter(|word| is_camel_case(word));
    for name in read.map(|e| e.text.as_str()).chain(words) {
        if !name.contains(['\n', '\r', '\t']) && !is_mail_header(name) {
            found.add_as(name, lower(name));
        }
    }
    found.items
}

/// Topics from the names of the file and its folder.
fn filename_topics(source: &str) -> Vec<String> {
    let mut found = Unique::default();
    let mut add = |name: &str| {
        let parts = name.split(['_', '-']).filter(|p| *p != name);
        for part in std::iter::once(name).chain(parts).map(lower) {
            if char_len(&part) > 2 && !is_common_stem(&part) {
                found.add(&part);
            }
        }
    };
    if let Some(stem) = filename_stem(source) {
        add(&stem);
    }
    let path = source.replace('\\', "/");
    if let Some(folder) = path.trim_end_matches('/').split('/').nth_back(1) {
        add(folder);
    }
    found.items
}

// -- Facts ------------------------------------------------------------------

/// Patterns with a name for the value they find.
static NAMED_FACTS: LazyLock<[(Regex, &str); 7]> = LazyLock::new(|| {
    [
        (r"(?i)(?:port|lısten)\s*[=:]\s*(\d{2,5})", "port"),
        (
            r#"(?i)(?:model|model_name|default_model)\s*[=:]\s*["']?([a-zıA-Z][a-zıA-Z0-9._:/-]+)"#,
            "model",
        ),
        (r#"(https?://[^\s"'<>,;)\]]+)"#, "url"),
        (
            r#"(?i)(?:versıon|__versıon__)\s*[=:]\s*["']?(v?\d+\.\d+(?:\.\d+)?(?:[ab]\d+)?)"#,
            "version",
        ),
        (
            r#"(?i)(?:path|fıle|dır(?:ectory)?)\s*[=:]\s*["']?([A-Za-zı]:[/\\][\w./ \\-]+|/[\w./-]+)"#,
            "path",
        ),
        (
            r"(?i)(tımeout|threshold|ınterval|lımıt|budget|max_\w+|mın_\w+)\s*[=:]\s*(\d+(?:\.\d+)?)",
            "",
        ),
        (
            r#"(?i)(?:host|address|bınd)\s*[=:]\s*["']?([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+|localhost)"#,
            "host",
        ),
    ]
    .map(|(pattern, name)| (python(pattern), name))
});

/// Any `key = value`.
static PAIR: LazyLock<Regex> = LazyLock::new(|| {
    python(
        r#"(?i)(\w+)\s*[=:]\s*["']?(\d+(?:\.\d+)?(?:s|ms|m|h|mb|gb|kb)?|true|false|[a-zıA-Z0-9._:/-]+)["']?"#,
    )
});

/// Facts like "port=11437", those of the named patterns first.
fn facts(text: &str) -> Vec<String> {
    let mut found = Unique::default();
    let is_type = |word: &str| WORDS.type_names.contains(word);
    let mut add = |key: &str, value: &str| {
        let value = value.trim_end_matches(['.', ',', ';', ':', ')', '\'', '"']);
        let fact = format!("{key}={value}");
        // `port: int` declares a type and states no fact.
        if !is_type(&lower(value)) && char_len(&fact) < 200 {
            found.add(&fact);
        }
    };
    let is_key = |key: &str, min: usize| {
        !WORDS.skipped_keys.contains(key) && char_len(key) >= min && !is_type(key)
    };
    for (pattern, name) in NAMED_FACTS.iter() {
        for m in pattern.captures_iter(text) {
            match m.get(2) {
                None => add(name, &m[1]),
                Some(value) => {
                    let key = lower(&m[1]);
                    if is_key(&key, 2) {
                        add(&key, value.as_str());
                    }
                }
            }
        }
    }
    for m in PAIR.captures_iter(text) {
        let key = lower(&m[1]);
        let bare = m[2].trim_end_matches(['.', ',', ';', ':', ')', '\'', '"']);
        if is_key(&key, 3) && !bare.is_empty() {
            add(&key, bare);
        }
    }
    let mut found = found.items;
    found.truncate(MAX_FACTS);
    found
}

// -- Labels -----------------------------------------------------------------

/// What code defines and assigns.
fn definitions(text: &str) -> Vec<String> {
    static DEFINED: LazyLock<Regex> =
        LazyLock::new(|| python(r"(?:def|class|async def|function|const|export)\s+(\w+)"));
    static ASSIGNED: LazyLock<Regex> = LazyLock::new(|| python(r"(?m)^(\w+)\s*[=:]\s*"));
    let mut found = Unique::default();
    for m in DEFINED.captures_iter(char_prefix(text, 20_000)) {
        let name = &m[1];
        if !["self", "__init__", "main"].contains(&name) && char_len(name) > 2 {
            found.add_as(name, lower(name));
        }
    }
    for m in ASSIGNED.captures_iter(char_prefix(text, 10_000)) {
        let (name, key) = (&m[1], lower(&m[1]));
        if !WORDS.skipped_keys.contains(&key) && char_len(name) > 2 && !name.starts_with('_') {
            found.add_as(name, key);
        }
    }
    let mut found = found.items;
    found.truncate(MAX_LABELS);
    found
}

/// The noun phrases of a text.
fn labels(reading: &Reading) -> Vec<String> {
    let mut found = Unique::default();
    for phrase in &reading.phrases {
        let key = lower(phrase.text);
        if char_len(phrase.text) > 3 && !WORDS.stop_words.contains(&key) {
            found.add_as(phrase.text, key);
        }
    }
    let mut found = found.items;
    found.truncate(MAX_LABELS);
    found
}

// -- Sentences --------------------------------------------------------------

fn names_in(sentence: &Sentence, entities: &[Entity]) -> usize {
    let inside = |e: &&Entity| e.start >= sentence.start && e.end <= sentence.end();
    entities.iter().filter(inside).count()
}

/// The three sentences with the most names, numbers and identifiers.
fn complement(reading: &Reading, text: &str) -> String {
    static NUMBER: LazyLock<Regex> = LazyLock::new(|| python(r"\d+(?:\.\d+)?"));
    let score = |sentence: &Sentence| {
        // `\b[A-Z][a-z]+[A-Z]\w*\b`
        let is_identifier = |word: &str| {
            capitalised_len(word)
                .is_some_and(|len| word[len..].starts_with(|c: char| c.is_ascii_uppercase()))
        };
        let words = WORD.find_iter(sentence.text);
        let identifiers = words.filter(|m| is_identifier(m.as_str())).count();
        let numbers = NUMBER.find_iter(sentence.text).count();
        let long = f64::from(u8::from(char_len(sentence.text) > 50));
        names_in(sentence, &reading.entities) as f64 * 2.0
            + numbers as f64 * 1.5
            + identifiers as f64
            + long * 0.5
    };
    let sentences = reading.sentences.iter();
    let mut best: Vec<(f64, &str)> = sentences
        .filter(|s| char_len(s.text) >= 15)
        .map(|s| (score(s), s.text))
        .collect();
    best.sort_by(|a, b| b.0.total_cmp(&a.0));
    if best.is_empty() {
        return char_prefix(text, 500).to_string();
    }
    let best: Vec<&str> = best.iter().take(3).map(|(_, text)| *text).collect();
    best.join(" ")
}

/// The first line of a docstring, or the first sentence.
fn intent(reading: &Reading, text: &str, kind: Kind) -> String {
    static DOCSTRING: LazyLock<Regex> = LazyLock::new(|| python(r#"(?s)"""(.+?)"""| '''(.+?)'''"#));
    let docstring = match kind {
        Kind::Code => DOCSTRING.captures(char_prefix(text, 2_000)),
        Kind::Text => None,
    };
    let first_line = docstring
        .and_then(|m| m.get(1).or(m.get(2)))
        .and_then(|m| strip(m.as_str()).split('\n').next())
        .map(strip);
    let first_sentence = reading.sentences.first().map(|s| s.text);
    let line = first_line.filter(|line| char_len(line) > 10);
    let line = line.or(first_sentence.filter(|line| char_len(line) > 10));
    match line {
        Some(line) => char_prefix(line, LINE_CHARS).to_string(),
        None => strip(char_prefix(text, 100)).to_string(),
    }
}

/// `_classify_intent`
fn intent_class(intent: &str) -> &'static str {
    static SETTING: LazyLock<Regex> =
        LazyLock::new(|| python(r#"(?i)\w\s*[=:]\s*(?:true|false|\d|"[^"]*")"#));
    static STRUCTURE: LazyLock<Regex> =
        LazyLock::new(|| python(r"(?:^|[^\w])(?:create\s+table|schema|column|index)(?:$|[^\w])"));
    static NUMBER: LazyLock<Regex> = LazyLock::new(|| python(r"(?:^|[^\w])\d+(?:$|[^\w])"));
    let text = lower(intent);
    let has = |words: &[&str]| words.iter().any(|word| text.contains(word));
    if SETTING.is_match(intent)
        || has(&[
            "threshold",
            "timeout",
            "limit",
            "enabled",
            "config",
            "setting",
            "flag",
            "default",
        ])
    {
        "config_knob"
    } else if STRUCTURE.is_match(&text) {
        "data_structure"
    } else if has(&["when ", "if ", "trigger", "condition"]) {
        "trigger_condition"
    } else if has(&["step ", "pipeline", "then ", "followed by", "sequence"]) {
        "process_step"
    } else if has(&["how ", "computes", "calculates", "works by", "operates"]) {
        "mechanism"
    } else if NUMBER.is_match(intent) && has(&[" is ", " are ", " has ", "= "]) {
        "fact"
    } else if has(&[
        "depends on",
        "calls ",
        "implements",
        "inherits",
        "extends",
        "wraps",
        "delegates to",
    ]) {
        "relationship"
    } else {
        "unknown"
    }
}

/// The first of the sentences with the most names.
fn summary(reading: &Reading, text: &str) -> String {
    let Some(first) = reading.sentences.first() else {
        return strip(char_prefix(text, 100)).to_string();
    };
    let names = |s: &&Sentence| Reverse(names_in(s, &reading.entities));
    let best = reading.sentences.iter().min_by_key(names).unwrap_or(first);
    let line = if char_len(best.text) > 10 {
        best
    } else {
        first
    };
    char_prefix(line.text, LINE_CHARS).to_string()
}
