//! `document get` and `document preview`, also under the old name `gene`.

use std::process::ExitCode;

use clap::Subcommand;
use cymatix_core::pytext::{char_len, char_prefix};
use cymatix_core::signals::py_str;
use serde_json::{json, Value};

use super::{with_engine, Env};
use crate::output::{print_wire, refused};

#[derive(Subcommand)]
pub enum Action {
    /// All of a document
    Get {
        /// The id of the document
        gene_id: String,
        /// Answer as JSON
        #[arg(long)]
        json: bool,
    },
    /// The start of its text
    Preview {
        /// The id of the document
        gene_id: String,
        /// At most this many characters
        #[arg(long, default_value_t = 240, allow_negative_numbers = true)]
        chars: i64,
        /// Answer as JSON
        #[arg(long)]
        json: bool,
    },
}

pub fn run(action: &Action, env: Env<'_>) -> ExitCode {
    let (Action::Get { gene_id, json } | Action::Preview { gene_id, json, .. }) = action;
    let found = with_engine(env, |engine| {
        let document = engine.any_document(gene_id).map_err(|e| e.to_string())?;
        let document = document.ok_or_else(|| format!("unknown gene_id: {gene_id}"))?;
        Ok((document, engine.config().budget.wire_format.clone()))
    });
    let (document, wire_format) = match found {
        Ok(found) => found,
        Err(e) => return refused(&e, *json),
    };
    let shown = match action {
        Action::Get { .. } => document,
        Action::Preview { chars, .. } => preview(&document, *chars),
    };
    match (json, action) {
        (true, _) => print_wire(shown, &wire_format),
        (false, Action::Get { .. }) => print_document(&shown),
        (false, Action::Preview { .. }) => print_preview(&shown),
    }
    ExitCode::SUCCESS
}

fn preview(document: &Value, chars: i64) -> Value {
    let content = document["content"].as_str().unwrap_or_default();
    let total = char_len(content);
    // As `content[:chars]`: a negative number counts from the end.
    let shown = match usize::try_from(chars) {
        Ok(chars) => chars,
        Err(_) => total.saturating_sub(chars.unsigned_abs() as usize),
    };
    json!({
        "gene_id": document["gene_id"],
        "preview": char_prefix(content, shown),
        "truncated": total as i64 > chars,
        "total_chars": total,
        "path": document["promoter"]["metadata"]["path"],
    })
}

fn print_document(document: &Value) {
    let words = |name: &str| {
        let words = document["promoter"][name].as_array();
        let words: Vec<String> = words.into_iter().flatten().map(py_str).collect();
        match words.is_empty() {
            true => "(none)".into(),
            false => words.join(", "),
        }
    };
    let content = document["content"].as_str().unwrap_or_default();
    println!("gene_id: {}", py_str(&document["gene_id"]));
    println!("chromatin: {}", py_str(&document["chromatin"]));
    println!("domains: {}", words("domains"));
    println!("entities: {}", words("entities"));
    println!("content_chars: {}", char_len(content));
    println!("\n--- content ---\n{content}");
}

fn print_preview(shown: &Value) {
    let how = match shown["truncated"] == true {
        true => "truncated",
        false => "complete",
    };
    let path = shown["path"].as_str().filter(|path| !path.is_empty());
    println!("gene_id: {}", py_str(&shown["gene_id"]));
    println!("total_chars: {} ({how})", shown["total_chars"]);
    println!("path: {}", path.unwrap_or("(none)"));
    println!("\n--- preview ---\n{}", py_str(&shown["preview"]));
}
