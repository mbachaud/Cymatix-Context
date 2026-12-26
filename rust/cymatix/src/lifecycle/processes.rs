//! Which processes are Cymatix, and which install each belongs to
//! (`lifecycle/processes.py`).

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;

use super::owner::{is_absolute, is_python, stem, Owners, Whose};

const SERVER_APP: &str = "cymatix_context._asgi:app";

/// A process as the system shows it.
#[derive(Clone, Debug, Default)]
pub struct Raw {
    pub pid: u32,
    pub parent: Option<u32>,
    /// The file that runs, with links resolved.
    pub exe: Option<PathBuf>,
    /// The program as it was started, as a full path where that is known: in an
    /// environment, Python is often a link out of it.
    pub started: String,
    pub line: Vec<String>,
    /// Another account started it.
    pub is_foreign: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Kind {
    Launcher,
    Server,
    Telemetry,
    Mcp,
}

impl Kind {
    pub fn name(self) -> &'static str {
        match self {
            Self::Launcher => "launcher",
            Self::Server => "server",
            Self::Telemetry => "telemetry",
            Self::Mcp => "mcp",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Owner {
    This,
    Other,
    Unknown,
    /// It started this command, so it cannot be ended from here.
    Parent,
    /// Of another account.
    Foreign,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Process {
    /// 0: something answers on the port, but it is not known what.
    pub pid: u32,
    pub kind: Kind,
    pub owner: Owner,
    pub port: Option<u16>,
    pub line: Vec<String>,
}

// -- What it is ----------------------------------------------------------------

fn kind_of_script(stem: &str, args: &[String]) -> Option<Kind> {
    let word = |at: usize| args.get(at).map(String::as_str);
    let is_mcp = word(0) == Some("mcp") && word(1) == Some("serve");
    match (stem, word(0)) {
        ("cymatix-server", _) | ("cymatix" | "cymatix-rs", Some("serve")) => Some(Kind::Server),
        ("cymatix-launcher", _)
        | ("cymatix" | "cymatix-rs" | "cymatix-engine", Some("launcher")) => Some(Kind::Launcher),
        ("cymatix" | "cymatix-rs", _) if is_mcp => Some(Kind::Mcp),
        ("cymatix-engine", Some("mcp")) => Some(Kind::Mcp),
        ("cymatix-engine", Some("cli")) => kind_of_script("cymatix", &args[1..]),
        _ => None,
    }
}

fn kind_of_module(module: &str, args: &[String]) -> Option<Kind> {
    match module.strip_prefix("cymatix_context.")? {
        "launcher" | "launcher.app" => Some(Kind::Launcher),
        "mcp_server" | "mcp.mcp_server" => Some(Kind::Mcp),
        "server" | "_asgi" => Some(Kind::Server),
        "desktop_entry" => kind_of_script("cymatix-engine", args),
        "cli" => kind_of_script("cymatix", args),
        _ => None,
    }
}

pub fn classify(line: &[String]) -> Option<Kind> {
    let (program, args) = line.split_first()?;
    let stem = stem(program);
    let is_python = is_python(&stem);
    let runs_app = args.iter().any(|arg| arg == SERVER_APP);
    if (is_python || ["uvicorn", "cymatix-engine"].contains(&stem.as_str())) && runs_app {
        return Some(Kind::Server);
    }
    if !is_python {
        // Those of the telemetry are in a folder of this name in the source.
        let path = program.replace('\\', "/");
        let is_telemetry = path.contains("/tools/native-otel/") && is_absolute(program);
        return match is_telemetry {
            true => Some(Kind::Telemetry),
            false => kind_of_script(&stem, args),
        };
    }
    match args.iter().position(|arg| arg == "-m") {
        Some(at) if at + 1 < args.len() => kind_of_module(&args[at + 1], &args[at + 2..]),
        _ => {
            let (script, args) = args.split_first()?;
            kind_of_script(&self::stem(script), args)
        }
    }
}

fn port_of(line: &[String], kind: Kind) -> Option<u16> {
    if kind != Kind::Server {
        return None;
    }
    let usual = match line.first().map(|program| stem(program)).as_deref() {
        Some("cymatix") => Some(11437),
        // Its name, and its port, before the first release.
        Some("cymatix-rs") => Some(11442),
        _ => None,
    };
    let named = line.iter().enumerate().find_map(|(at, word)| {
        let after = || line.get(at + 1).map(String::as_str);
        let value = match word.strip_prefix("--port") {
            Some("") => after(),
            Some(rest) => rest.strip_prefix('='),
            None => None,
        };
        value?.parse().ok()
    });
    named.or(usual)
}

// -- Whose it is ---------------------------------------------------------------

/// The process and its parents, nearest first. Numbers are used again, so the
/// parents can go in a circle.
fn lineage(pid: u32, all: &HashMap<u32, &Raw>) -> Vec<u32> {
    let (mut out, mut next) = (Vec::new(), Some(pid));
    while let Some(pid) = next.filter(|pid| *pid > 0 && !out.contains(pid)) {
        let Some(process) = all.get(&pid) else { break };
        out.push(pid);
        next = process.parent;
    }
    out
}

fn whose(process: &Raw, owners: &Owners<'_>) -> Option<Whose> {
    if process.exe.as_ref().is_some_and(|exe| owners.is_ours(exe)) {
        return Some(Whose::This);
    }
    // One that runs Cymatix has it.
    is_absolute(&process.started).then(|| owners.of(&process.started, Whose::Other))
}

/// The process that was meant. On Windows the Python of an environment starts the
/// Python it was made with, with the same words, and that one says nothing about
/// where Cymatix is.
fn meant<'a>(process: &'a Raw, all: &HashMap<u32, &'a Raw>) -> &'a Raw {
    let words = |one: &'a Raw| one.line.get(1..).unwrap_or_default();
    let is_python = |one: &Raw| one.line.first().is_some_and(|p| is_python(&stem(p)));
    let parent = process.parent.and_then(|pid| all.get(&pid));
    let is_same =
        |one: &&&'a Raw| is_python(one) && is_python(process) && words(one) == words(process);
    parent.filter(is_same).map_or(process, |one| *one)
}

/// Ours when it, or a process of Cymatix that started it, runs from here. Other
/// parents say nothing.
fn owner(process: &Raw, all: &HashMap<u32, &Raw>, owners: &Owners<'_>) -> Owner {
    let ours = lineage(process.pid, all).into_iter().any(|pid| {
        let one = all[&pid];
        classify(&one.line).is_some() && whose(one, owners) == Some(Whose::This)
    });
    match whose(meant(process, all), owners) {
        _ if ours => Owner::This,
        Some(Whose::Other) => Owner::Other,
        _ => Owner::Unknown,
    }
}

/// The one server whose port is only a guess, as it is that of its settings.
fn only_guess(found: &[Process], answers: &[(u16, u32)]) -> Option<usize> {
    let is_guess = |one: &Process| {
        let program = one.line.first().map(|program| stem(program));
        let says_port = one.line.iter().any(|word| word.starts_with("--port"));
        let answers = answers.iter().any(|(port, _)| one.port == Some(*port));
        one.kind == Kind::Server && program.as_deref() == Some("cymatix") && !says_port && !answers
    };
    let mut all = found.iter().enumerate().filter(|(_, one)| is_guess(one));
    match (all.next(), all.next()) {
        (Some((at, _)), None) => Some(at),
        _ => None,
    }
}

/// The processes of Cymatix besides `own`. `answers` tells for some ports which
/// process says that it serves there, 0 when it does not say.
pub fn find(all: &[Raw], own: u32, answers: &[(u16, u32)], owners: &Owners<'_>) -> Vec<Process> {
    let by_pid: HashMap<u32, &Raw> = all.iter().map(|one| (one.pid, one)).collect();
    let parents: HashSet<u32> = lineage(own, &by_pid).into_iter().collect();
    let others = all.iter().filter(|one| one.pid != own);
    let mut found: Vec<Process> = others
        .filter_map(|one| {
            let kind = classify(&one.line)?;
            let is_parent = parents.contains(&one.pid);
            Some(Process {
                pid: one.pid,
                kind,
                owner: match is_parent {
                    true => Owner::Parent,
                    false if one.is_foreign => Owner::Foreign,
                    false => owner(one, &by_pid, owners),
                },
                port: port_of(&one.line, kind),
                line: one.line.clone(),
            })
        })
        .collect();
    for (port, pid) in answers {
        if *pid == own || parents.contains(pid) {
            continue;
        }
        // Only one can listen there, so it need not say which it is.
        let is_it = |one: &Process| match pid {
            0 => one.port == Some(*port),
            pid => one.pid == *pid,
        };
        let at = found.iter().position(is_it);
        let at = at.or_else(|| (*pid == 0).then(|| only_guess(&found, answers)).flatten());
        match at.map(|at| &mut found[at]) {
            Some(one) => one.port = Some(*port),
            // Whatever answers there chooses the number it names. One that is
            // not in the list of servers is not trusted.
            None => found.push(Process {
                pid: 0,
                kind: Kind::Server,
                owner: Owner::Unknown,
                port: Some(*port),
                line: Vec::new(),
            }),
        }
    }
    found
}
