//! Cutting code where its syntax tree allows it (`encoding/tree_chunker.py`).
//!
//! A part of the tree that fits into a block stays whole. One that does not is
//! taken apart into its children, so a long class becomes its methods. Then
//! neighbours are put together again while they fit. Sizes are UTF-8 bytes
//! here, not characters, as in Python.

use tree_sitter::{Language, Node, Parser};

use crate::chunk::{Chunk, BLOCK_CHARS};
use crate::pytext::strip;

/// The grammar for a file name; `None` for any other language.
fn grammar(path: &str) -> Option<Language> {
    let name = path.rsplit(['/', '\\']).next()?;
    // A name that is only dots and an extension has none.
    let (stem, extension) = name.trim_start_matches('.').rsplit_once('.')?;
    if stem.is_empty() {
        return None;
    }
    let language = match extension.to_lowercase().as_str() {
        "py" | "pyw" => tree_sitter_python::LANGUAGE,
        "rs" => tree_sitter_rust::LANGUAGE,
        "js" | "jsx" | "mjs" | "cjs" => tree_sitter_javascript::LANGUAGE,
        "ts" => tree_sitter_typescript::LANGUAGE_TYPESCRIPT,
        "tsx" => tree_sitter_typescript::LANGUAGE_TSX,
        _ => return None,
    };
    Some(language.into())
}

/// Bytes `start..end` of the code. Spans follow each other without a gap, so
/// nothing between two parts is lost.
#[derive(Clone, Copy)]
struct Span {
    start: usize,
    end: usize,
    is_fragment: bool,
}

/// `None` when there is no grammar for the file, or nothing to store.
pub(crate) fn split_by_syntax(code: &str, path: &str) -> Option<Vec<Chunk>> {
    let mut parser = Parser::new();
    parser
        .set_language(&grammar(path)?)
        .expect("the grammars are built for this library");
    let tree = parser.parse(code, None)?;
    let chunks: Vec<_> = joined(&spans(tree.root_node(), code.as_bytes()))
        .into_iter()
        .filter_map(|span| {
            // A broken file can have a node that ends inside a character.
            let text = String::from_utf8_lossy(&code.as_bytes()[span.start..span.end]);
            let text = strip(&text);
            (!text.is_empty()).then(|| (text.to_string(), span.is_fragment))
        })
        .enumerate()
        .map(|(index, (text, is_fragment))| Chunk {
            text,
            index: index as i64,
            is_fragment,
        })
        .collect();
    (!chunks.is_empty()).then_some(chunks)
}

enum Part<'t> {
    Node(Node<'t>),
    /// Blank lines and comments before a node.
    Before(usize, usize),
    /// What follows the last child. Python never cuts it, however long.
    Rest(usize, usize),
}

/// The tree in pieces of at most one block. Generated code can be nested ten
/// thousand deep, so this keeps its own stack.
fn spans(root: Node<'_>, code: &[u8]) -> Vec<Span> {
    let whole = |start, end| Span {
        start,
        end,
        is_fragment: false,
    };
    let mut out = Vec::new();
    let mut todo = vec![Part::Node(root)];
    while let Some(part) = todo.pop() {
        let node = match part {
            Part::Before(start, end) => {
                out.extend(cut(code, start, end));
                continue;
            }
            Part::Rest(start, end) => {
                out.push(whole(start, end));
                continue;
            }
            Part::Node(node) => node,
        };
        let (start, end) = (node.start_byte(), node.end_byte());
        if end - start <= BLOCK_CHARS {
            out.push(whole(start, end));
            continue;
        }
        if node.child_count() == 0 {
            out.extend(cut(code, start, end));
            continue;
        }
        let first = todo.len();
        let mut at = start;
        for child in node.children(&mut node.walk()) {
            if child.start_byte() > at {
                todo.push(Part::Before(at, child.start_byte()));
            }
            todo.push(Part::Node(child));
            at = child.end_byte();
        }
        if end > at {
            todo.push(Part::Rest(at, end));
        }
        todo[first..].reverse();
    }
    out
}

/// A piece without parts, cut at the limit but never inside a character.
fn cut(code: &[u8], mut start: usize, end: usize) -> Vec<Span> {
    let mut out = Vec::new();
    while end - start > BLOCK_CHARS {
        let mut at = start + BLOCK_CHARS;
        while code[at] & 0xc0 == 0x80 {
            at -= 1;
        }
        out.push(Span {
            start,
            end: at,
            is_fragment: true,
        });
        start = at;
    }
    if end > start {
        out.push(Span {
            start,
            end,
            is_fragment: false,
        });
    }
    out
}

/// Neighbours that fit into one block together.
fn joined(spans: &[Span]) -> Vec<Span> {
    let mut out: Vec<Span> = Vec::new();
    for span in spans {
        match out.last_mut() {
            Some(last) if span.end.saturating_sub(last.start) <= BLOCK_CHARS => {
                last.end = span.end;
                last.is_fragment |= span.is_fragment;
            }
            _ => out.push(*span),
        }
    }
    out
}
