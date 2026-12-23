//! Python's text and number behaviour, where Rust's own differs or could.
//!
//! Lengths and positions are characters, as in Python, never bytes. Expected
//! results are recorded from Python by `scripts/parity/text_vectors.py`.

use std::sync::LazyLock;

use regex::Regex;

/// `str.lower()`. Both languages follow Unicode, final sigma included.
pub fn lower(s: &str) -> String {
    s.to_lowercase()
}

/// `str.isspace()` for one character. Python also counts the four ASCII
/// separators `\x1c` to `\x1f`, which Unicode's White_Space leaves out.
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)
}

/// `str.strip()`
pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// `str.rstrip()`
pub fn rstrip(s: &str) -> &str {
    s.trim_end_matches(is_space)
}

/// `str.strip(chars)`
pub fn strip_chars<'a>(s: &'a str, chars: &str) -> &'a str {
    s.trim_matches(|c| chars.contains(c))
}

/// `str.split()`
pub fn split_ws(s: &str) -> Vec<&str> {
    s.split(is_space).filter(|w| !w.is_empty()).collect()
}

fn is_line_end(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r' | '\x0b' | '\x0c' | '\x1c'..='\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}'
    )
}

/// `str.splitlines(keepends=True)`
pub fn splitlines_keep(s: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut rest = s;
    while let Some((at, c)) = rest.char_indices().find(|&(_, c)| is_line_end(c)) {
        let end = if rest[at..].starts_with("\r\n") {
            at + 2
        } else {
            at + c.len_utf8()
        };
        let (line, after) = rest.split_at(end);
        lines.push(line);
        rest = after;
    }
    if !rest.is_empty() {
        lines.push(rest);
    }
    lines
}

/// `str.splitlines()`
pub fn splitlines(s: &str) -> Vec<&str> {
    let bare = |line: &'_ str| -> usize {
        match line.strip_suffix("\r\n") {
            Some(text) => text.len(),
            None => line.strip_suffix(is_line_end).unwrap_or(line).len(),
        }
    };
    splitlines_keep(s)
        .into_iter()
        .map(|line| &line[..bare(line)])
        .collect()
}

/// `len(s)`
pub fn char_len(s: &str) -> usize {
    s.chars().count()
}

/// `s[:n]`
pub fn char_prefix(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((end, _)) => &s[..end],
        None => s,
    }
}

/// `round(x, digits)`: the nearest decimal, exact ties to the even digit.
pub fn round_to(x: f64, digits: usize) -> f64 {
    if !x.is_finite() {
        return x;
    }
    fmt_fixed(x, digits)
        .parse()
        .expect("a formatted float parses")
}

/// `f"{x:.2f}"` with `digits` places, for finite numbers.
pub fn fmt_fixed(x: f64, digits: usize) -> String {
    format!("{x:.digits$}")
}

/// `repr(x)`, which `json.dumps` also writes, for finite numbers.
pub fn repr_f64(x: f64) -> String {
    if x == 0.0 {
        return if x.is_sign_negative() { "-0.0" } else { "0.0" }.to_string();
    }
    // Both languages print the shortest digits that read back as `x`; only
    // the layout differs.
    let shortest = format!("{x:e}");
    let (mantissa, exponent) = shortest.split_once('e').expect("exponent form");
    let exponent: i32 = exponent.parse().expect("a whole exponent");
    if (-4..16).contains(&exponent) {
        let plain = format!("{x}");
        if plain.contains('.') {
            plain
        } else {
            plain + ".0"
        }
    } else {
        let sign = if exponent < 0 { '-' } else { '+' };
        format!("{mantissa}e{sign}{:02}", exponent.abs())
    }
}

/// `html.escape(s, quote=True)`
pub fn html_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#x27;"),
            _ => out.push(c),
        }
    }
    out
}

/// `sum()` over floats. Since Python 3.12 it carries the rounding error along
/// (Neumaier's method) and adds it at the end.
pub fn py_sum(xs: impl IntoIterator<Item = f64>) -> f64 {
    let (mut total, mut lost) = (0.0f64, 0.0f64);
    for x in xs {
        let next = total + x;
        lost += if total.abs() >= x.abs() {
            (total - next) + x
        } else {
            (x - next) + total
        };
        total = next;
    }
    if lost != 0.0 && lost.is_finite() {
        total + lost
    } else {
        total
    }
}

/// `accel._PUNCT_SET`
const PUNCTUATION: &str = "{}[]()<>|\\/@#$%^&*+=~`\"':;,!?.-_";

/// `accel.estimate_tokens`
pub fn estimate_tokens(s: &str) -> i64 {
    let (mut n, mut breaks, mut punct) = (0i64, 0i64, 0i64);
    for c in s.chars() {
        n += 1;
        if c == ' ' || c == '\n' {
            breaks += 1;
        } else if c.is_ascii() && PUNCTUATION.contains(c) {
            punct += 1;
        }
    }
    if n == 0 {
        return 0;
    }
    if n < 20 {
        return (n / 4).max(1);
    }
    let words = (breaks + 1) as f64;
    let mean_length = (n - breaks) as f64 / words;
    let long_words = (mean_length - 5.0).max(0.0) * 0.15 * words;
    let tokens = words + punct as f64 * 0.5 + long_words;
    (n / 6).max((tokens as i64).min(n / 2))
}

/// Underscores may only stand between digits.
fn without_underscores(s: &str) -> Option<String> {
    let s = strip(s);
    let misplaced = s.starts_with('_') || s.ends_with('_') || s.contains("__");
    (!misplaced).then(|| s.replace('_', ""))
}

/// `int(s)`, or `None` where Python raises.
pub fn parse_int(s: &str) -> Option<i64> {
    without_underscores(s)?.parse().ok()
}

/// `float(s)`, or `None` where Python raises.
pub fn parse_float(s: &str) -> Option<f64> {
    without_underscores(s)?.parse().ok()
}

/// Whether `\w` matches: a letter, a number or an underscore. Rust's own `\w`
/// also counts combining marks.
pub fn is_word(c: char) -> bool {
    static LETTER_OR_NUMBER: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^[\p{L}\p{N}]$").expect("a valid pattern"));
    if c.is_ascii() {
        return c.is_ascii_alphanumeric() || c == '_';
    }
    LETTER_OR_NUMBER.is_match(c.encode_utf8(&mut [0; 4]))
}
