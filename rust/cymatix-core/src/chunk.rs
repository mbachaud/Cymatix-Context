//! Cutting a file into blocks of at most 4,000 characters
//! (`encoding/fragments.py`).

use std::path::Path;

use crate::chunk_code::split_by_syntax;
use crate::pytext::{char_len, char_prefix, is_space, strip};

pub const BLOCK_CHARS: usize = 4000;

/// One block of a file.
#[derive(Debug, Clone, PartialEq)]
pub struct Chunk {
    pub text: String,
    /// Its place in the file, from 0.
    pub index: i64,
    /// Cut in the middle, because there was no good place.
    pub is_fragment: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Text,
    Code,
}

impl Kind {
    /// What the ingest command and folder sync take a file for.
    pub fn of_file(path: &Path) -> Self {
        const CODE: [&str; 27] = [
            "py", "ts", "tsx", "js", "jsx", "rs", "go", "java", "c", "h", "cc", "cpp", "hpp", "hh",
            "cs", "rb", "php", "lua", "scala", "kt", "kts", "swift", "sh", "bash", "sql", "m",
            "mm",
        ];
        let extension = path.extension().and_then(|e| e.to_str());
        match extension.map(str::to_lowercase) {
            Some(e) if CODE.contains(&e.as_str()) => Self::Code,
            _ => Self::Text,
        }
    }

    /// The `content_type` of a request.
    pub fn of_request(content_type: &str) -> Self {
        match content_type {
            "code" => Self::Code,
            _ => Self::Text,
        }
    }
}

/// What becomes of line ends when a file is read.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Newlines {
    /// `\r\n` and `\r` become `\n`: the ingest command.
    Translate,
    /// Folder sync.
    Keep,
}

/// A file's text. Bytes that are no UTF-8 become U+FFFD; a byte order mark
/// stays.
pub fn decode(bytes: &[u8], newlines: Newlines) -> String {
    let text = String::from_utf8_lossy(bytes);
    match newlines {
        Newlines::Translate if text.contains('\r') => {
            text.replace("\r\n", "\n").replace('\r', "\n")
        }
        _ => text.into_owned(),
    }
}

/// `CodonChunker.chunk`. The path decides which grammar code is read with;
/// without one, code is cut before lines that begin a definition.
pub fn split(text: &str, kind: Kind, path: Option<&str>) -> Vec<Chunk> {
    match kind {
        Kind::Text => pack(paragraphs(text), "\n\n"),
        Kind::Code => path
            .and_then(|path| split_by_syntax(text, path))
            .unwrap_or_else(|| pack(definitions(text), "")),
    }
}

/// The text between blank lines: `re.split(r"\n\s*\n", text)`.
fn paragraphs(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let (mut start, mut from) = (0, 0);
    while let Some(at) = text[from..].find('\n').map(|n| from + n) {
        let after = &text[at + 1..];
        let blank = &after[..after.len() - after.trim_start_matches(is_space).len()];
        from = at + 1;
        // The pattern is greedy: up to the last line end of the white space.
        if let Some(last) = blank.rfind('\n') {
            out.push(&text[start..at]);
            from += last + 1;
            start = from;
        }
    }
    out.push(&text[start..]);
    out
}

/// Code cut before every line that begins a definition.
fn definitions(code: &str) -> Vec<&str> {
    const STARTS: [&str; 7] = [
        "def ",
        "class ",
        "async def ",
        "struct ",
        "interface ",
        "type ",
        "export ",
    ];
    let line_starts = std::iter::once(0).chain(code.match_indices('\n').map(|(at, _)| at + 1));
    let mut out = Vec::new();
    let mut start = 0;
    for at in line_starts.filter(|&at| STARTS.iter().any(|s| code[at..].starts_with(s))) {
        out.push(&code[start..at]);
        start = at;
    }
    out.push(&code[start..]);
    out
}

/// Puts pieces together while they fit into a block, each followed by `gap`.
/// A piece that is too long by itself is cut at the limit.
fn pack(pieces: Vec<&str>, gap: &str) -> Vec<Chunk> {
    let mut out: Vec<Chunk> = Vec::new();
    let mut push = |text: &str, is_fragment| {
        out.push(Chunk {
            text: text.to_string(),
            index: out.len() as i64,
            is_fragment,
        });
    };
    let (mut current, mut size) = (String::new(), 0);
    for mut piece in pieces {
        let mut length = char_len(piece);
        if size + length >= BLOCK_CHARS {
            // Only white space so far still makes a block, an empty one.
            if !current.is_empty() {
                push(strip(&current), false);
            }
            while length >= BLOCK_CHARS {
                let cut = char_prefix(piece, BLOCK_CHARS);
                push(cut, true);
                piece = &piece[cut.len()..];
                length -= BLOCK_CHARS;
            }
            current.clear();
            size = 0;
        }
        current.push_str(piece);
        current.push_str(gap);
        size += length + gap.len();
    }
    if !strip(&current).is_empty() {
        push(strip(&current), false);
    }
    out
}
