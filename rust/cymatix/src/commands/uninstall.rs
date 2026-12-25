//! `uninstall`: takes Cymatix off this computer (`cli/cmd_uninstall.py`).

use std::io::{BufRead, IsTerminal, Write};
use std::path::PathBuf;
use std::process::ExitCode;

use clap::Args;
use cymatix_core::config::Config;
use serde_json::{json, Value};

use super::Env;
use crate::launcher::stores::in_units;
use crate::lifecycle::footprint::{collect, Action, Footprint, Item, Look, Places};
use crate::lifecycle::machine::{Computer, Machine};
use crate::lifecycle::processes::Kind;
use crate::lifecycle::uninstall::{execute, Report};
use crate::lifecycle::update::kind;
use crate::output::{print_json, BAD_ARGUMENTS};
use crate::roots::Roots;

#[derive(Args, Default)]
pub struct Options {
    /// Show what would happen, and change nothing
    #[arg(long)]
    pub dry_run: bool,
    /// Do not ask
    #[arg(long, short)]
    pub yes: bool,
    /// Delete the listed knowledge stores, packet traces, vault exports and
    /// data of plugins, too
    #[arg(long)]
    pub delete_data: bool,
    /// Look for entries of ours in this project, too. May be repeated
    #[arg(long, value_name = "PATH")]
    pub workspace: Vec<PathBuf>,
    /// JSON; needs --dry-run or --yes
    #[arg(long)]
    pub json: bool,
}

/// Where the words of this command go, and the answers of the user come from.
pub trait Talk {
    fn say(&mut self, line: &str);
    /// On stderr.
    fn complain(&mut self, line: &str);
    fn show(&mut self, report: &Value);
    /// `None` when nobody is there.
    fn ask(&mut self, question: &str) -> Option<String>;
    fn has_somebody(&self) -> bool;
}

struct Terminal;

impl Talk for Terminal {
    fn say(&mut self, line: &str) {
        println!("{line}");
    }

    fn complain(&mut self, line: &str) {
        eprintln!("{line}");
    }

    fn show(&mut self, report: &Value) {
        print_json(report);
    }

    fn ask(&mut self, question: &str) -> Option<String> {
        print!("{question}");
        let _ = std::io::stdout().flush();
        let mut answer = String::new();
        let read = std::io::stdin().lock().read_line(&mut answer);
        read.ok().filter(|bytes| *bytes > 0).map(|_| answer)
    }

    fn has_somebody(&self) -> bool {
        std::io::stdin().is_terminal()
    }
}

pub fn run(options: &Options, env: Env<'_>) -> ExitCode {
    let roots = match Roots::real(env) {
        Ok(roots) => roots,
        Err(e) => {
            eprintln!("cymatix-rs: {e}");
            return ExitCode::FAILURE;
        }
    };
    let places = Places::real(roots, env);
    let computer = Computer::new(env);
    ExitCode::from(uninstall(options, &places, &computer, env, &mut Terminal))
}

/// Returns the exit code.
pub fn uninstall(
    options: &Options,
    places: &Places,
    machine: &dyn Machine,
    env: Env<'_>,
    talk: &mut dyn Talk,
) -> u8 {
    if options.json && !options.dry_run && !options.yes {
        talk.complain("--json needs --dry-run or --yes");
        return BAD_ARGUMENTS;
    }
    let config = match Config::load(None, env) {
        Ok((config, _)) => config,
        Err(e) if options.delete_data => {
            talk.complain(&format!(
                "{e}\nThe usual settings could name the wrong store, so --delete-data was refused. \
                 Fix the file and try again."
            ));
            return 1;
        }
        // What is ours is found without them.
        Err(_) => Config::default(),
    };
    let projects = options.workspace.iter();
    let projects: Vec<PathBuf> = projects.map(|path| places.roots.cwd.join(path)).collect();
    let look = Look {
        places,
        config: &config,
        env,
        kind: kind(&places.roots.program),
        delete_data: options.delete_data,
        projects: &projects,
        machine,
    };
    let list = || collect(&look);
    let found = list();
    if !options.json {
        plan(&found).iter().for_each(|line| talk.say(line));
    }
    if options.dry_run {
        if options.json {
            talk.show(&as_json(&found));
        }
        return 0;
    }

    let is_work = |item: &Item| [Action::Stop, Action::Remove].contains(&item.action);
    let has_work = found.items.iter().any(is_work);
    if has_work && !options.yes {
        if !talk.has_somebody() {
            talk.complain("Nothing changed: pass --yes to go ahead.");
            return BAD_ARGUMENTS;
        }
        if !is_confirmed(options.delete_data, talk) {
            talk.say("Nothing changed.");
            return 1;
        }
    }
    let report = {
        let mut say = |line: &str| match options.json {
            true => talk.complain(line),
            false => talk.say(line),
        };
        execute(&found, &list, machine, &mut say)
    };
    if options.json {
        let mut told = as_json(&found);
        told["done"] = json!(report.done);
        told["failed"] = json!(report.failed);
        talk.show(&told);
    } else {
        sum_up(&report, has_work, talk);
    }
    u8::from(!report.is_complete())
}

fn is_confirmed(delete_data: bool, talk: &mut dyn Talk) -> bool {
    let answer = talk.ask("Continue? [y/N] ").unwrap_or_default();
    if !["y", "yes"].contains(&answer.trim().to_lowercase().as_str()) {
        return false;
    }
    let question = "Type delete to permanently delete the data listed above: ";
    !delete_data
        || talk
            .ask(question)
            .is_some_and(|answer| answer.trim() == "delete")
}

// -- What is shown ---------------------------------------------------------------

fn row(item: &Item) -> String {
    let name = match item.kind {
        "mcp" => "MCP entry",
        "host-plugin" => "chat plugin",
        "trace" => "traces",
        "package" => "program",
        kind => kind,
    };
    let (first, rest) = item.label.split_once(' ').unwrap_or((&item.label, ""));
    let (name, text) = match item.kind {
        "process" => (first, rest),
        _ if ["backup", "inbox"].contains(&first) => (first, rest),
        _ => {
            let text = item.label.strip_prefix(name);
            let text = text.and_then(|text| text.strip_prefix(' '));
            (name, text.unwrap_or(&item.label))
        }
    };
    let mut line = format!("  {name:<12} {text}");
    if item.size > 0 {
        line += &format!(", {}", in_units(item.size));
    }
    if !item.reason.is_empty() {
        line += &format!("  ({})", item.reason);
    }
    line
}

/// A line for each, but one for all that chat programs started: there can be
/// dozens.
fn rows(items: &[&Item]) -> Vec<String> {
    let is_chat = |item: &Item| item.process().is_some_and(|one| one.kind == Kind::Mcp);
    let (chats, others): (Vec<&Item>, Vec<&Item>) = items.iter().partition(|item| is_chat(item));
    if chats.len() < 3 {
        return items.iter().map(|item| row(item)).collect();
    }
    let pids = chats.iter().filter_map(|item| item.process());
    let pids: Vec<String> = pids.map(|one| one.pid.to_string()).collect();
    let count = chats.len();
    let first = format!(
        "  {:<12} {count} processes started by chat apps: pids {}",
        "mcp",
        pids.join(", ")
    );
    let others = others.into_iter().map(row);
    std::iter::once(first).chain(others).collect()
}

fn plan(found: &Footprint) -> Vec<String> {
    let mut lines = Vec::new();
    for (action, heading) in [
        (Action::Stop, "Stop"),
        (Action::Remove, "Remove"),
        (Action::Keep, "Keep"),
        (Action::Unchecked, "Could not check"),
        (Action::Manual, "Do yourself"),
    ] {
        let items = found.items.iter().filter(|item| item.action == action);
        let items: Vec<&Item> = items.collect();
        if !items.is_empty() {
            lines.push(heading.into());
            lines.extend(rows(&items));
        }
    }
    lines.push(String::new());
    lines.push(match &found.other_install {
        Some(why) => format!("Another install was found ({why}), so what both use is kept."),
        None => {
            "Another install of Cymatix can't be detected unless it is running, on the PATH or \
                 used by a chat app. Both would share the files above."
                .into()
        }
    });
    lines.push("Stores created from other folders are not listed.".into());
    lines
}

fn as_json(found: &Footprint) -> Value {
    let items = found.items.iter().map(|item| {
        let paths = item.paths.iter().map(|path| path.display().to_string());
        json!({
            "kind": item.kind,
            "label": item.label,
            "action": item.action.name(),
            "paths": paths.collect::<Vec<_>>(),
            "size": item.size,
            "reason": item.reason,
            "blocking": item.is_blocking,
        })
    });
    json!({"items": items.collect::<Vec<_>>(), "other_install": found.other_install})
}

fn sum_up(report: &Report, had_work: bool, talk: &mut dyn Talk) {
    talk.say("");
    if !had_work {
        talk.say("Nothing to remove.");
    }
    if !report.failed.is_empty() {
        talk.complain("Not finished. These steps failed:");
        for line in &report.failed {
            talk.complain(&format!("  {line}"));
        }
    }
    for item in report.unchecked.iter().filter(|item| item.is_blocking) {
        talk.complain(&format!(
            "Could not check: {} ({})",
            item.label, item.reason
        ));
    }
    let is_entry = |line: &String| line.starts_with("removed cymatix-context");
    if report.done.iter().any(is_entry) {
        talk.say("Restart your chat apps so they stop looking for Cymatix.");
    }
    if !report.manual.is_empty() {
        talk.say("Do yourself");
        report.manual.iter().for_each(|item| talk.say(&row(item)));
    }
}
