//! `config show`: the settings this program runs with. `config reference`: all there are.

use std::path::PathBuf;
use std::process::ExitCode;

use clap::Subcommand;
use serde_json::{json, Value};

use super::{load_config, Env};
use crate::output::{print_json, Style};

#[derive(Subcommand)]
pub enum Action {
    /// Print them all: the file, and what the environment changes
    Show {
        /// One line per setting instead of JSON
        #[arg(long)]
        text: bool,
        /// The settings [default: CYMATIX_CONFIG, else ./cymatix.toml]
        #[arg(long, value_name = "FILE")]
        config: Option<PathBuf>,
    },
    /// Print every setting there is, with its default and what it does
    Reference,
}

pub fn run(action: &Action, env: Env<'_>) -> ExitCode {
    let Action::Show { text, config } = action else {
        print!("{}", cymatix_core::config::reference::markdown());
        return ExitCode::SUCCESS;
    };
    let config = match load_config(config.as_deref(), env) {
        Ok(config) => config,
        Err(error) => {
            if *text {
                eprintln!("{error}");
            } else {
                print_json(&json!({
                    "ok": false,
                    "error": error,
                    "next_action": "Fix the [genome]/[server]/... sections in cymatix.toml.",
                }));
            }
            return ExitCode::FAILURE;
        }
    };
    let shown = config.shown();
    match text {
        true => print_lines("", &shown),
        false => print_json(&shown),
    }
    ExitCode::SUCCESS
}

fn print_lines(name: &str, value: &Value) {
    const LINE: Style = Style {
        sorts: false,
        indents: false,
        is_tight: false,
        is_ascii: true,
    };
    let Value::Object(fields) = value else {
        println!("{name} = {}", LINE.text(value));
        return;
    };
    for (field, value) in fields {
        match name.is_empty() {
            true => print_lines(field, value),
            false => print_lines(&format!("{name}.{field}"), value),
        }
    }
}
