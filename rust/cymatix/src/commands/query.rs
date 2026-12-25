//! `query`: one answer from the store.

use std::process::ExitCode;

use clap::{Args, ValueEnum};
use cymatix_core::engine::Look;
use serde_json::json;

use super::{with_engine, Env};
use crate::output::{print_wire, refused};

#[derive(Args)]
pub struct Options {
    /// The question
    text: String,
    /// At most about this many documents [default: the settings]
    #[arg(long, allow_negative_numbers = true)]
    k: Option<i64>,
    /// Answer as JSON
    #[arg(long)]
    json: bool,
    /// How to read the answer
    #[arg(long, value_enum)]
    tier: Option<Tier>,
    /// Let the store learn from the question
    #[arg(long)]
    learn: bool,
}

#[derive(Clone, Copy, ValueEnum)]
enum Tier {
    Focused,
}

pub fn run(options: &Options, env: Env<'_>) -> ExitCode {
    let look = Look {
        query: &options.text,
        k: options.k,
        decoder: options.tier.map(|Tier::Focused| "condensed"),
        learns: options.learn,
    };
    let found = with_engine(env, |engine| {
        let found = engine.look(&look).map_err(|e| e.to_string())?;
        Ok((found, engine.config().budget.wire_format.clone()))
    });
    let (found, wire_format) = match found {
        Ok(found) => found,
        Err(e) => return refused(&e, options.json),
    };
    // Python has no verdict here either, only a place for one.
    if options.json {
        let answer = json!({
            "verdict": "unknown",
            "expressed_context": found.text,
            "evidence": found.gene_ids,
            "estimated_tokens": found.est_tokens,
            "decision_reason": "",
            "next_action": "",
        });
        print_wire(answer, &wire_format);
    } else {
        let evidence = match found.gene_ids.is_empty() {
            true => "(none)".into(),
            false => found.gene_ids.join(", "),
        };
        println!("verdict: unknown");
        println!("evidence: {evidence}");
        println!("estimated_tokens: {}", found.est_tokens);
        println!("\n--- expressed_context ---\n{}", found.text);
    }
    ExitCode::SUCCESS
}
