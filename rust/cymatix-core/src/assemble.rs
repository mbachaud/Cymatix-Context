//! Turns the chosen documents into the text a model reads (`_assemble`,
//! `splice_trim.py`, `legibility.py`). All sizes are characters.

use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};
use std::ops::Range;
use std::sync::LazyLock;

use indexmap::{IndexMap, IndexSet};
use rusqlite::params_from_iter;
use rusqlite::types::Value as Sql;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use crate::companions::rank_companions;
use crate::config::{Budget, Config};
use crate::delivery::{already_delivered, queries_since, stub, text_delivered, Delivery};
use crate::document::Document;
use crate::dump::StageDump;
use crate::health::{measure, Health};
use crate::metrics;
use crate::parts;
use crate::pytext::{self, char_len, char_prefix, estimate_tokens, html_escape};
use crate::recent::Stages;
use crate::store::{placeholders, Reader, StoreError};
use crate::tiers::Contributions;

// -- Prompts ----------------------------------------------------------------

/// The instructions that go with the documents. Exported from Python by
/// `scripts/parity/assemble_vectors.py`; not to be edited here.
pub fn decoder_prompt(mode: &str, canonical: bool) -> Option<&'static str> {
    static PROMPTS: LazyLock<HashMap<String, HashMap<String, String>>> = LazyLock::new(|| {
        serde_json::from_str(include_str!("prompts.json")).expect("valid prompts.json")
    });
    let set = if canonical { "canonical" } else { "legacy" };
    PROMPTS[set].get(mode).map(String::as_str)
}

// -- Trimming ---------------------------------------------------------------

const GAP: &str = "\n[...]\n";

/// Cuts a document to `target` characters. Lines past the cut that hold a
/// query term missing before it are kept at the end.
pub fn compress_text(content: &str, target: usize, terms: &[String]) -> String {
    let prefix = char_prefix(content, target);
    if prefix.len() == content.len() {
        return content.to_string();
    }
    let lower = pytext::lower(prefix);
    let missing: Vec<String> = terms
        .iter()
        .filter(|t| char_len(t) >= 3)
        .map(|t| pytext::lower(t))
        .filter(|t| !lower.contains(t.as_str()))
        .collect();
    if missing.is_empty() {
        return pytext::strip(prefix).to_string();
    }
    let room = ((target as f64 * 0.4) as usize).saturating_sub(char_len(GAP));
    let (mut kept, mut used, mut end) = (Vec::new(), 0, 0);
    for line in pytext::splitlines_keep(content) {
        end += char_len(line);
        if end <= target {
            continue;
        }
        let lower = pytext::lower(line);
        let line = pytext::strip(line);
        let cost = char_len(line) + 1;
        if !line.is_empty()
            && used + cost <= room
            && missing.iter().any(|t| lower.contains(t.as_str()))
        {
            kept.push(line);
            used += cost;
        }
    }
    if kept.is_empty() {
        return pytext::strip(prefix).to_string();
    }
    let tail = kept.join("\n");
    let head = target.saturating_sub(char_len(GAP) + char_len(&tail));
    let head = pytext::rstrip(char_prefix(content, head));
    pytext::strip(&format!("{head}{GAP}{tail}")).to_string()
}

/// How many characters each of `count` documents gets, when `fixed` is 0.
pub fn splice_target(fixed: i64, tokens: i64, count: usize) -> usize {
    if fixed > 0 {
        return fixed as usize;
    }
    let characters = (tokens as f64 * 4.0 * 0.9) as i64;
    let share = characters.div_euclid(count.max(1) as i64);
    share.max(1000) as usize
}

// -- Markup -----------------------------------------------------------------

/// Escapes what could pass for our own markup inside a document: `<GENE`,
/// `</DOCUMENT`, `<cymatix:`, `[gene=` and so on, in any case and spacing.
pub fn neutralize_markup(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for (at, c) in text.char_indices() {
        let rest = &text[at + c.len_utf8()..];
        match c {
            '<' if opens_tag(rest) => out.push_str("&lt;"),
            '[' if opens_header(rest) => out.push_str("&#91;"),
            c => out.push(c),
        }
    }
    out
}

fn skip_spaces(text: &str) -> &str {
    text.trim_start_matches(pytext::is_space)
}

/// The rest after `word`, if `text` starts with it in any case. Python's
/// case-insensitive match also takes the long s and the odd Turkish i's.
fn after_word<'a>(text: &'a str, word: &str) -> Option<&'a str> {
    let mut rest = text.chars();
    for want in word.chars() {
        let got = match rest.next()? {
            'ſ' => 's',
            'ı' | 'İ' => 'i',
            c => c.to_ascii_lowercase(),
        };
        if got != want {
            return None;
        }
    }
    Some(rest.as_str())
}

fn opens_tag(rest: &str) -> bool {
    let rest = skip_spaces(rest);
    let rest = skip_spaces(rest.strip_prefix('/').unwrap_or(rest));
    let is_tag = ["gene", "document", "expressed_context"]
        .iter()
        .any(|name| {
            let after = after_word(rest, name);
            after.is_some_and(|after| !after.chars().next().is_some_and(pytext::is_word))
        });
    is_tag || after_word(rest, "cymatix:").is_some()
}

fn opens_header(rest: &str) -> bool {
    let rest = skip_spaces(rest);
    ["gene", "document"]
        .iter()
        .any(|name| after_word(rest, name).is_some_and(|after| skip_spaces(after).starts_with('=')))
}

/// A source path without the part that only says where this machine keeps it:
/// after the last folder named like an anchor, or the last three parts.
pub fn shorten_path(path: &str, anchors: &[String]) -> String {
    if path.is_empty() || path.starts_with('_') {
        return String::new();
    }
    let slashed = path.replace('\\', "/");
    let parts: Vec<&str> = slashed.split('/').collect();
    for anchor in anchors {
        if let Some(at) = parts.iter().rposition(|part| part == anchor) {
            if at + 1 < parts.len() {
                return parts[at + 1..].join("/");
            }
        }
    }
    if parts.len() > 3 {
        parts[parts.len() - 3..].join("/")
    } else {
        path.to_string()
    }
}

/// The line that tells the model why a document is here.
pub struct Header<'a> {
    pub id: &'a str,
    pub raw_chars: usize,
    pub final_chars: usize,
    pub score: f64,
    pub tiers: Option<&'a IndexMap<&'static str, f64>>,
    pub canonical: bool,
}

/// Mean and sample deviation of the scores in one answer.
pub fn score_stats(scores: &[f64]) -> (f64, f64) {
    if scores.is_empty() {
        return (0.0, 0.0);
    }
    let n = scores.len() as f64;
    let mean = pytext::py_sum(scores.iter().copied()) / n;
    if scores.len() < 2 {
        return (mean, 0.0);
    }
    let squares = scores.iter().map(|s| (s - mean).powi(2));
    (mean, (pytext::py_sum(squares) / (n - 1.0)).powf(0.5))
}

impl Header<'_> {
    pub fn render(&self, (mean, deviation): (f64, f64)) -> String {
        let strength = if deviation <= 1e-9 {
            0.0
        } else {
            (self.score - mean) / deviation
        };
        let symbol = match strength {
            z if z >= 1.0 => '◆',
            z if z >= 0.0 => '◇',
            _ => '⬦',
        };
        let mut tiers: Vec<(&str, f64)> = self
            .tiers
            .iter()
            .flat_map(|tiers| tiers.iter().map(|(name, score)| (*name, *score)))
            .collect();
        // Equal contributions stay in the order they were made.
        tiers.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal));
        let fired: Vec<String> = tiers
            .iter()
            .take(3)
            .map(|(name, score)| format!("{name}:{}", pytext::fmt_fixed(*score, 1)))
            .collect();
        let fired = if fired.is_empty() {
            "none".into()
        } else {
            fired.join(",")
        };
        let size = if self.raw_chars == self.final_chars {
            format!("{}c", self.final_chars)
        } else {
            format!("{}→{}c", self.raw_chars, self.final_chars)
        };
        let label = if self.canonical { "document" } else { "gene" };
        let id = char_prefix(self.id, 12);
        format!("[{label}={id} {symbol} fired={fired} {size}]")
    }
}

// -- Answer slate -----------------------------------------------------------

/// Whether a named downstream model reads better with the facts up front.
pub fn wants_slate(model: &str) -> bool {
    let model = pytext::lower(model);
    model.starts_with("gemma4")
        || [
            "qwen3:0.6b",
            "qwen3:1.7b",
            "qwen3:4b",
            "qwen3:8b",
            "llama3.2:3b",
            "llama3.2:1b",
            "phi-3.5:mini",
            "gemma2:2b",
        ]
        .contains(&model.as_str())
}

/// `_render_small_moe_slate`: the facts as one JSON object of at most
/// `budget` characters. A value that does not fit is shortened, down to
/// eight characters, or left out.
pub fn small_model_slate(facts: &[String], budget: usize) -> String {
    const OPEN: &str = "<cymatix:slate>";
    const CLOSE: &str = "</cymatix:slate>";
    let wrap = |object: &str| format!("{OPEN}{object}{CLOSE}");
    let wrapper = OPEN.len() + CLOSE.len();
    if budget <= wrapper + 2 {
        return wrap("{}");
    }
    let mut seen: IndexMap<String, &str> = IndexMap::new();
    for (i, fact) in facts.iter().enumerate() {
        let (key, value) = match fact.split_once('=') {
            Some((key, value)) => (pytext::strip(key), value),
            None => ("", fact.as_str()),
        };
        let key = if key.is_empty() {
            format!("kv{i}")
        } else {
            key.to_string()
        };
        seen.entry(key).or_insert(value);
    }
    let render = |object: &Map<String, Value>| {
        serde_json::to_string(object).expect("strings always serialise")
    };
    let mut accepted: Map<String, Value> = Map::new();
    for (key, value) in seen {
        let fits = |value: &str| {
            let mut trial = accepted.clone();
            trial.insert(key.clone(), value.into());
            wrapper + char_len(&render(&trial)) <= budget
        };
        let kept = if fits(value) {
            Some(value)
        } else {
            let (mut low, mut high) = (8usize, char_len(value) as i64);
            let mut best = None;
            while low as i64 <= high {
                let middle = (low + high as usize) / 2;
                let shortened = char_prefix(value, middle);
                if fits(shortened) {
                    best = Some(shortened);
                    low = middle + 1;
                } else {
                    high = middle as i64 - 1;
                }
            }
            best
        };
        if let Some(value) = kept {
            accepted.insert(key, value.into());
        }
    }
    wrap(&render(&accepted))
}

// -- Assembly ---------------------------------------------------------------

pub struct AssembleInput<'a> {
    /// The chosen documents, best first.
    pub documents: Vec<Document>,
    pub query: &'a str,
    pub domains: &'a [String],
    pub entities: &'a [String],
    pub scores: &'a IndexMap<String, f64>,
    pub contrib: &'a Contributions,
    pub caller_class: &'a str,
    /// The instructions to send along.
    pub prompt: &'a str,
    pub use_slate: bool,
    pub party: Option<&'a str>,
    /// The session whose earlier documents are left out.
    pub session: Option<&'a str>,
    pub now: f64,
    pub stages: Option<&'a Stages>,
}

pub struct Assembled {
    pub text: String,
    pub decoder_prompt: String,
    /// What was delivered, in the order of the text.
    pub documents: Vec<Document>,
    pub est_tokens: i64,
    pub compression_ratio: f64,
    pub health: Health,
    /// Documents that did not fit the budget.
    pub evicted: usize,
    pub has_slate: bool,
    /// The documents the session gets for the first time.
    pub new_deliveries: Vec<Delivery>,
}

/// One document and its text.
struct Block {
    document: Document,
    text: String,
    /// `None` without a session, or when the text only says that the session
    /// already has the document.
    delivery: Option<Delivery>,
    /// Of a file that comes whole, its parts. Only they count towards the
    /// token budget, so that the other files get what they would get anyway.
    counts_as: Option<String>,
}

impl Block {
    fn counted(&self) -> &str {
        self.counts_as.as_deref().unwrap_or(&self.text)
    }
}

fn delivery_of(document: &Document, text: &str) -> Delivery {
    Delivery {
        gene_id: document.gene_id.clone(),
        content_hash: char_prefix(&sha256_hex(text), 16).to_string(),
    }
}

pub fn no_match(reason: &str) -> String {
    format!("<cymatix:no_match reason=\"{reason}\" do_not_answer=\"true\"/>")
}

pub fn sha256_hex(text: &str) -> String {
    let hash = Sha256::digest(text.as_bytes());
    hash.iter().map(|b| format!("{b:02x}")).collect()
}

fn wrapped(inner: &str) -> String {
    format!("<expressed_context>\n{inner}\n</expressed_context>")
}

const BETWEEN: &str = "\n---\n";

fn joined(blocks: &[Block]) -> String {
    let texts: Vec<&str> = blocks.iter().map(|b| b.text.as_str()).collect();
    texts.join(BETWEEN)
}

pub fn assemble(
    reader: &Reader<'_>,
    input: AssembleInput<'_>,
    config: &Config,
    dump: Option<&mut StageDump>,
) -> Result<Assembled, StoreError> {
    let b = &config.budget;
    let canonical = b.wire_format == "canonical";
    let small = input.caller_class == "small_moe";
    let score = |d: &Document| input.scores.get(&d.gene_id).copied().unwrap_or(0.0);
    let by_score = |a: &Document, b: &Document| {
        let order = score(b).partial_cmp(&score(a));
        order.unwrap_or(Ordering::Equal)
    };
    let chosen = input.documents;

    let mut facts: Vec<String> = Vec::new();
    if input.use_slate {
        let mut ordered: Vec<&Document> = chosen.iter().collect();
        if small {
            ordered.sort_by(|a, b| by_score(a, b));
        }
        for document in ordered {
            facts.extend(document.key_values.iter().take(5).cloned());
        }
    }

    // Trim. The text in the legacy format carries its wrapper from here on.
    let writer = Writer {
        canonical,
        neutralize: b.neutralize_control_tags,
        anchors: &config.ingestion.citation_path_anchors,
    };
    let terms: IndexSet<&String> = input.domains.iter().chain(input.entities).collect();
    let terms: Vec<String> = terms.into_iter().cloned().collect();
    let target = splice_target(b.splice_target_chars, b.expression_tokens, chosen.len());
    // With matching parts there is one document for each file from here on,
    // and its text is ready.
    let (mut sized, mut files) = match b.matching_parts {
        true => {
            let budget = target * chosen.len();
            matching_parts(
                reader,
                &chosen,
                input.query,
                input.party,
                input.now,
                budget,
                b,
            )?
        }
        false => (chosen.clone(), HashMap::new()),
    };
    let limit = b.context_max_chars.max(0) as usize;
    let mut parts_of = send_whole(&mut sized, &mut files, &writer, limit);
    if let Some(stages) = input.stages {
        stages.skip();
    }
    let trimmed: IndexMap<String, String> = sized
        .iter()
        .map(|d| {
            let body = if b.full_text_delivery || b.matching_parts {
                d.content.clone()
            } else {
                compress_text(&d.content, target, &terms)
            };
            let text = if canonical {
                body
            } else {
                writer.plain_wrapper(d, &body)
            };
            (d.gene_id.clone(), text)
        })
        .collect();
    if let Some(stages) = input.stages {
        let what = [
            ("n_candidates".into(), chosen.len().into()),
            ("splice_target".into(), target.into()),
        ];
        stages.done_with("splice", what.into_iter().collect());
    }
    if let Some(dump) = dump {
        let stages = trimmed
            .iter()
            .map(|(id, text)| json!([id, sha256_hex(text), char_len(text)]));
        dump.put("spliced", stages.collect());
    }

    // Order, and one block of text for each document.
    let mut ordered = sized;
    if b.matching_parts {
        // The best file stays first.
    } else if input.caller_class == "frontier" || input.use_slate {
        ordered.sort_by(by_score);
    } else {
        ordered.sort_by_key(|d| d.sequence_index.unwrap_or(0));
    }
    let stats = score_stats(&ordered.iter().map(score).collect::<Vec<_>>());
    let stubs = match input.session {
        Some(session) => {
            // Another question may need other parts of a file, so only the
            // same text counts as sent.
            let sent = |document: &Document| match b.matching_parts {
                true => {
                    let text = writer.trimmed(document, &trimmed[&document.gene_id]);
                    text_delivered(reader.connection(), session, &delivery_of(document, &text))
                }
                false => already_delivered(reader.connection(), session, &document.gene_id),
            };
            stubs(reader, session, &ordered, input.now, canonical, sent)
        }
        None => HashMap::new(),
    };
    for (id, stub) in &stubs {
        metrics::count("cymatix_session_elided_total", 1, &[]);
        let whole = trimmed.get(id).map_or(0, |text| estimate_tokens(text));
        let saved = u64::try_from(whole - estimate_tokens(stub)).unwrap_or(0);
        metrics::count("cymatix_session_tokens_saved_total", saved, &[]);
    }
    let mut blocks: Vec<Block> = ordered
        .into_iter()
        .map(|document| {
            if let Some(stub) = stubs.get(&document.gene_id) {
                return Block {
                    document,
                    text: stub.clone(),
                    delivery: None,
                    counts_as: None,
                };
            }
            let mut text = if b.full_text_delivery {
                writer.whole(&document)
            } else {
                writer.trimmed(&document, &trimmed[&document.gene_id])
            };
            let delivery = input.session.map(|_| delivery_of(&document, &text));
            let mut counts_as = parts_of.remove(&document.gene_id);
            if b.legibility_enabled && !small {
                let mut header = Header {
                    id: &document.gene_id,
                    raw_chars: files
                        .get(&document.gene_id)
                        .map_or_else(|| char_len(&document.content), |f| f.chars),
                    final_chars: 0,
                    score: score(&document),
                    tiers: input.contrib.get(&document.gene_id),
                    canonical,
                };
                for text in std::iter::once(&mut text).chain(&mut counts_as) {
                    header.final_chars = char_len(text);
                    *text = format!("{}\n{text}", header.render(stats));
                }
            }
            Block {
                document,
                text,
                delivery,
                counts_as,
            }
        })
        .collect();
    let mut raw_chars: usize = blocks
        .iter()
        .map(|b| match files.get(&b.document.gene_id) {
            Some(file) => file.chars,
            None => char_len(&b.document.content),
        })
        .sum();

    let default_prompt = decoder_prompt(&b.decoder_mode, canonical)
        .or_else(|| decoder_prompt("full", canonical))
        .expect("the full prompt exists");
    // An empty prompt means "none was asked for" here, as in Python.
    let plain_prompt = if input.prompt.is_empty() {
        default_prompt
    } else {
        input.prompt
    };
    let budget = b.ribosome_tokens + b.expression_tokens;
    let mut evicted = 0;
    if b.full_text_delivery {
        while !blocks.is_empty() && char_len(&wrapped(&joined(&blocks))) > limit {
            blocks.pop();
            evicted += 1;
        }
        if !blocks.is_empty() && b.companion_chunks > 0 {
            let room = |blocks: &[Block], text: &str| {
                let all = wrapped(&format!("{}\n---\n{text}", joined(blocks)));
                char_len(&all) <= limit
                    && estimate_tokens(&all) + estimate_tokens(plain_prompt) <= budget
            };
            let seeds: Vec<Document> = blocks.iter().map(|b| b.document.clone()).collect();
            let sources = documents_from(reader, &seeds, input.party, 0.0)?;
            let max = b.companion_chunks as usize;
            rank_companions(
                input.query,
                &seeds.iter().collect::<Vec<_>>(),
                sources,
                max,
                |document| {
                    let text = writer.whole(document);
                    let is_new = || match input.session {
                        Some(session) => {
                            let sent =
                                already_delivered(reader.connection(), session, &document.gene_id);
                            matches!(sent, Ok(None))
                        }
                        None => true,
                    };
                    let fits = room(&blocks, &text) && is_new();
                    if fits {
                        blocks.push(Block {
                            document: document.clone(),
                            delivery: input.session.map(|_| delivery_of(document, &text)),
                            counts_as: None,
                            text,
                        });
                    }
                    fits
                },
            );
            raw_chars = blocks.iter().map(|b| char_len(&b.document.content)).sum();
        }
    }

    // The prompt, with the facts in it when there are any.
    let has_slate = !facts.is_empty();
    let decoder = if has_slate {
        let facts: IndexSet<String> = facts.into_iter().collect();
        let facts: Vec<String> = facts
            .into_iter()
            .map(|f| match canonical && b.neutralize_control_tags {
                true => neutralize_markup(&f),
                false => f,
            })
            .collect();
        let template = decoder_prompt("moe", canonical).expect("the slate prompt exists");
        if small {
            let slate = small_model_slate(&facts, b.slate_char_budget.max(0) as usize);
            let own = input.prompt.contains("{answer_slate}");
            let template = if own { input.prompt } else { template };
            template.replace("{answer_slate}", &slate)
        } else {
            let first: Vec<&str> = facts.iter().take(20).map(String::as_str).collect();
            template.replace("{answer_slate}", &first.join("\n"))
        }
    } else {
        plain_prompt.to_string()
    };

    // Cut to the token budget.
    let decoder_tokens = estimate_tokens(&decoder);
    let inner = |blocks: &[Block]| match blocks {
        [] => no_match("no_promoter_match"),
        blocks => joined(blocks),
    };
    let estimate = |blocks: &[Block]| {
        let text = match blocks {
            [] => inner(blocks),
            blocks => blocks
                .iter()
                .map(Block::counted)
                .collect::<Vec<_>>()
                .join(BETWEEN),
        };
        decoder_tokens + estimate_tokens(&wrapped(&text))
    };
    let mut est_tokens = estimate(&blocks);
    if b.full_text_delivery {
        while est_tokens > budget && !blocks.is_empty() {
            blocks.pop();
            evicted += 1;
            est_tokens = estimate(&blocks);
        }
    }
    let mut floor = (b.min_delivered_docs.max(0) as usize).min(blocks.len());
    while est_tokens > budget && blocks.len() > 1 {
        if floor >= 2 && blocks.len() <= floor {
            // Enough seats are gone: shorten the longest text instead, and
            // only when all are short go below the floor.
            if !shorten_longest(&mut blocks, canonical) {
                floor = 0;
                continue;
            }
        } else {
            let mut worst = 0;
            for i in 1..blocks.len() {
                if score(&blocks[i].document) < score(&blocks[worst].document) {
                    worst = i;
                }
            }
            blocks.remove(worst);
            evicted += 1;
        }
        est_tokens = estimate(&blocks);
    }

    let inner = inner(&blocks);
    if blocks.iter().any(|b| b.counts_as.is_some()) {
        est_tokens = decoder_tokens + estimate_tokens(&wrapped(&inner));
    }
    let final_chars = char_len(&inner);
    let new_deliveries = blocks.iter().filter_map(|b| b.delivery.clone()).collect();
    let documents: Vec<Document> = blocks
        .into_iter()
        .flat_map(|b| match files.remove(&b.document.gene_id) {
            Some(file) => file.pieces,
            None => vec![b.document],
        })
        .collect();
    let delivered: HashSet<&str> = documents.iter().map(|d| d.gene_id.as_str()).collect();
    let judged: Vec<&Document> = chosen
        .iter()
        .filter(|d| delivered.len() >= chosen.len() || delivered.contains(d.gene_id.as_str()))
        .collect();
    let query_terms: Vec<String> = input
        .domains
        .iter()
        .chain(input.entities)
        .map(|t| pytext::lower(t))
        .collect();
    let health = measure(
        &query_terms,
        &judged,
        final_chars,
        input.scores,
        reader.corpus_size()?,
        config,
    );
    let compression_ratio = raw_chars as f64 / final_chars.max(1) as f64;
    let by_class = [("caller_model_class", input.caller_class)];
    metrics::measure("cymatix_splice_ratio", compression_ratio, &by_class);
    let by_status = [("status", health.status)];
    metrics::measure(
        "cymatix_context_ellipticity",
        health.ellipticity,
        &by_status,
    );
    metrics::count("cymatix_context_health_status_total", 1, &by_status);
    Ok(Assembled {
        text: wrapped(&inner),
        decoder_prompt: decoder,
        new_deliveries,
        documents,
        est_tokens,
        compression_ratio,
        health,
        evicted,
        has_slate,
    })
}

/// What the text of one file was made of.
struct FileParts {
    /// The pieces with text in the answer, those the search found first.
    pieces: Vec<Document>,
    /// The size of all its pieces together.
    chars: usize,
    /// All of the file, when it is one of the first and may come whole.
    whole: Option<WholeFile>,
}

struct WholeFile {
    text: String,
    pieces: Vec<Document>,
}

/// Gives the first files all their text, the best first, as long as the
/// answer stays within `limit` characters. One that is too large keeps its
/// parts, and the next is tried. Returns the parts of those that come whole,
/// by the id of their document.
fn send_whole(
    documents: &mut [Document],
    files: &mut HashMap<String, FileParts>,
    writer: &Writer<'_>,
    limit: usize,
) -> HashMap<String, String> {
    /// More than the line above a document, and what stands between two.
    const AROUND: usize = 300;
    let mut parts_of = HashMap::new();
    if files.values().all(|f| f.whole.is_none()) {
        return parts_of;
    }
    let written = |document: &Document| writer.trimmed_document(document, &document.content);
    let mut used: usize = documents
        .iter()
        .map(|d| char_len(&written(d)) + AROUND)
        .sum();
    for document in documents {
        let Some(file) = files.get_mut(&document.gene_id) else {
            continue;
        };
        let Some(whole) = file.whole.take() else {
            continue;
        };
        let parts = written(document);
        let all = writer.trimmed_document(document, &whole.text);
        let size = used - char_len(&parts) + char_len(&all);
        if size > limit {
            continue;
        }
        used = size;
        parts_of.insert(document.gene_id.clone(), parts);
        document.content = whole.text;
        file.chars = whole.pieces.iter().map(|d| char_len(&d.content)).sum();
        file.pieces = whole.pieces;
    }
    parts_of
}

/// One document for each file among the chosen ones, the best file first. It
/// is the best piece found, with the matching parts of the whole file as its
/// text. The first `[budget] whole_top_files` also bring all their text,
/// unless it could never fit.
fn matching_parts(
    reader: &Reader<'_>,
    chosen: &[Document],
    query: &str,
    party: Option<&str>,
    now: f64,
    budget: usize,
    settings: &Budget,
) -> Result<(Vec<Document>, HashMap<String, FileParts>), StoreError> {
    /// A longer file gives only the pieces this near to one that was found.
    const REACH: usize = 20;
    let mut stored: HashMap<String, Vec<Document>> = HashMap::new();
    for document in documents_from(reader, chosen, party, now)? {
        let source = document.source_id.clone().unwrap_or_default();
        stored.entry(source).or_default().push(document);
    }
    // Pieces that do not say where they stand, or two in one place, are no
    // file that could be put together: a folder of notes under one name, say.
    stored.retain(|_, pieces| {
        let mut places = HashSet::new();
        let mut places_of = pieces.iter().map(|d| d.sequence_index);
        places_of.all(|place| place.is_some_and(|i| places.insert(i)))
    });
    let found: HashSet<&str> = chosen.iter().map(|d| d.gene_id.as_str()).collect();
    let mut groups: Vec<(Vec<Document>, Vec<usize>)> = Vec::new();
    let mut complete: Vec<Option<WholeFile>> = Vec::new();
    let place = |d: &Document| d.sequence_index.unwrap_or(0);
    let mut grouped: HashSet<String> = HashSet::new();
    for document in chosen {
        if grouped.contains(&document.gene_id) {
            continue;
        }
        let source = document.source_id.as_deref().unwrap_or_default();
        let mut pieces = stored.remove(source).unwrap_or_default();
        if !pieces.iter().any(|d| d.gene_id == document.gene_id) {
            pieces = vec![document.clone()];
        }
        let hits = |pieces: &[Document]| -> Vec<usize> {
            let is_hit = |i: &usize| found.contains(pieces[*i].gene_id.as_str());
            (0..pieces.len()).filter(is_hit).collect()
        };
        let size = || -> usize { pieces.iter().map(|d| char_len(&d.content)).sum() };
        let may_be_whole = (groups.len() as i64) < settings.whole_top_files
            && size() as i64 <= settings.context_max_chars;
        complete.push(may_be_whole.then(|| WholeFile {
            text: parts::rejoin(pieces.iter().map(|d| (d.content.as_str(), place(d)))).0,
            pieces: pieces.clone(),
        }));
        let near = hits(&pieces);
        let mut at = 0..;
        pieces.retain(|_| {
            let i = at.next().expect("endless");
            near.iter().any(|hit| hit.abs_diff(i) <= REACH)
        });
        let hits = hits(&pieces);
        grouped.extend(hits.iter().map(|i| pieces[*i].gene_id.clone()));
        groups.push((pieces, hits));
    }

    let joined: Vec<(String, Vec<Range<usize>>)> = groups
        .iter()
        .map(|(pieces, _)| parts::rejoin(pieces.iter().map(|d| (d.content.as_str(), place(d)))))
        .collect();
    let files: Vec<parts::File<'_>> = joined
        .iter()
        .zip(&groups)
        .map(|((text, spans), (_, hits))| {
            parts::File::new(text, hits.iter().map(|i| spans[*i].clone()).collect())
        })
        .collect();
    let picked = parts::choose(&files, query, budget);

    let (mut documents, mut made_of) = (Vec::new(), HashMap::new());
    let made = groups.into_iter().zip(&joined).zip(&picked).zip(complete);
    for ((((pieces, hits), (text, spans)), parts), mut whole) in made {
        let has_text = |i: usize| {
            let piece = &spans[i];
            parts
                .iter()
                .any(|p| p.start < piece.end && p.end > piece.start)
        };
        let rank = |id: &str| chosen.iter().position(|d| d.gene_id == id);
        let chars = pieces.iter().map(|d| char_len(&d.content)).sum();
        let mut kept: Vec<Document> = pieces
            .into_iter()
            .enumerate()
            .filter(|(i, _)| hits.contains(i) || has_text(*i))
            .map(|(_, d)| d)
            .collect();
        let found_first = |d: &Document| rank(&d.gene_id).unwrap_or(usize::MAX);
        kept.sort_by_key(found_first);
        if let Some(whole) = &mut whole {
            whole.pieces.sort_by_key(found_first);
        }
        let mut document = kept[0].clone();
        document.content = parts::render(text, parts);
        let file = FileParts {
            pieces: kept,
            chars,
            whole,
        };
        made_of.insert(document.gene_id.clone(), file);
        documents.push(document);
    }
    Ok((documents, made_of))
}

/// A line for each document the session already has, as `sent` finds. When that
/// cannot be looked up, it gets every document in full.
fn stubs(
    reader: &Reader<'_>,
    session: &str,
    documents: &[Document],
    now: f64,
    canonical: bool,
    sent: impl Fn(&Document) -> Result<Option<f64>, StoreError>,
) -> HashMap<String, String> {
    let conn = reader.connection();
    let find = || -> Result<_, StoreError> {
        let mut found = HashMap::new();
        for document in documents {
            let id = &document.gene_id;
            if let Some(at) = sent(document)? {
                let queries = queries_since(conn, session, at)?;
                found.insert(id.clone(), stub(id, queries, now - at, canonical));
            }
        }
        Ok(found)
    };
    find().unwrap_or_else(|e| {
        log::warn!("could not look up what a session already has: {e}");
        HashMap::new()
    })
}

/// Takes a quarter off the first of the longest texts. `false` when none can
/// be shortened any more. A file that comes whole stays so.
fn shorten_longest(blocks: &mut [Block], canonical: bool) -> bool {
    const LEAST: usize = 280;
    const MARK: &str = " ...[budget-trimmed]";
    const CLOSE: &str = "\n</DOCUMENT>";
    let lengths: Vec<usize> = blocks.iter().map(|b| char_len(b.counted())).collect();
    let longest = lengths.iter().copied().max().unwrap_or(0);
    let at = lengths.iter().position(|l| *l == longest).unwrap_or(0);
    if longest <= LEAST {
        return false;
    }
    let text = blocks[at].counted();
    let target = LEAST.max((longest as f64 * 0.75) as usize);
    let closes = canonical && text.ends_with(CLOSE);
    let (suffix, least) = if closes {
        // The opening tag must survive.
        let opening = text.find(">\n").map_or(0, |i| char_len(&text[..i]) + 2);
        (CLOSE, opening)
    } else {
        ("", 1)
    };
    let keep = target
        .saturating_sub(char_len(MARK) + char_len(suffix))
        .max(least);
    let head = pytext::rstrip(char_prefix(text, keep));
    let shorter = format!("{head}{MARK}{suffix}");
    if canonical && char_len(&shorter) >= longest {
        return false;
    }
    match &mut blocks[at].counts_as {
        Some(parts) => *parts = shorter,
        None => blocks[at].text = shorter,
    }
    true
}

/// Puts documents into their tags.
struct Writer<'a> {
    canonical: bool,
    neutralize: bool,
    anchors: &'a [String],
}

impl Writer<'_> {
    /// ` src="..." facts="..."`, each only when there is something to say.
    fn attributes(&self, document: &Document, escape: fn(&str) -> String) -> String {
        let source = document.source_id.as_deref().unwrap_or_default();
        let source = shorten_path(source, self.anchors);
        let first: Vec<&str> = document
            .key_values
            .iter()
            .take(5)
            .map(String::as_str)
            .collect();
        let mut out = String::new();
        if !source.is_empty() {
            out += &format!(" src=\"{}\"", escape(&source));
        }
        if !document.key_values.is_empty() {
            out += &format!(" facts=\"{}\"", escape(&first.join(" ")));
        }
        out
    }

    /// The legacy wrapper around a trimmed text; attributes are not escaped.
    fn plain_wrapper(&self, document: &Document, body: &str) -> String {
        let attributes = self.attributes(document, str::to_string);
        format!("<GENE{attributes}>\n{body}\n</GENE>")
    }

    fn defused(&self, text: &str) -> String {
        match (self.neutralize, self.canonical) {
            (false, _) => text.to_string(),
            (true, true) => neutralize_markup(text),
            (true, false) => text.replace("<cymatix:", "&lt;cymatix:"),
        }
    }

    /// A document with this much of its text, as it will be delivered.
    fn trimmed_document(&self, document: &Document, body: &str) -> String {
        match self.canonical {
            true => self.trimmed(document, body),
            false => self.trimmed(document, &self.plain_wrapper(document, body)),
        }
    }

    /// A trimmed document, ready to deliver.
    fn trimmed(&self, document: &Document, text: &str) -> String {
        // An empty text falls back to the summary, then to the start.
        let start;
        let text = if !text.is_empty() {
            text
        } else if !document.complement.is_empty() {
            &document.complement
        } else {
            start = compress_text(&document.content, 500, &[]);
            &start
        };
        let text = self.defused(text);
        if !self.canonical {
            return text;
        }
        let attributes = self.attributes(document, html_escape);
        format!("<DOCUMENT{attributes}>\n{text}\n</DOCUMENT>")
    }

    /// A document with all its text.
    fn whole(&self, document: &Document) -> String {
        let tag = if self.canonical { "DOCUMENT" } else { "GENE" };
        let mut attributes = self.attributes(document, html_escape);
        if document.key_values.iter().take(5).all(String::is_empty)
            && document.key_values.len() == 1
        {
            attributes = attributes.replace(" facts=\"\"", "");
        }
        let body = self.defused(&document.content);
        format!("<{tag}{attributes}>\n{body}\n</{tag}>")
    }
}

/// All documents from the same sources that the party may see
/// (`get_source_documents`).
pub(crate) fn documents_from(
    reader: &Reader<'_>,
    seeds: &[Document],
    party: Option<&str>,
    now: f64,
) -> Result<Vec<Document>, StoreError> {
    let mut sources: Vec<String> = seeds
        .iter()
        .filter_map(|d| d.source_id.clone())
        .filter(|s| !s.is_empty())
        .collect();
    sources.sort();
    sources.dedup();
    let party = party.filter(|_| reader.features().has_table("gene_attribution"));
    let clause = match party {
        Some(_) => {
            " AND (gene_id IN (SELECT gene_id FROM gene_attribution WHERE party_id = ?) \
             OR gene_id NOT IN (SELECT gene_id FROM gene_attribution))"
        }
        None => "",
    };
    let mut found = Vec::new();
    for batch in sources.chunks(400) {
        let sql = format!(
            "SELECT * FROM genes WHERE chromatin < 2 AND source_id IN ({}){clause}",
            placeholders(batch.len())
        );
        let params = batch.iter().map(String::as_str).chain(party);
        let params = params.map(|p| Sql::Text(p.to_string()));
        let mut statement = reader.connection().prepare(&sql)?;
        let mut rows = statement.query(params_from_iter(params))?;
        while let Some(row) = rows.next()? {
            if let Ok(document) = Document::from_row(row, now) {
                found.push(document);
            }
        }
    }
    reader.keep_visible(&mut found, |document| &document.gene_id)?;
    found.sort_by(|a, b| {
        let key = |d: &Document| (d.source_id.clone(), d.sequence_index.unwrap_or(0));
        key(a).cmp(&key(b)).then_with(|| a.gene_id.cmp(&b.gene_id))
    });
    Ok(found)
}
