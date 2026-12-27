//! `packet`: evidence that says how fresh it is, and `refresh-targets`: only
//! what to read again.

use std::process::ExitCode;

use clap::{Args, ValueEnum};
use cymatix_core::pytext::fmt_fixed;
use cymatix_core::signals::{is_true, py_str};
use serde_json::{json, Value};

use super::{with_engine, Env};
use crate::output::{print_wire, refused};

#[derive(Args)]
pub struct Options {
    /// The question
    text: String,
    /// What the answer is for; for edit, debug, ops and quote old text counts
    /// as a risk
    #[arg(long, value_enum, default_value = "explain")]
    task_type: Task,
    /// At most about this many documents
    #[arg(
        long,
        visible_alias = "max-docs",
        default_value_t = 8,
        value_parser = clap::value_parser!(i64).range(0..)
    )]
    max_genes: i64,
    /// Whole texts instead of summaries
    #[arg(long)]
    include_raw: bool,
    /// Answer as JSON
    #[arg(long)]
    json: bool,
}

#[derive(Args)]
pub struct TargetOptions {
    /// The question
    text: String,
    /// What the answer is for
    #[arg(long, value_enum, default_value = "edit")]
    task_type: Task,
    /// At most about this many documents
    #[arg(
        long,
        visible_alias = "max-docs",
        default_value_t = 8,
        value_parser = clap::value_parser!(i64).range(0..)
    )]
    max_genes: i64,
    /// Answer as JSON
    #[arg(long)]
    json: bool,
}

#[derive(Clone, Copy, ValueEnum)]
enum Task {
    Plan,
    Explain,
    Review,
    Edit,
    Debug,
    Ops,
    Quote,
}

impl Task {
    fn name(self) -> &'static str {
        match self {
            Self::Plan => "plan",
            Self::Explain => "explain",
            Self::Review => "review",
            Self::Edit => "edit",
            Self::Debug => "debug",
            Self::Ops => "ops",
            Self::Quote => "quote",
        }
    }
}

/// The packet, and the names it is to be written with.
fn build(
    env: Env<'_>,
    text: &str,
    task: Task,
    max_genes: i64,
    raw: bool,
) -> Result<(Value, String), String> {
    with_engine(env, |engine| {
        let packet = engine.evidence(text, task.name(), max_genes, raw);
        let wire_format = engine.config().budget.wire_format.clone();
        Ok((packet.map_err(|e| e.to_string())?, wire_format))
    })
}

pub fn run(options: &Options, env: Env<'_>) -> ExitCode {
    let (text, raw) = (&options.text, options.include_raw);
    let packet = build(env, text, options.task_type, options.max_genes, raw);
    match packet {
        Ok((packet, wire_format)) if options.json => print_wire(packet, &wire_format),
        Ok((packet, _)) => print(&packet),
        Err(e) => return refused(&e, options.json),
    }
    ExitCode::SUCCESS
}

pub fn targets(options: &TargetOptions, env: Env<'_>) -> ExitCode {
    let (text, task) = (&options.text, options.task_type);
    let (packet, wire_format) = match build(env, text, task, options.max_genes, false) {
        Ok(packet) => packet,
        Err(e) => return refused(&e, options.json),
    };
    let targets = &packet["refresh_targets"];
    let count = length(targets);
    if options.json {
        print_wire(
            json!({"refresh_targets": targets, "count": count}),
            &wire_format,
        );
    } else if count == 0 {
        println!("refresh_targets: (none \u{2014} packet would be clean)");
    } else {
        println!("refresh_targets: {count}");
        print_targets(targets);
    }
    ExitCode::SUCCESS
}

fn length(list: &Value) -> usize {
    list.as_array().map_or(0, Vec::len)
}

fn number(value: &Value) -> String {
    fmt_fixed(value.as_f64().unwrap_or(0.0), 2)
}

fn print(packet: &Value) {
    println!("task_type: {}", py_str(&packet["task_type"]));
    println!("query: {}", py_str(&packet["query"]));
    for name in ["coordinate_confidence", "file_coverage"] {
        println!("{name}: {}", number(&packet[name]));
    }
    for name in ["verified", "stale_risk", "companions", "refresh_targets"] {
        println!("{name}: {}", length(&packet[name]));
    }
    if packet["know"].is_object() {
        let old = py_str(&packet["know"]["soft_stale"]);
        let basis = match packet["know"]["basis"].as_str() {
            Some(basis) => format!(", {basis}"),
            None => String::new(),
        };
        println!("verdict: know (soft_stale={old}{basis})");
    } else if packet["miss"].is_object() {
        let tools = py_str(&packet["miss"]["escalate_to"]);
        println!("verdict: miss (escalate_to={tools})");
    }
    if is_true(&packet["notes"]) {
        println!("notes:");
        for note in packet["notes"].as_array().into_iter().flatten() {
            println!("  - {}", py_str(note));
        }
    }
    if length(&packet["refresh_targets"]) > 0 {
        println!("refresh_targets:");
        print_targets(&packet["refresh_targets"]);
    }
}

fn print_targets(targets: &Value) {
    for target in targets.as_array().into_iter().flatten() {
        println!(
            "  - [{}] {}:{} \u{2014} {}",
            number(&target["priority"]),
            py_str(&target["target_kind"]),
            py_str(&target["source_id"]),
            py_str(&target["reason"])
        );
    }
}
