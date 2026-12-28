//! The padding that lines up the columns of a markdown table, taken out before
//! a text is cut. `[ingestion] squeeze_tables` uses it.
//!
//! Tools that turn PDFs into markdown fill every cell up to the width of its
//! column. The spaces take room in the pieces and in the answers, and they say
//! nothing.

use std::borrow::Cow;

/// The text with one space on each side of a cell, and three dashes in the
/// cells below the head. Only tables change: a head, the line of dashes, and
/// the rows below, each line beginning with `|`. Code blocks and the space
/// inside a cell stay.
pub fn squeeze(text: &str) -> Cow<'_, str> {
    let lines: Vec<&str> = text.split_inclusive('\n').collect();
    let mut out = String::new();
    let (mut fence, mut in_table, mut changed) = (None, false, false);
    for (at, &line) in lines.iter().enumerate() {
        let was_open = fence.is_some();
        fence = after(fence, line);
        let is_row = !was_open && fence.is_none() && is_row(line);
        in_table = is_row && (in_table || lines.get(at + 1).is_some_and(|next| is_rule(next)));
        if in_table {
            let row = squeeze_row(line);
            changed |= row != line;
            out.push_str(&row);
        } else {
            out.push_str(line);
        }
    }
    match changed {
        true => Cow::Owned(out),
        false => Cow::Borrowed(text),
    }
}

/// The code block that is open after this line: its mark, and how long.
fn after(open: Option<(char, usize)>, line: &str) -> Option<(char, usize)> {
    let Some(line) = outside_code(line) else {
        return open;
    };
    let mark = line.chars().next().filter(|c| matches!(c, '`' | '~'));
    let long = mark.map_or(0, |mark| line.chars().take_while(|&c| c == mark).count());
    match (open, mark) {
        (None, Some(mark)) if long >= 3 && !(mark == '`' && line[long..].contains('`')) => {
            Some((mark, long))
        }
        (Some((with, least)), Some(mark))
            if mark == with && long >= least && line[long..].trim().is_empty() =>
        {
            None
        }
        _ => open,
    }
}

/// The line without its indent. From four spaces on it is code.
fn outside_code(line: &str) -> Option<&str> {
    let rest = line.trim_start_matches(' ');
    (line.len() - rest.len() < 4).then_some(rest)
}

fn is_row(line: &str) -> bool {
    outside_code(line).is_some_and(|line| line.starts_with('|'))
}

/// `|---|:--:|`, the line below the head.
fn is_rule(line: &str) -> bool {
    let inner = line.trim().strip_prefix('|');
    is_row(line)
        && inner.is_some_and(|inner| {
            let inner = inner.strip_suffix('|').unwrap_or(inner);
            inner.split('|').all(|cell| dashes(cell.trim()).is_some())
        })
}

/// The dashes of a cell below the head, without the colons at its ends.
fn dashes(cell: &str) -> Option<&str> {
    let inner = cell.strip_prefix(':').unwrap_or(cell);
    let inner = inner.strip_suffix(':').unwrap_or(inner);
    (!inner.is_empty() && inner.bytes().all(|b| b == b'-')).then_some(inner)
}

fn squeeze_row(line: &str) -> String {
    let body = line.trim_end_matches(['\r', '\n']);
    let is_rule = is_rule(line);
    let mut out = String::with_capacity(line.len());
    for (at, cell) in cells(body).into_iter().enumerate() {
        if at == 0 {
            // The indent, before the first `|`.
            out.push_str(cell);
            continue;
        }
        out.push('|');
        let inner = cell.trim_matches(' ');
        if cell.starts_with(' ') {
            out.push(' ');
        }
        match dashes(inner) {
            Some(long) if is_rule && long.len() > 3 => {
                out.push_str(&inner.replacen(long, "---", 1))
            }
            _ => out.push_str(inner),
        }
        if cell.ends_with(' ') && !inner.is_empty() {
            out.push(' ');
        }
    }
    out.push_str(&line[body.len()..]);
    out
}

/// The text between the `|` of a line. `\|` is part of a cell.
fn cells(line: &str) -> Vec<&str> {
    let (mut out, mut start, mut escaped) = (Vec::new(), 0, false);
    for (at, c) in line.char_indices() {
        if c == '|' && !escaped {
            out.push(&line[start..at]);
            start = at + 1;
        }
        escaped = c == '\\' && !escaped;
    }
    out.push(&line[start..]);
    out
}
