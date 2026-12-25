//! `update`: a newer version in the place of this one.

use std::io::{BufRead, IsTerminal, Write};
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Duration;

use clap::Args;

use super::Env;
use crate::lifecycle::release::Source;
use crate::lifecycle::update::{kind, update, Done, Kind, Setup, Wanted};
use crate::output::BAD_ARGUMENTS;
use crate::roots::Roots;

#[derive(Args)]
pub struct Options {
    /// Only say whether there is a newer version
    #[arg(long)]
    check: bool,
    /// This version, also an older one [default: the newest]
    #[arg(long, value_name = "X.Y.Z")]
    version: Option<String>,
    /// Do not ask
    #[arg(long, short)]
    yes: bool,
    /// Say what would happen, and change nothing
    #[arg(long)]
    dry_run: bool,
}

pub fn run(options: &Options, env: Env<'_>) -> ExitCode {
    let only_looks = options.check || options.dry_run;
    let is_asked = std::io::stdin().is_terminal();
    let done = Roots::real(env).and_then(|roots| {
        let program = roots.program.canonicalize().map_err(|e| e.to_string())?;
        // Windows shows it like that to nobody.
        let shown = program.to_string_lossy().into_owned();
        let program = PathBuf::from(shown.strip_prefix(r"\\?\").unwrap_or(&shown));
        let how = kind(&program);
        if how != Kind::Script && !options.check {
            println!("{}", how.advice());
            return Ok(None);
        }
        if !only_looks && !options.yes && !is_asked {
            eprintln!("Nobody is there to ask: add --yes to update without asking.");
            return Ok(Some(ExitCode::from(BAD_ARGUMENTS)));
        }
        let wanted = Wanted {
            version: options.version.clone(),
            only_checks: options.check,
            is_dry: options.dry_run,
        };
        let done = update(
            &wanted,
            &Setup {
                program: &program,
                current: env!("CARGO_PKG_VERSION"),
                source: &Source::real(env)?,
                logs: &roots.state.join("launcher"),
                free: &|folder| fs4::available_space(folder).ok(),
                say: &|line| println!("{line}"),
                agrees: &|| options.yes || asked("Update now?"),
                patience: Duration::from_secs(60),
            },
        )?;
        match done {
            Done::Updated(version) => println!("cymatix-rs {version} is installed."),
            Done::NotWanted => println!("Nothing was changed."),
            Done::Available(_) if options.dry_run => println!("Nothing was changed."),
            Done::Available(_) if how != Kind::Script => println!("{}", how.advice()),
            Done::Available(_) => println!("Install it with: cymatix-rs update"),
            Done::Current => {}
        }
        Ok(None)
    });
    match done {
        Ok(code) => code.unwrap_or(ExitCode::SUCCESS),
        Err(why) => {
            eprintln!("cymatix-rs: {why}");
            ExitCode::FAILURE
        }
    }
}

fn asked(question: &str) -> bool {
    print!("{question} [y/N] ");
    let _ = std::io::stdout().flush();
    let mut answer = String::new();
    let read = std::io::stdin().lock().read_line(&mut answer);
    read.is_ok() && ["y", "yes"].contains(&answer.trim().to_lowercase().as_str())
}
