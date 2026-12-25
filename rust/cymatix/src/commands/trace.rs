//! `trace export`: packet traces that may be given away.

use std::path::PathBuf;
use std::process::ExitCode;

use clap::Subcommand;
use cymatix_core::trace_export::{export, CONSENT, PARQUET};

use crate::output::Style;

#[derive(Subcommand)]
pub enum Action {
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

pub fn run(action: &Action) -> ExitCode {
    let Action::Export { from, to } = action;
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
