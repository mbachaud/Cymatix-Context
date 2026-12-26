//! Files put together again from their stored pieces, and the parts of them
//! that match the question. `[budget] matching_parts` uses both.
//!
//! The other way to fit an answer into its budget cuts every piece at the same
//! length. That drops an answer that stands below the cut, and a table whose
//! rows ingest put into the next piece.

use std::collections::{HashMap, HashSet};
use std::ops::Range;

use crate::chunk::BLOCK_CHARS;
use crate::companions::{unescape, STOP_WORDS};
use crate::pytext::{char_len, char_prefix, lower};

/// Stands where text was left out.
pub const GAP: &str = "\n[...]\n";

/// About the size of one part, in characters.
const PART: usize = 600;
/// The start of a file always goes along: it says what the file is.
const START: usize = 300;
/// How much of its better neighbour's score a part gets.
const NEIGHBOUR: f64 = 0.4;

/// Pieces with their place in the file, in that order, as one text. Also says
/// where in the text each piece is.
pub fn rejoin<'a>(pieces: impl IntoIterator<Item = (&'a str, i64)>) -> (String, Vec<Range<usize>>) {
    let (mut text, mut spans) = (String::new(), Vec::new());
    let mut last: Option<(&str, i64)> = None;
    for (piece, index) in pieces {
        text.push_str(match last {
            None => "",
            Some((_, before)) if index != before + 1 => GAP,
            // Ingest cut a long passage right here.
            Some((before, _)) if char_len(before) == BLOCK_CHARS => "",
            // It cut between paragraphs or definitions, and left the gap out.
            Some(_) => "\n\n",
        });
        let start = text.len();
        text.push_str(piece);
        spans.push(start..text.len());
        last = Some((piece, index));
    }
    (text, spans)
}

/// One file the search found.
pub struct File<'a> {
    text: &'a str,
    /// Where the pieces stand that the search found.
    hits: Vec<Range<usize>>,
}

impl<'a> File<'a> {
    pub fn new(text: &'a str, hits: Vec<Range<usize>>) -> Self {
        Self { text, hits }
    }
}

struct Part {
    file: usize,
    span: Range<usize>,
    words: HashSet<String>,
    score: f64,
}

/// Which parts of the files, best file first, go into `budget` characters.
/// The start of every file and the best part of every hit go in regardless.
pub fn choose(files: &[File<'_>], question: &str, budget: usize) -> Vec<Vec<Range<usize>>> {
    let asked: HashSet<String> = stems(question).collect();
    let mut parts: Vec<Part> = Vec::new();
    for (file, f) in files.iter().enumerate() {
        parts.extend(split(f.text).into_iter().map(|span| {
            Part {
                file,
                words: stems(&f.text[span.clone()])
                    .filter(|w| asked.contains(w))
                    .collect(),
                span,
                score: 0.0,
            }
        }));
    }
    score(&mut parts);

    let mut chosen: Vec<Vec<Range<usize>>> = files
        .iter()
        .map(|f| std::iter::once(0..char_prefix(f.text, START).len()).collect())
        .collect();
    let mut used: usize = files
        .iter()
        .zip(&chosen)
        .map(|(f, spans)| char_len(&f.text[spans[0].clone()]))
        .sum();
    let mut taken = vec![false; parts.len()];
    let mut take = |i: usize, budget: usize| {
        let part = &parts[i];
        // The start is in already.
        let start = part.span.start.max(chosen[part.file][0].end);
        let new = start.min(part.span.end)..part.span.end;
        let size = char_len(&files[part.file].text[new.clone()]);
        if !taken[i] && used + size <= budget {
            taken[i] = true;
            used += size;
            chosen[part.file].push(new);
        }
    };
    // Equal scores go by the order of the files, then by their text.
    let mut order: Vec<usize> = (0..parts.len()).collect();
    order.sort_by(|a, b| parts[*b].score.total_cmp(&parts[*a].score));
    for (file, f) in files.iter().enumerate() {
        for hit in &f.hits {
            let inside =
                |p: &Part| p.file == file && p.span.start < hit.end && p.span.end > hit.start;
            if let Some(best) = order.iter().find(|i| inside(&parts[**i])) {
                take(*best, usize::MAX);
            }
        }
    }
    for i in order {
        take(i, budget);
    }
    for spans in &mut chosen {
        merge(spans);
    }
    chosen
}

/// The chosen parts of a file as text.
pub fn render(text: &str, spans: &[Range<usize>]) -> String {
    let parts: Vec<&str> = spans.iter().map(|s| &text[s.clone()]).collect();
    let mut out = parts.join(GAP);
    if spans.last().is_some_and(|last| last.end < text.len()) {
        out.push_str(GAP.trim_end());
    }
    out
}

/// Rare words of the question count most, and files found first a little more.
fn score(parts: &mut [Part]) {
    let mut seen: HashMap<&str, usize> = HashMap::new();
    for word in parts.iter().flat_map(|p| &p.words) {
        *seen.entry(word).or_default() += 1;
    }
    let count = parts.len() as f64;
    let mut weights: Vec<(&str, f64)> = seen
        .into_iter()
        .map(|(word, n)| (word, (1.0 + count / n as f64).ln()))
        .collect();
    // Always summed in one order, so that the last bit is always the same.
    weights.sort_unstable_by(|a, b| a.0.cmp(b.0));
    let own: Vec<f64> = parts
        .iter()
        .map(|p| {
            let words = weights.iter().filter(|(word, _)| p.words.contains(*word));
            words.map(|(_, weight)| weight).sum()
        })
        .collect();
    let of = |i: Option<usize>, file: usize| match i {
        Some(i) if parts.get(i).is_some_and(|p| p.file == file) => own[i],
        _ => 0.0,
    };
    let scores: Vec<f64> = parts
        .iter()
        .enumerate()
        .map(|(i, p)| {
            let beside = of(i.checked_sub(1), p.file).max(of(Some(i + 1), p.file));
            (own[i] + NEIGHBOUR * beside) * (1.0 + 1.0 / (1 + p.file) as f64)
        })
        .collect();
    for (part, score) in parts.iter_mut().zip(scores) {
        part.score = score;
    }
}

/// Cuts a text into parts, at the end of a line or a sentence where there is
/// one in the second half of the part.
fn split(text: &str) -> Vec<Range<usize>> {
    let (mut out, mut at) = (Vec::new(), 0);
    while at < text.len() {
        let rest = &text[at..];
        let mut end = char_prefix(rest, PART).len();
        if end < rest.len() {
            let half = char_prefix(rest, PART / 2).len();
            end = last_break(&rest[half..end]).map_or(end, |n| half + n);
        }
        out.push(at..at + end);
        at += end;
    }
    out
}

/// Where the last line or sentence of `text` ends. `\n` in the text of a JSON
/// file ends a line too.
fn last_break(text: &str) -> Option<usize> {
    let marks = ["\n", "\\n", ". ", "! ", "? "];
    let ends = marks
        .iter()
        .filter_map(|m| text.rfind(m).map(|i| i + m.len()));
    ends.max()
}

/// Sorts the spans and makes those that touch one.
fn merge(spans: &mut Vec<Range<usize>>) {
    spans.retain(|s| !s.is_empty());
    spans.sort_by_key(|s| s.start);
    let mut out: Vec<Range<usize>> = Vec::with_capacity(spans.len());
    for span in spans.drain(..) {
        match out.last_mut() {
            Some(last) if span.start <= last.end => last.end = last.end.max(span.end),
            _ => out.push(span),
        }
    }
    *spans = out;
}

/// The words that say something, cut short so that `deploys` finds `deploy`.
fn stems(text: &str) -> impl Iterator<Item = String> {
    let text = lower(&unescape(text));
    let words: Vec<String> = text
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| char_len(w) > 1 && !STOP_WORDS.contains(w))
        .map(|w| char_prefix(w, 7).to_string())
        .collect();
    words.into_iter()
}
