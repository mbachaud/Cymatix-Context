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
/// A table up to this size is never cut.
const TABLE: usize = 1500;
/// At most this much of the top of a longer one goes along with its rows.
const HEAD: usize = 250;
/// A line up to this size can be a heading or the label of a row.
const LABEL: usize = 100;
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
    /// The top of the table these rows are from.
    head: Range<usize>,
    words: HashSet<String>,
    score: f64,
}

/// Which parts of the files, best file first, go into `budget` characters.
/// The start of every file and the best part of every hit go in regardless.
pub fn choose(files: &[File<'_>], question: &str, budget: usize) -> Vec<Vec<Range<usize>>> {
    let asked: HashSet<String> = stems(question).collect();
    let mut parts: Vec<Part> = Vec::new();
    for (file, f) in files.iter().enumerate() {
        parts.extend(split(f.text).into_iter().map(|(span, head)| {
            Part {
                file,
                head,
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
    // Takes all of these parts of one file, or none.
    let mut take = |which: &[usize], budget: usize| -> bool {
        let new: Vec<usize> = which.iter().copied().filter(|i| !taken[*i]).collect();
        let Some(file) = new.first().map(|i| parts[*i].file) else {
            return true;
        };
        let text = files[file].text;
        // The start is in already, and the top of a table may be.
        let start = chosen[file][0].end;
        let after = |s: &Range<usize>| s.start.max(start).min(s.end)..s.end;
        let mut spans: Vec<Range<usize>> = new.iter().map(|i| after(&parts[*i].span)).collect();
        if let [one] = new[..] {
            let head = after(&parts[one].head);
            spans.extend(Some(head).filter(|h| !chosen[file].contains(h)));
        }
        let size: usize = spans.iter().map(|s| char_len(&text[s.clone()])).sum();
        let fits = used + size <= budget;
        if fits {
            used += size;
            new.iter().for_each(|i| taken[*i] = true);
            chosen[file].extend(spans);
        }
        fits
    };
    // Equal scores go by the order of the files, then by their text.
    let mut order: Vec<usize> = (0..parts.len()).collect();
    order.sort_by(|a, b| parts[*b].score.total_cmp(&parts[*a].score));
    for (file, f) in files.iter().enumerate() {
        for hit in &f.hits {
            let inside =
                |p: &Part| p.file == file && p.span.start < hit.end && p.span.end > hit.start;
            if let Some(best) = order.iter().find(|i| inside(&parts[**i])) {
                take(&[*best], usize::MAX);
            }
        }
    }
    // A file no longer than one piece, such as a page, is not worth a gap.
    let short: Vec<Vec<usize>> = files
        .iter()
        .enumerate()
        .map(|(file, f)| match char_len(f.text) <= BLOCK_CHARS {
            true => (0..parts.len())
                .filter(|i| parts[*i].file == file)
                .collect(),
            false => Vec::new(),
        })
        .collect();
    for i in order {
        let whole = &short[parts[i].file];
        if whole.is_empty() || !take(whole, budget) {
            take(&[i], budget);
        }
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

/// Cuts a text into parts. With each comes the top of the table it is from,
/// or nothing.
fn split(text: &str) -> Vec<(Range<usize>, Range<usize>)> {
    let (mut out, mut at) = (Vec::new(), 0);
    for table in tables(text) {
        split_plain(text, at..table.start, &mut out);
        at = table.end;
        if char_len(&text[table.clone()]) <= TABLE {
            out.push((table.clone(), table.end..table.end));
            continue;
        }
        let first = out.len();
        split_plain(text, table.clone(), &mut out);
        // Not more than the first part, or it would be sent twice.
        let most = out[first].0.end - table.start;
        let top = char_prefix(&text[table.clone()], HEAD).len().min(most);
        let top = text[table.start..table.start + top].rfind('\n');
        let top = table.start..table.start + top.map_or(0, |n| n + 1);
        for (_, head) in &mut out[first + 1..] {
            *head = top.clone();
        }
    }
    split_plain(text, at..text.len(), &mut out);
    out
}

/// Cuts at the end of a line or a sentence where there is one in the second
/// half of a part, but not between a heading and what it is about.
fn split_plain(text: &str, within: Range<usize>, out: &mut Vec<(Range<usize>, Range<usize>)>) {
    let mut at = within.start;
    while at < within.end {
        let rest = &text[at..within.end];
        let mut end = char_prefix(rest, PART).len();
        if end < rest.len() {
            let half = char_prefix(rest, PART / 2).len();
            end = last_break(&rest[half..end]).map_or(end, |n| half + n);
            end = before_heading(&rest[..end])
                .filter(|n| *n >= half)
                .unwrap_or(end);
        }
        out.push((at..at + end, at..at));
        at += end;
    }
}

/// Where the heading starts that `text` ends with.
fn before_heading(text: &str) -> Option<usize> {
    let body = text.trim_end();
    if !text[body.len()..].contains('\n') {
        return None;
    }
    let start = body.rfind('\n')? + 1;
    let line = &body[start..];
    let is_heading = line.starts_with('#') || line.ends_with(':');
    (is_heading && char_len(line) <= LABEL).then_some(start)
}

/// The tables of a text: lines with figures or cells, with the short lines
/// between and above them. Pages of a PDF have no other marks, and some have
/// each cell on a line of its own.
fn tables(text: &str) -> Vec<Range<usize>> {
    let mut out: Vec<Range<usize>> = Vec::new();
    let (mut rows, mut run, mut at) = (0, 0..0, 0);
    let mut before = 0..0;
    let mut close = |run: &Range<usize>, rows: usize| {
        if rows >= 3 {
            out.push(run.clone());
        }
    };
    for line in text.split_inclusive('\n') {
        let span = at..at + line.len();
        at = span.end;
        let line = line.trim();
        let row = is_row(line);
        if row || is_label(line) {
            if run.is_empty() {
                // A sentence that ends in a colon says what the table is.
                let leads_in = text[before.clone()].trim_end().ends_with(':');
                let short = char_len(&text[before.clone()]) <= 2 * LABEL;
                run = if leads_in && short {
                    before.clone()
                } else {
                    span.clone()
                };
            }
            run.end = span.end;
            rows += usize::from(row);
        } else {
            close(&run, rows);
            (rows, run) = (0, 0..0);
            before = span;
        }
    }
    close(&run, rows);
    out
}

/// A line of cells: between bars, or for the most part figures.
fn is_row(line: &str) -> bool {
    if line.matches('|').count() >= 2 {
        return true;
    }
    let is_figure = |w: &str| {
        w.contains(|c: char| c.is_ascii_digit()) && !w.contains(|c: char| c.is_alphabetic())
    };
    let words = line.split_whitespace().count();
    let figures = line.split_whitespace().filter(|w| is_figure(w)).count();
    let ends_in_one = line.split_whitespace().next_back().is_some_and(is_figure);
    ends_in_one && (figures == words || (figures >= 2 && figures * 5 >= words))
}

/// A line that can be the name of a row or a column, or the title.
fn is_label(line: &str) -> bool {
    char_len(line) <= LABEL && !line.ends_with(['.', '!', '?', ';', ','])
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
