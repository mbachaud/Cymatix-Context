//! `plugins list`: what is in the plugin folder, and why something of it does
//! not run (`cli/cmd_plugins.py`).

use std::process::ExitCode;

use clap::Subcommand;

use super::{load_config, Env};
use crate::launcher::plugins::find;

#[derive(Subcommand)]
pub enum Action {
    /// Show all plugins, and why one does not run.
    List,
}

const LONGEST_REASON: usize = 120;

pub fn run(action: &Action, env: Env<'_>) -> ExitCode {
    let Action::List = action;
    let config = match load_config(None, env) {
        Ok(config) => config,
        Err(problem) => {
            eprintln!("{problem}");
            return ExitCode::FAILURE;
        }
    };
    let head = ["name", "version", "source", "signed", "status"].map(String::from);
    let rows = find(&config, env).into_iter().map(|one| {
        let signed = if one.is_signed { "yes" } else { "no" };
        let status = match one.plugin {
            Ok(_) => "loaded".into(),
            Err(why) => format!("skipped ({})", short(&why)),
        };
        [
            one.name,
            one.version,
            "directory".into(),
            signed.into(),
            status,
        ]
    });
    let rows: Vec<[String; 5]> = std::iter::once(head).chain(rows).collect();
    let width = |at: usize| rows.iter().map(|row| row[at].chars().count()).max();
    let widths: [usize; 5] = std::array::from_fn(|at| width(at).unwrap_or_default());
    for row in &rows {
        let cells = row.iter().zip(widths);
        let cells = cells.map(|(cell, width)| format!("{cell:width$}"));
        println!("{}", cells.collect::<Vec<_>>().join("  ").trim_end());
    }
    ExitCode::SUCCESS
}

/// In one line, as it can come from a file somebody wrote.
fn short(why: &str) -> String {
    let why = why.split_whitespace().collect::<Vec<_>>().join(" ");
    let why: String = why.chars().filter(|c| !c.is_control()).collect();
    match why.chars().count() > LONGEST_REASON {
        true => format!(
            "{}...",
            why.chars().take(LONGEST_REASON - 3).collect::<String>()
        ),
        false => why,
    }
}
