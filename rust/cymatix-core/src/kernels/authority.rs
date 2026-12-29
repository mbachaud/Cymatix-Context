//! Authority boost kernel: port of `_authority_row_boost` in
//! `cymatix_context/knowledge_store.py` (selectivity-off path only).
//!
//! Decided natively only when exact parity is certain:
//! * source path: ASCII only (Python `str.lower` and Rust ASCII lowercasing
//!   agree there; Unicode case mapping differs, e.g. final sigma);
//! * promoter: the compact `{"domains":[...]` prefix whose captured list is
//!   ASCII, escape-free and a plain list of strings;
//! * epigenetics: the `{"created_at":<number>[,}]` prefix with ASCII digits.
//!
//! Anything else is `None` and the Python reference decides it, including
//! every case where Python would fall back to a pydantic model parse.

/// One column value as seen from Python.
#[derive(Clone, Copy, Debug)]
pub enum Col<'a> {
    /// `None` (falsy in Python, same as the empty string here).
    Missing,
    Text(&'a str),
    /// Any non-`str` value, or a string Rust cannot borrow as UTF-8.
    Other,
}

/// `Some(true/false)` = decided, `None` = let Python decide.
type Dec = Option<bool>;

fn source_hit(source: &str, terms: &[String]) -> Dec {
    if source.is_empty() {
        return Some(false);
    }
    if !source.is_ascii() {
        return None;
    }
    let lower = source.to_ascii_lowercase();
    Some(terms.iter().any(|t| lower.contains(t.as_str())))
}

/// JSON whitespace, as accepted by both orjson and the stdlib parser.
fn is_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r')
}

/// Parse `g` as the inside of a JSON array of escape-free strings.
/// `None` for anything else (numbers, trailing comma, control chars...).
fn parse_str_list(g: &str) -> Option<Vec<&str>> {
    let b = g.as_bytes();
    let n = b.len();
    let mut i = 0;
    let skip = |mut i: usize| {
        while i < n && is_ws(b[i]) {
            i += 1;
        }
        i
    };
    let mut out = Vec::new();
    i = skip(i);
    if i == n {
        return Some(out);
    }
    loop {
        if i >= n || b[i] != b'"' {
            return None;
        }
        i += 1;
        let start = i;
        while i < n && b[i] != b'"' {
            if b[i] < 0x20 {
                return None; // control chars are invalid in JSON strings
            }
            i += 1;
        }
        if i == n {
            return None;
        }
        out.push(&g[start..i]);
        i = skip(i + 1);
        if i == n {
            return Some(out);
        }
        if b[i] != b',' {
            return None;
        }
        i = skip(i + 1);
    }
}

const DOMAINS_PREFIX: &str = "{\"domains\":[";

fn domain_hit(prom: &str, terms: &[String]) -> Dec {
    if prom.is_empty() {
        return Some(false);
    }
    // Python: _DOMAINS_RE.match, else a model parse -> undecided here.
    let rest = prom.strip_prefix(DOMAINS_PREFIX)?;
    let g = &rest[..rest.find(']')?];
    if !g.is_ascii() || g.contains('\\') {
        return None;
    }
    let gl = g.to_ascii_lowercase();
    if !terms.iter().any(|t| gl.contains(t.as_str())) {
        return Some(false);
    }
    let doms = parse_str_list(g)?;
    let top: Vec<String> = doms
        .iter()
        .take(3)
        .map(|d| d.to_ascii_lowercase())
        .collect();
    Some(terms.iter().any(|t| top.iter().any(|d| d == t)))
}

const CREATED_PREFIX: &str = "{\"created_at\":";

fn digits(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && b[i].is_ascii_digit() {
        i += 1;
    }
    i
}

/// Port of `\{"created_at":(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)[,}]` with
/// ASCII digits. Greedy scanning equals the regex: no backtrack can make the
/// trailing `[,}]` match once the greedy scan fails.
pub fn created_at(epi: &str) -> Option<f64> {
    let rest = epi.strip_prefix(CREATED_PREFIX)?;
    let b = rest.as_bytes();
    let mut i = 0;
    if i < b.len() && b[i] == b'-' {
        i += 1;
    }
    let j = digits(b, i);
    if j == i {
        return None;
    }
    i = j;
    if i + 1 < b.len() && b[i] == b'.' && b[i + 1].is_ascii_digit() {
        i = digits(b, i + 1);
    }
    if i < b.len() && (b[i] == b'e' || b[i] == b'E') {
        let mut k = i + 1;
        if k < b.len() && (b[k] == b'+' || b[k] == b'-') {
            k += 1;
        }
        let m = digits(b, k);
        if m > k {
            i = m;
        }
    }
    if i < b.len() && (b[i] == b',' || b[i] == b'}') {
        rest[..i].parse::<f64>().ok()
    } else {
        None
    }
}

fn recency_hit(epi: &str, now: f64, window: f64) -> Dec {
    if epi.is_empty() {
        return Some(false);
    }
    let c = created_at(epi)?;
    if c > 0.0 {
        let age = now - c;
        return Some(0.0 < age && age < window);
    }
    Some(false)
}

/// Boost for one row, or `None` when Python must decide it.
pub fn row_boost(
    source: Col,
    promoter: Col,
    epi: Col,
    terms: &[String],
    now: f64,
    window: f64,
) -> Option<f64> {
    fn text(c: Col<'_>) -> Option<&str> {
        match c {
            Col::Missing => Some(""),
            Col::Text(t) => Some(t),
            Col::Other => None,
        }
    }
    let src = source_hit(text(source)?, terms)?;
    let dom = domain_hit(text(promoter)?, terms)?;
    let rec = recency_hit(text(epi)?, now, window)?;
    // Same summation order as the Python reference.
    let mut boost = 0.0;
    if src {
        boost += 2.0;
    }
    if dom {
        boost += 1.5;
    }
    if rec {
        boost += 0.5;
    }
    Some(boost)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn t(v: &[&str]) -> Vec<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn str_list() {
        assert_eq!(parse_str_list(""), Some(vec![]));
        assert_eq!(parse_str_list(" "), Some(vec![]));
        assert_eq!(parse_str_list("\"a\" , \"b\""), Some(vec!["a", "b"]));
        assert_eq!(parse_str_list("\"a\","), None);
        assert_eq!(parse_str_list("1,\"a\""), None);
        assert_eq!(parse_str_list("\"a\tb\""), None);
        assert_eq!(parse_str_list("\"a"), None);
    }

    #[test]
    fn created() {
        assert_eq!(created_at("{\"created_at\":1.5,\"x\":1}"), Some(1.5));
        assert_eq!(created_at("{\"created_at\":-5}"), Some(-5.0));
        assert_eq!(created_at("{\"created_at\":1e3}"), Some(1000.0));
        assert_eq!(created_at("{\"created_at\":1.}"), None);
        assert_eq!(created_at("{\"created_at\":1e}"), None);
        assert_eq!(created_at("{\"created_at\": 1}"), None);
        assert_eq!(created_at("{\"created_at\":1"), None);
    }

    #[test]
    fn domains() {
        let terms = t(&["fusion"]);
        assert_eq!(domain_hit("{\"domains\":[\"Fusion\"]}", &terms), Some(true));
        assert_eq!(
            domain_hit("{\"domains\":[\"a\",\"b\",\"c\",\"fusion\"]}", &terms),
            Some(false)
        );
        assert_eq!(domain_hit("{\"domains\":[\"rank\"]}", &terms), Some(false));
        assert_eq!(domain_hit("{\"domains\":[\"caf\u{e9}\"]}", &terms), None);
        assert_eq!(domain_hit("{ \"domains\":[]}", &terms), None);
    }

    #[test]
    fn source() {
        assert_eq!(source_hit("SRC/Fusion.py", &t(&["fusion"])), Some(true));
        assert_eq!(source_hit("caf\u{e9}/fusion", &t(&["fusion"])), None);
        assert_eq!(source_hit("", &t(&[""])), Some(false));
    }
}
