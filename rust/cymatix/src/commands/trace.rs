//! `trace`: the switch of the packet trace, and `trace export`: packet traces
//! that may be given away.

use std::path::PathBuf;
use std::process::ExitCode;

use clap::Subcommand;
use cymatix_core::trace_export::{export, CONSENT, PARQUET};

use super::trace_switch::{self as switch, Switch};
use super::Env;
use crate::output::Style;

#[derive(Subcommand)]
pub enum Action {
    /// Record ids, keyed hashes and times, never a text. The default
    On(switch::Options),
    /// Record nothing
    Off(switch::Options),
    /// Record questions and texts of documents as well. Private
    Full(switch::Options),
    /// Whether it records, and where
    Status(switch::StatusOptions),
    /// Copy traces with every hash hashed again under a key nobody keeps
    Export {
        /// A folder of traces, or one packets*.jsonl file
        #[arg(long = "in", value_name = "PATH")]
        from: PathBuf,
        /// Where to
        #[arg(long = "out", value_name = "FOLDER")]
        to: PathBuf,
    },
}

pub fn run(action: &Action, env: Env<'_>) -> ExitCode {
    let (from, to) = match action {
        Action::On(options) => return switch::switch(Switch::On, options, env),
        Action::Off(options) => return switch::switch(Switch::Off, options, env),
        Action::Full(options) => return switch::switch(Switch::Full, options, env),
        Action::Status(options) => return switch::status(options, env),
        Action::Export { from, to } => (from, to),
    };
    let line = Style {
        sorts: false,
        indents: false,
        is_tight: true,
        is_ascii: true,
    };
    match export(from, to, &|record| line.text(record)) {
        Ok(count) => {
            println!(
                "exported {count} record(s) to {} (consent={CONSENT}; parquet {PARQUET})",
                to.display()
            );
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("trace export failed: {e}");
            ExitCode::FAILURE
        }
    }
}
