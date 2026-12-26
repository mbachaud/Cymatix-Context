//! `status`: whether the store, the settings and the servers are fine.

use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::Duration;

use clap::Args;
use cymatix_core::config::Config;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

use super::{client, load_config, Env};
use crate::chats::entries::{self, Starts};
use crate::chats::hosts::{self, configured_url};
use crate::ingest::plain;
use crate::lifecycle::machine::{Computer, Machine};
use crate::lifecycle::python::is_command;
use crate::output::print_wire;
use crate::roots::Roots;

/// The store or the settings are not usable.
const NOT_WELL: u8 = 3;
const PATIENCE_S: f64 = 10.0;
const MOST_PATIENCE_S: f64 = 60.0;
/// No health report is longer.
const MAX_REPLY: usize = 64 * 1024;

#[derive(Args)]
pub struct Options {
    /// Answer as JSON
    #[arg(long)]
    json: bool,
    /// Do not ask the servers
    #[arg(long)]
    no_network: bool,
    /// The settings [default: CYMATIX_CONFIG, else ./cymatix.toml]
    #[arg(long, value_name = "FILE")]
    config: Option<PathBuf>,
}

pub fn run(options: &Options, env: Env<'_>) -> ExitCode {
    let config = load_config(options.config.as_deref(), env);
    if let Err(e) = &config {
        log::warn!("the settings cannot be read, so this looks at genome.db: {e}");
    }
    let store = config.as_ref().map(|config| config.genome.path.as_str());
    let mut genome = look_at_store(&plain(Path::new(store.unwrap_or("genome.db"))));
    let shown = options.config.as_ref().map(|path| path.to_string_lossy());
    let settings = look_at_settings(&config, shown.as_deref().unwrap_or("(defaults)"));
    if config.is_err() {
        genome["path_source"] = "fallback_default".into();
    }
    let mut report = json!({"genome": genome, "config": settings});
    if !options.no_network {
        let (server, launcher) = look_at_servers(env);
        report["server"] = server;
        report["launcher"] = launcher;
    }
    if let Some(left) = look_for_python(env) {
        report["python_version"] = left;
    }

    let problem = [("genome", "reachable"), ("config", "valid")]
        .into_iter()
        .find(|(part, is_fine)| report[part][is_fine] != true)
        .map(|(part, _)| report[part]["next_action"].clone());
    let is_well = problem.is_none();
    report["next_action"] = problem.unwrap_or_else(|| next_step(&report).into());

    if options.json {
        let wire = config.map_or("legacy".into(), |config| config.budget.wire_format);
        print_wire(report, &wire);
    } else {
        print(&report);
    }
    match is_well {
        true => ExitCode::SUCCESS,
        false => NOT_WELL.into(),
    }
}

fn next_step(report: &Value) -> String {
    let is_down = |name: &&str| report.get(name).is_some_and(|it| it["reachable"] != true);
    let down: Vec<&str> = ["server", "launcher"].into_iter().filter(is_down).collect();
    match down.is_empty() {
        true => "Healthy \u{2014} try `cymatix query \"...\"`.".into(),
        false => format!(
            "Genome + config OK, but {} down \u{2014} start with `cymatix serve` / \
             `cymatix launcher`, or pass --no-network for an offline check.",
            down.join(" and ")
        ),
    }
}

fn print(report: &Value) {
    let text = |value: &Value| value.as_str().unwrap_or("?").to_string();
    let genome = &report["genome"];
    let is_there = genome["reachable"] == true;
    let word = |is_up: bool| if is_up { "up" } else { "down" };
    println!("Genome: {} ({})", word(is_there), text(&genome["path"]));
    match is_there {
        true => println!("  gene_count: {}", genome["gene_count"]),
        false => println!("  fix: {}", text(&genome["next_action"])),
    }
    let config = &report["config"];
    let is_valid = config["valid"] == true;
    let state = if is_valid { "valid" } else { "invalid" };
    println!("Config: {state} ({})", text(&config["path"]));
    if !is_valid {
        println!("  fix: {}", text(&config["next_action"]));
    }
    if let Some(server) = report.get("server") {
        let is_up = server["reachable"] == true;
        println!("Server: {} ({})", word(is_up), text(&server["url"]));
    }
    let left = &report["python_version"];
    if let Some(command) = left["command"].as_str() {
        println!("Python version: `cymatix` in a terminal starts it, not this program ({command})");
        println!("  fix: {}", text(&left["next_action"]));
    }
    for chat in left["chats"].as_array().into_iter().flatten() {
        println!(
            "Chat that starts the Python version: {}",
            text(&chat["path"])
        );
        println!("  fix: {}", text(&chat["next_action"]));
    }
    println!("\nNext action: {}", text(&report["next_action"]));
}

// -- The store and the settings ------------------------------------------------

fn look_at_store(path: &Path) -> Value {
    let shown = path.display().to_string();
    if !path.exists() {
        let next = format!(
            "Create the genome by ingesting content: `cymatix ingest <path>`. Expected at {shown}."
        );
        return json!({
            "reachable": false,
            "path": shown,
            "error": "file_not_found",
            "next_action": next,
        });
    }
    let count = || -> rusqlite::Result<i64> {
        let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let conn = Connection::open_with_flags(path, flags)?;
        conn.busy_timeout(Duration::from_secs(2))?;
        conn.query_row("SELECT COUNT(*) FROM genes", [], |row| row.get(0))
    };
    match count() {
        Ok(count) => json!({
            "reachable": true,
            "path": shown,
            "gene_count": count,
            "next_action": "",
        }),
        Err(e) => json!({
            "reachable": false,
            "path": shown,
            "error": "not_a_cymatix_genome",
            "detail": e.to_string(),
            "next_action":
                "Delete the file and re-ingest, or point [genome] path at the correct DB.",
        }),
    }
}

fn look_at_settings(config: &Result<Config, String>, shown: &str) -> Value {
    match config {
        Ok(config) => json!({
            "valid": true,
            "path": shown,
            "genome_path": config.genome.path,
            "server_port": config.server.port,
        }),
        Err(e) => json!({
            "valid": false,
            "path": shown,
            "error": "ConfigError",
            "detail": e,
            "next_action": "Fix the [genome]/[server]/... sections in cymatix.toml.",
        }),
    }
}

// -- What is left of the Python version ----------------------------------------

/// Its command when that comes first on the `PATH`, and the chat programs that
/// start it. `None` when there is neither.
fn look_for_python(env: Env<'_>) -> Option<Value> {
    let mut left = json!({});
    let first = Computer::new(env).command("cymatix");
    if let Some(command) = first.filter(|path| is_command(path)) {
        left["command"] = command.display().to_string().into();
        left["next_action"] = "Remove it where it is installed: `pip uninstall cymatix-context`, \
                               `pipx uninstall cymatix-context` or `uv tool uninstall \
                               cymatix-context`. The store stays."
            .into();
    }
    let chats = chats_with_python(env);
    if !chats.is_empty() {
        left["chats"] = chats.into();
    }
    left.as_object()
        .is_some_and(|left| !left.is_empty())
        .then_some(left)
}

fn chats_with_python(env: Env<'_>) -> Vec<Value> {
    let Ok(roots) = Roots::real(env) else {
        return Vec::new();
    };
    let targets = hosts::targets(&roots);
    let (entries, _) = entries::scan(&targets);
    let mut out: Vec<Value> = Vec::new();
    for entry in entries.iter().filter(|one| one.starts == Starts::Python) {
        let path = entry.path.display().to_string();
        // Several programs can read one file.
        if out
            .iter()
            .any(|o| o["path"] == *path && o["name"] == *entry.name)
        {
            continue;
        }
        let same = |target: &&hosts::Target| target.path == entry.path && target.host == entry.host;
        let scope = targets
            .iter()
            .find(same)
            .map(|target| target.scope.as_str());
        let lane = entry.name.strip_prefix("cymatix-context-");
        let lane = lane
            .map(|lane| format!(" --lane {lane}"))
            .unwrap_or_default();
        let command = format!(
            "cymatix mcp install --host {} --scope {}{lane}",
            entry.host,
            scope.unwrap_or("user")
        );
        out.push(json!({
            "host": entry.host,
            "name": entry.name,
            "path": path,
            "next_action": command,
        }));
    }
    out
}

// -- The servers ---------------------------------------------------------------

fn address(env: Env<'_>, name: &str, otherwise: &str) -> String {
    let url = env(name).unwrap_or_else(|| otherwise.into());
    url.trim_end_matches('/').to_string()
}

/// The server that is meant when none is named.
pub(super) fn server_url(env: Env<'_>) -> String {
    // What the chat program here is set up with comes first.
    let configured = match Roots::real(env) {
        Ok(roots) => configured_url(&roots),
        Err(e) => {
            log::warn!("the settings of chat programs were not read: {e}");
            None
        }
    };
    configured.unwrap_or_else(|| address(env, "CYMATIX_STATUS_URL", "http://127.0.0.1:11437"))
}

pub enum ServerToAsk {
    At(String),
    /// The settings name one on another computer, which is not asked for that.
    Elsewhere,
}

/// The server that was named here, else the one of the settings if it is on
/// this computer.
pub(super) fn server_to_ask(named: Option<&str>, env: Env<'_>) -> ServerToAsk {
    if let Some(url) = named {
        return ServerToAsk::At(url.into());
    }
    let url = server_url(env);
    let target = Target::read(&url);
    match target.request.is_some() && !target.is_local {
        true => ServerToAsk::Elsewhere,
        false => ServerToAsk::At(url),
    }
}

/// The Cymatix server and the launcher (`collect_status` in
/// `cli/cymatix_status.py`).
fn look_at_servers(env: Env<'_>) -> (Value, Value) {
    let patience = patience(env);
    let server = Target::read(&server_url(env));
    // Nobody named this one here, so it is not asked when it is far away.
    let health = server.request.as_ref().filter(|_| server.is_local);
    let health =
        health.and_then(|url| ask(&format!("{}/health", url.trim_end_matches('/')), patience));
    let is_up = health.is_some_and(|health| health["status"] == "ok");
    let launcher = Target::read(&address(
        env,
        "CYMATIX_LAUNCHER_URL",
        "http://127.0.0.1:11438",
    ));
    let state = launcher.request.as_ref();
    let state = state.and_then(|url| ask(&format!("{url}/api/state"), patience));
    let is_there = state.is_some_and(|state| state["cymatix"]["running"].is_boolean());
    (
        json!({"reachable": is_up, "url": server.shown}),
        json!({"reachable": is_there, "url": launcher.shown}),
    )
}

pub fn patience(env: Env<'_>) -> Duration {
    let Some(asked) = env("CYMATIX_STATUS_TIMEOUT_S") else {
        return Duration::from_secs_f64(PATIENCE_S);
    };
    let seconds = asked.trim().parse().unwrap_or(f64::NAN);
    let used = match seconds > 0.0 && f64::is_finite(seconds) {
        true => seconds.min(MOST_PATIENCE_S),
        false => PATIENCE_S,
    };
    if used != seconds {
        eprintln!("CYMATIX_STATUS_TIMEOUT_S={asked:?} is not used; waiting at most {used} seconds");
    }
    Duration::from_secs_f64(used)
}

/// What a server answers, whatever its status. `None` when nobody is there,
/// or when it is no object of JSON.
fn ask(url: &str, patience: Duration) -> Option<Value> {
    ask_as(url, false, None, patience, MAX_REPLY)
}

/// The same with a token, or as a POST without a body.
pub(super) fn ask_as(
    url: &str,
    posts: bool,
    token: Option<&str>,
    patience: Duration,
    max_reply: usize,
) -> Option<Value> {
    send(url, posts, token, patience, max_reply).flatten()
}

/// `None` when nobody is there, `Some(None)` when the answer is no object of
/// JSON (`_probe_json`).
pub fn probe(url: &str, patience: Duration) -> Option<Option<Value>> {
    send(url, false, None, patience, MAX_REPLY)
}

fn send(
    url: &str,
    posts: bool,
    token: Option<&str>,
    patience: Duration,
    max_reply: usize,
) -> Option<Option<Value>> {
    use std::io::Read;
    let client = client(patience).ok()?;
    let mut request = match posts {
        true => client.post(url),
        false => client.get(url),
    };
    if let Some(token) = token {
        request = request.bearer_auth(token);
    }
    let reply = request.send().ok()?;
    if reply.status().is_redirection() {
        return None;
    }
    let mut body = Vec::new();
    let limit = max_reply as u64 + 1;
    let is_whole = reply.take(limit).read_to_end(&mut body).is_ok() && body.len() <= max_reply;
    let answer = is_whole.then(|| serde_json::from_slice(&body).ok());
    Some(answer.flatten().filter(Value::is_object))
}

pub struct Target {
    /// `None` when it must not be asked.
    pub request: Option<String>,
    pub is_local: bool,
    /// Without anything secret an address can hold.
    shown: String,
    port: Option<u16>,
}

impl Target {
    /// `_validate_status_base_url` and `_reported_url`.
    pub fn read(url: &str) -> Self {
        let bad = Self {
            request: None,
            is_local: false,
            shown: "<invalid URL>".into(),
            port: None,
        };
        let Some((scheme, rest)) = url.split_once("://").filter(|_| url.len() <= 2048) else {
            return bad;
        };
        let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
        let (place, after) = rest.split_at(end);
        let (user, place) = place
            .rsplit_once('@')
            .map_or((None, place), |(u, p)| (Some(u), p));
        let (host, port) = match place.rsplit_once(':') {
            Some((host, port)) if !port.contains(']') => (host, Some(port)),
            _ => (place, None),
        };
        let port = port.filter(|port| !port.is_empty());
        if host.is_empty() || port.is_some_and(|port| port.parse::<u16>().is_err()) {
            return bad;
        }
        let path = after.split(['?', '#']).next().unwrap_or_default();
        let (scheme, host) = (scheme.to_lowercase(), host.to_lowercase());
        let usual = if scheme == "https" { 443 } else { 80 };
        let number = port.map_or(Some(usual), |port| port.parse().ok());
        let port = port.map(|port| format!(":{port}")).unwrap_or_default();
        let is_fine = ["http", "https"].contains(&scheme.as_str())
            && user.is_none()
            && path == after
            && !url.contains(|c: char| c <= ' ' || c == '\u{7f}');
        Self {
            request: is_fine.then(|| url.to_string()),
            is_local: is_loopback(&host),
            shown: format!("{scheme}://{host}{port}{path}"),
            port: number,
        }
    }

    /// Both are on this computer and have the same port.
    pub fn is_same_local(&self, other: &Self) -> bool {
        self.is_local && other.is_local && self.port == other.port
    }
}

pub fn is_loopback(host: &str) -> bool {
    let host = host.trim_end_matches('.');
    let address = host.trim_start_matches('[').trim_end_matches(']').parse();
    host == "localhost"
        || address.is_ok_and(|address: std::net::IpAddr| address.to_canonical().is_loopback())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_plain_addresses_are_asked() {
        let fine = Target::read("HTTP://LocalHost:11437/x");
        assert!(fine.is_local && fine.request.is_some());
        assert_eq!(fine.shown, "http://localhost:11437/x");
        for (url, shown) in [
            ("http://me:s3cret@127.0.0.1:1/", "http://127.0.0.1:1/"),
            ("http://127.0.0.1:1/?key=s3cret", "http://127.0.0.1:1/"),
            ("ftp://127.0.0.1", "ftp://127.0.0.1"),
            ("127.0.0.1:1", "<invalid URL>"),
            ("http://:80", "<invalid URL>"),
        ] {
            let target = Target::read(url);
            assert!(target.request.is_none(), "{url}");
            assert_eq!(target.shown, shown);
        }
        for host in ["[::1]", "127.9.9.9", "[::ffff:127.0.0.1]"] {
            assert!(Target::read(&format!("http://{host}:1")).is_local, "{host}");
        }
        assert!(!Target::read("http://localhost.example.org").is_local);
    }
}
