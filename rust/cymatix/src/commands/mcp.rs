//! `mcp lanes`, `install`, `install-skill`, `install-plugin` and `remove`:
//! which chat programs use Cymatix (`cli/cmd_mcp.py`).

use std::path::{Path, PathBuf};
use std::process::ExitCode;

use clap::builder::PossibleValuesParser;
use clap::{Args, ValueEnum};
use cymatix_core::config::Lane;
use cymatix_core::lanes;
use serde_json::{Map, Value};

use super::{load_config, Env};
use crate::chats::entries::{self, entry_name, native, Program, Starts, Wrote};
use crate::chats::hosts;
use crate::output::{Style, BAD_ARGUMENTS};
use crate::roots::Roots;

/// The text that tells a model how to use Cymatix, and what a plugin says
/// about itself.
pub const SKILL: &str = include_str!("../../../../skills/cymatix-context/SKILL.md");
const PLUGIN: &str = include_str!("../../../../deploy/antigravity-plugin/plugin.json");

/// What to say, and the exit code.
type Refusal = (String, u8);

#[derive(Clone, Copy, ValueEnum)]
enum Scope {
    /// The project
    Workspace,
    /// The home folder
    User,
}

impl Scope {
    fn name(self) -> &'static str {
        match self {
            Self::Workspace => "workspace",
            Self::User => "user",
        }
    }
}

#[derive(Args)]
struct Place {
    /// The settings of the project or of the user [default: depends on the
    /// chat program]
    #[arg(long, value_enum)]
    scope: Option<Scope>,
    /// The project [default: the current folder]
    #[arg(long, value_name = "FOLDER")]
    workspace: Option<PathBuf>,
    #[arg(long, hide = true)]
    home: Option<PathBuf>,
    /// Only show what would be done
    #[arg(long)]
    dry_run: bool,
}

#[derive(Args)]
struct Server {
    /// The lane to use; see `mcp lanes`
    #[arg(long, default_value = lanes::PRIMARY)]
    lane: String,
    /// The program that offers the tools [default: this one]
    #[arg(long, value_name = "PROGRAM")]
    server_command: Option<String>,
    /// An argument for that program; can be repeated
    #[arg(long, value_name = "ARG", allow_hyphen_values = true)]
    server_arg: Vec<String>,
}

impl Server {
    fn program(&self) -> Program {
        Program {
            command: self.server_command.clone().filter(|c| !c.is_empty()),
            args: self.server_arg.clone(),
        }
    }
}

#[derive(Args)]
pub struct Install {
    /// The chat program
    #[arg(long, value_parser = PossibleValuesParser::new(hosts::with_config()))]
    host: String,
    #[command(flatten)]
    server: Server,
    #[command(flatten)]
    place: Place,
    /// Also the text that tells a model how to use Cymatix
    #[arg(long)]
    with_skill: bool,
}

#[derive(Args)]
pub struct InstallSkill {
    /// The chat program
    #[arg(long, value_parser = PossibleValuesParser::new(hosts::with_skill()))]
    host: String,
    #[command(flatten)]
    place: Place,
}

#[derive(Args)]
pub struct InstallPlugin {
    /// The chat program
    #[arg(long, value_parser = PossibleValuesParser::new(hosts::with_plugin()))]
    host: String,
    #[command(flatten)]
    server: Server,
    #[command(flatten)]
    place: Place,
}

#[derive(Args)]
pub struct Remove {
    #[command(flatten)]
    which: Which,
    /// Only the entry of this lane [default: all of Cymatix]
    #[arg(long)]
    lane: Option<String>,
    #[command(flatten)]
    place: Place,
}

#[derive(Args)]
#[group(required = true, multiple = false)]
struct Which {
    /// The chat program
    #[arg(long, value_parser = PossibleValuesParser::new(hosts::with_config()))]
    host: Option<String>,
    /// Every chat program
    #[arg(long)]
    all: bool,
}

fn ended(done: Result<(), Refusal>) -> ExitCode {
    match done {
        Ok(()) => ExitCode::SUCCESS,
        Err((problem, code)) => {
            if !problem.is_empty() {
                eprintln!("{problem}");
            }
            code.into()
        }
    }
}

fn bad(problem: String) -> Refusal {
    (problem, BAD_ARGUMENTS)
}

fn failed(problem: String) -> Refusal {
    (problem, 1)
}

impl Place {
    fn roots(&self, env: Env<'_>) -> Result<Roots, Refusal> {
        let roots = Roots::real(env).map_err(failed)?;
        Ok(roots.moved(self.home.as_deref(), self.workspace.as_deref()))
    }

    fn scope(&self, default: &'static str) -> &'static str {
        self.scope.map_or(default, Scope::name)
    }
}

// -- Lanes ---------------------------------------------------------------------

pub fn show_lanes(env: Env<'_>) -> ExitCode {
    let config = match load_config(None, env) {
        Ok(config) => config,
        Err(e) => return ended(Err(failed(e))),
    };
    for lane in lanes::resolve(&config) {
        println!(
            "{:<12} {:<8} http://127.0.0.1:{:<6} {:<28} {}",
            lane.name,
            lane.role,
            lane.port,
            entry_name(&lane.name),
            lane.genome_path
        );
    }
    ExitCode::SUCCESS
}

/// The lane of this name and the address of its server.
pub fn lane_url(name: &str, env: Env<'_>) -> Result<(Lane, String), Refusal> {
    let config = load_config(None, env).map_err(failed)?;
    let lanes = lanes::resolve(&config);
    // A name declared twice means its last entry.
    let Some(lane) = lanes.iter().rfind(|lane| lane.name == name) else {
        let known: Vec<&str> = lanes.iter().map(|lane| lane.name.as_str()).collect();
        let known = known.join(", ");
        return Err(bad(format!("no lane named '{name}'; known lanes: {known}")));
    };
    Ok((lane.clone(), format!("http://127.0.0.1:{}", lane.port)))
}

// -- Installing ----------------------------------------------------------------

pub fn install(options: &Install, env: Env<'_>) -> ExitCode {
    ended(install_entry(options, env))
}

fn install_entry(options: &Install, env: Env<'_>) -> Result<(), Refusal> {
    let (host, place) = (options.host.as_str(), &options.place);
    let (lane, url) = lane_url(&options.server.lane, env)?;
    let roots = place.roots(env)?;
    let scope = place.scope(&hosts::all()[host].default_scope);
    let path = hosts::config_path(host, scope, &roots).map_err(bad)?;
    let mut written = vec![path.clone()];
    if options.with_skill {
        // Before anything is written, so that nothing is done by half.
        written.push(hosts::skill_path(host, scope, &roots).map_err(bad)?);
    }
    for file in &written {
        entries::stays_inside(file, scope, &roots.cwd).map_err(failed)?;
    }
    let program = options.server.program();
    let edit = entries::edit(host, &path, &lane.name, &url, &program, &roots).map_err(failed)?;
    let shown = path.display();
    if place.dry_run {
        println!("# would write {shown}");
        print!("{}", edit.preview);
        return match options.with_skill {
            true => write_skill(host, scope, &roots, true),
            false => Ok(()),
        };
    }
    let backup = edit.write();
    let backup = backup.map_err(|e| failed(format!("could not write {shown}: {e}")))?;
    note(&roots, host, &Wrote::Config(&path));
    let (entry, lane) = (entry_name(&lane.name), &lane.name);
    println!("{entry} -> {url} (lane {lane}) written to {shown}");
    if edit.replaces_python {
        println!("{entry} starts this program now; it started the Python version before");
    }
    if let Some(backup) = backup {
        println!("previous file backed up to {}", backup.display());
    }
    if options.with_skill {
        write_skill(host, scope, &roots, false)?;
    }
    println!("Restart {host} (or reload its MCP servers) to pick it up.");
    Ok(())
}

/// An install that worked does not fail over this.
fn note(roots: &Roots, host: &str, wrote: &Wrote<'_>) {
    if let Err(e) = entries::record(roots, host, wrote) {
        let (Wrote::Config(path) | Wrote::Skill(path, _) | Wrote::Plugin(path)) = wrote;
        let path = path.display();
        eprintln!("could not record {path} for a later uninstall: {e}");
    }
}

pub fn install_skill(options: &InstallSkill, env: Env<'_>) -> ExitCode {
    let done = options.place.roots(env).and_then(|roots| {
        let host = options.host.as_str();
        let scope = options.place.scope(&hosts::all()[host].default_scope);
        write_skill(host, scope, &roots, options.place.dry_run)
    });
    ended(done)
}

fn write_skill(host: &str, scope: &str, roots: &Roots, dry_run: bool) -> Result<(), Refusal> {
    let path = hosts::skill_path(host, scope, roots).map_err(bad)?;
    entries::stays_inside(&path, scope, &roots.cwd).map_err(failed)?;
    let shown = path.display();
    if dry_run {
        println!("# would write skill to {shown}");
        return Ok(());
    }
    let text = SKILL.replace("\r\n", "\n");
    let there = std::fs::read_to_string(&path).ok();
    if there.is_some_and(|there| there.replace("\r\n", "\n") == text) {
        println!("skill already up to date at {shown}");
        return Ok(());
    }
    let backup = entries::write_file(&path, &native(&text));
    let backup = backup.map_err(|e| failed(format!("could not write {shown}: {e}")))?;
    note(roots, host, &Wrote::Skill(&path, &text));
    println!("cymatix-context skill written to {shown}");
    if let Some(backup) = backup {
        println!("previous skill backed up to {}", backup.display());
    }
    Ok(())
}

pub fn install_plugin(options: &InstallPlugin, env: Env<'_>) -> ExitCode {
    ended(write_plugin(options, env))
}

/// A folder with all three: the entry, the skill, and what the plugin is.
fn write_plugin(options: &InstallPlugin, env: Env<'_>) -> Result<(), Refusal> {
    let (host, place) = (options.host.as_str(), &options.place);
    let (lane, url) = lane_url(&options.server.lane, env)?;
    let roots = place.roots(env)?;
    let scope = place.scope(&hosts::all()[host].plugin_default_scope);
    let folder = hosts::plugin_folder(host, scope, &roots).map_err(bad)?;
    let about = folder.join("plugin.json");
    let config = folder.join("mcp_config.json");
    let skill = folder.join("skills").join(entries::NAME).join("SKILL.md");
    for file in [&about, &config, &skill] {
        entries::stays_inside(file, scope, &roots.cwd).map_err(failed)?;
    }
    let program = options.server.program();
    let edit = entries::edit(host, &config, &lane.name, &url, &program, &roots).map_err(failed)?;
    let shown = folder.display();
    if place.dry_run {
        println!("# would write plugin to {shown}");
        for file in [&about, &config, &skill] {
            println!("#   {}", file.display());
        }
        return Ok(());
    }
    let style = Style {
        sorts: false,
        indents: true,
        is_tight: false,
        is_ascii: true,
    };
    let text: Map<String, Value> = serde_json::from_str(PLUGIN).expect("it is checked by a test");
    let text = style.text(&text.into()) + "\n";
    let written = entries::write_file(&about, &native(&text))
        .and_then(|_| edit.write())
        .and_then(|_| entries::write_file(&skill, &native(&SKILL.replace("\r\n", "\n"))));
    written.map_err(|e| failed(format!("could not write plugin to {shown}: {e}")))?;
    note(&roots, host, &Wrote::Plugin(&folder));
    let entry = entry_name(&lane.name);
    println!("cymatix-context plugin installed to {shown} ({entry} -> {url})");
    println!("Refresh or restart {host} to pick up the plugin.");
    Ok(())
}

// -- Removing ------------------------------------------------------------------

pub fn remove(options: &Remove, env: Env<'_>) -> ExitCode {
    ended(remove_entries(options, env))
}

fn remove_entries(options: &Remove, env: Env<'_>) -> Result<(), Refusal> {
    let roots = options.place.roots(env)?;
    let scope = options.place.scope.map(Scope::name);
    let is_meant = |host: &str, at: &str| {
        let asked = options.which.host.as_deref();
        asked.is_none_or(|asked| asked == host) && scope.is_none_or(|scope| scope == at)
    };
    let mut targets = hosts::targets(&roots);
    targets.retain(|target| is_meant(target.host, &target.scope));
    let (mut found, problems) = entries::scan(&targets);
    if let Some(lane) = &options.lane {
        found.retain(|entry| entry.name == entry_name(lane));
    }
    let mut is_fine = problems.is_empty();
    for problem in &problems {
        eprintln!("{problem}");
    }
    if found.is_empty() && is_fine {
        println!("no Cymatix entries found");
    }
    for entry in &found {
        let (name, path) = (&entry.name, entry.path.display());
        // One that does not start Cymatix only shares the name.
        if entry.starts == Starts::Other {
            println!("kept {name} in {path}: it does not start Cymatix");
            continue;
        }
        if options.place.dry_run {
            println!("would remove {name} from {path}");
            continue;
        }
        match entries::remove(entry) {
            Ok((message, backup)) => {
                println!("{message}");
                if let Some(backup) = backup {
                    println!("previous file backed up to {}", backup.display());
                }
            }
            Err(problem) => {
                eprintln!("{problem}");
                is_fine = false;
            }
        }
    }
    if options.lane.is_none() {
        for (path, what) in left_over(&roots, is_meant) {
            println!(
                "{what} stays at {} (other hosts may read it); delete it if you are done with it",
                path.display()
            );
        }
    }
    match is_fine {
        true => Ok(()),
        false => Err(failed(String::new())),
    }
}

/// Skills and plugin folders that are there, each once.
fn left_over(roots: &Roots, is_meant: impl Fn(&str, &str) -> bool) -> Vec<(PathBuf, &'static str)> {
    let mut left: Vec<(PathBuf, &str)> = Vec::new();
    let mut names = hosts::with_config();
    names.sort_unstable();
    for what in ["skill file", "plugin folder"] {
        for name in &names {
            let host = &hosts::all()[*name];
            let places = if what == "skill file" {
                &host.skill
            } else {
                &host.plugin
            };
            for (scope, place) in places {
                let base: &Path = if scope == "workspace" {
                    &roots.cwd
                } else {
                    &roots.home
                };
                let path = crate::roots::under(base, place);
                if is_meant(name, scope) && path.exists() && left.iter().all(|(p, _)| *p != path) {
                    left.push((path, what));
                }
            }
        }
    }
    left
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_parts_of_a_plugin_are_there() {
        assert!(serde_json::from_str::<Map<String, Value>>(PLUGIN).is_ok());
        assert!(SKILL.contains("cymatix-context"));
    }
}
