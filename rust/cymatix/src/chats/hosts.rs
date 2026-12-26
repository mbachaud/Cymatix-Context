//! The chat programs Cymatix can be connected to, and where each keeps its
//! settings. Python writes the table: `scripts/parity/chat_hosts.py`.

use std::path::{Path, PathBuf};
use std::sync::LazyLock;

use indexmap::IndexMap;
use serde::Deserialize;
use serde_json::Value;

use super::entries::load;
use crate::roots::{under, Roots};

/// From the scope, `workspace` or `user`, to a path in the project or in the
/// home folder.
type Places = IndexMap<String, String>;

#[derive(Deserialize)]
pub struct Host {
    config: Places,
    pub default_scope: String,
    pub format: Format,
    /// The keys that lead to the servers in its file.
    pub container: Vec<String>,
    #[serde(rename = "type")]
    pub entry_type: Option<String>,
    pub agent_kind: String,
    pub skill: Places,
    pub plugin: Places,
    pub plugin_default_scope: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Format {
    Json,
    Toml,
}

#[derive(Deserialize)]
struct Tables {
    hosts: IndexMap<String, Host>,
    status: Vec<StatusHost>,
    claude_desktop: IndexMap<String, String>,
}

/// One whose settings `status` and the dashboard look at.
#[derive(Deserialize)]
pub struct StatusHost {
    pub host: String,
    pub name: String,
    /// Counts only when no other one is set up.
    is_fallback: bool,
    configs: Vec<(String, String)>,
    skills: Vec<(String, String)>,
    /// Where in the home folder it notes which servers are switched off.
    pub activation_record: Option<String>,
}

static TABLES: LazyLock<Tables> = LazyLock::new(|| {
    serde_json::from_str(include_str!("hosts.json")).expect("the table is a part of this program")
});

pub fn all() -> &'static IndexMap<String, Host> {
    &TABLES.hosts
}

fn names(is_wanted: impl Fn(&Host) -> bool) -> Vec<&'static str> {
    let wanted = all().iter().filter(|(_, host)| is_wanted(host));
    let mut names: Vec<&str> = wanted.map(|(name, _)| name.as_str()).collect();
    names.sort_unstable();
    names
}

pub fn with_config() -> Vec<&'static str> {
    names(|_| true)
}

pub fn with_skill() -> Vec<&'static str> {
    names(|host| !host.skill.is_empty())
}

pub fn with_plugin() -> Vec<&'static str> {
    names(|host| !host.plugin.is_empty())
}

fn base<'a>(roots: &'a Roots, scope: &str) -> &'a Path {
    match scope {
        "workspace" => &roots.cwd,
        _ => &roots.home,
    }
}

/// The file with the settings of a chat program.
pub fn config_path(name: &str, scope: &str, roots: &Roots) -> Result<PathBuf, String> {
    if name == "claude-desktop" {
        return Ok(claude_desktop(roots));
    }
    let place = all().get(name).and_then(|host| host.config.get(scope));
    let place = place.ok_or_else(|| format!("{name} has no {scope} MCP config"))?;
    Ok(under(base(roots, scope), place))
}

/// It has no settings for a project.
fn claude_desktop(roots: &Roots) -> PathBuf {
    match &roots.appdata {
        Some(appdata) if roots.platform == "win32" => {
            under(appdata, "Claude/claude_desktop_config.json")
        }
        _ => under(&roots.home, &TABLES.claude_desktop[roots.platform]),
    }
}

/// Where it looks for the text that tells a model how to use Cymatix.
pub fn skill_path(name: &str, scope: &str, roots: &Roots) -> Result<PathBuf, String> {
    place_of(&all()[name].skill, name, scope, roots, "skill")
}

pub fn plugin_folder(name: &str, scope: &str, roots: &Roots) -> Result<PathBuf, String> {
    place_of(&all()[name].plugin, name, scope, roots, "plugin")
}

fn place_of(
    places: &Places,
    name: &str,
    scope: &str,
    roots: &Roots,
    what: &str,
) -> Result<PathBuf, String> {
    if places.is_empty() {
        return Err(format!("{name} has no native {what} install path"));
    }
    let place = places.get(scope);
    let place = place.ok_or_else(|| format!("{name} has no {scope} {what} install path"))?;
    Ok(under(base(roots, scope), place))
}

/// A file that can hold an entry of ours.
pub struct Target {
    pub host: &'static str,
    pub scope: String,
    pub path: PathBuf,
    /// The project it is in: it must not lead out of it.
    pub project: Option<PathBuf>,
}

/// The project that settings, a skill or a plugin of ours is in, by where chat
/// programs have them there. `None` for what is at its place in the home folder.
pub fn project_of(path: &Path, home: &Path) -> Option<PathBuf> {
    let places = |scope: &'static str| {
        let hosts = all().values();
        let places = hosts.flat_map(|host| [&host.config, &host.skill, &host.plugin]);
        places.filter_map(move |places| places.get(scope))
    };
    if places("user").any(|place| path == under(home, place)) {
        return None;
    }
    let parts = |place: &String| place.split('/').count();
    let fits = places("workspace").filter(|place| path.ends_with(under(Path::new(""), place)));
    // The longest one is the most that can be checked.
    let depth = fits.map(parts).max().unwrap_or(1);
    path.ancestors().nth(depth).map(PathBuf::from)
}

/// Every file a chat program reads, in the home folder and in the project.
pub fn targets(roots: &Roots) -> Vec<Target> {
    let project = |scope: &str| (scope == "workspace").then(|| roots.cwd.clone());
    let mut out = Vec::new();
    for (name, host) in all() {
        for scope in ["user", "workspace"] {
            // An empty table is the one program whose path is worked out.
            let is_there = match host.config.is_empty() {
                true => scope == "user",
                false => host.config.contains_key(scope),
            };
            if let Some(path) = is_there.then(|| config_path(name, scope, roots)) {
                out.extend(path.ok().map(|path| Target {
                    host: name,
                    scope: scope.into(),
                    path,
                    project: project(scope),
                }));
            }
        }
    }
    for (name, host) in all() {
        out.extend(host.plugin.iter().map(|(scope, place)| Target {
            host: name,
            scope: scope.clone(),
            path: under(base(roots, scope), place).join("mcp_config.json"),
            project: project(scope),
        }));
    }
    out
}

// -- Which chat program is set up here ----------------------------------------

/// What was found by looking at the settings of all of them.
pub enum Chosen {
    None,
    /// It is not known which one is meant.
    Several,
    One(&'static StatusHost, Setup),
}

/// The entry for us in the settings of a chat program.
pub struct Setup {
    pub path: PathBuf,
    /// It starts our tools and names a server.
    pub is_canonical: bool,
    /// `Null` when only something like it is there.
    pub entry: Value,
}

impl Setup {
    /// A text in the environment it gives to our tools.
    pub fn env(&self, name: &str) -> Option<&str> {
        self.entry["env"][name].as_str()
    }
}

impl StatusHost {
    /// Its text about how to use Cymatix: the one that is there, else where
    /// it would be looked for first.
    pub fn skill(&self, roots: &Roots) -> PathBuf {
        let paths = self.skills.iter();
        let mut paths = paths.map(|(scope, path)| under(base(roots, scope), path));
        let first = paths.next().expect("each has a place for it");
        match first.is_file() {
            true => first,
            false => paths.find(|path| path.is_file()).unwrap_or(first),
        }
    }
}

/// The only chat program that is set up here, project before home folder
/// (`discover_profile`).
pub fn chosen(roots: &Roots) -> Chosen {
    for scope in ["workspace", "user"] {
        let mut found: Vec<(&StatusHost, Setup)> = Vec::new();
        for profile in &TABLES.status {
            let configs = profile.configs.iter().filter(|(s, _)| s == scope);
            let mut paths: Vec<_> = configs.map(|(_, p)| under(base(roots, scope), p)).collect();
            if profile.configs.is_empty() && scope == "user" {
                paths.push(under(&roots.home, &TABLES.claude_desktop[roots.platform]));
            }
            // The first file that knows us counts.
            let setup = paths.iter().find_map(|path| setup_in(path, &profile.host));
            found.extend(setup.map(|setup| (profile, setup)));
        }
        if found.iter().any(|(profile, _)| !profile.is_fallback) {
            found.retain(|(profile, _)| !profile.is_fallback);
        }
        match found.len() {
            0 => {}
            1 => {
                let (host, setup) = found.remove(0);
                return Chosen::One(host, setup);
            }
            _ => return Chosen::Several,
        }
    }
    Chosen::None
}

/// The address the chat program that is set up here uses.
pub fn configured_url(roots: &Roots) -> Option<String> {
    match chosen(roots) {
        Chosen::One(_, setup) => setup.env("CYMATIX_MCP_URL").map(String::from),
        _ => None,
    }
}

fn setup_in(path: &Path, host: &str) -> Option<Setup> {
    let format = all()[host].format;
    if !path.is_file() {
        return None;
    }
    let mut data = load(path, format)
        // Without the reason, which can hold a part of the file.
        .map_err(|_| log::warn!("the settings of {host} were not read"))
        .ok()?;
    let servers = data.get_mut(match format {
        Format::Json => "mcpServers",
        Format::Toml => "mcp_servers",
    })?;
    let setup = |entry: Value| {
        Some(Setup {
            path: path.to_path_buf(),
            is_canonical: is_canonical(&entry),
            entry,
        })
    };
    // What has the wrong shape was meant for us just the same.
    let servers = match servers {
        Value::Null => return None,
        Value::Object(servers) => servers,
        _ => return setup(Value::Null),
    };
    match servers.get_mut("cymatix-context").map(Value::take) {
        Some(entry @ Value::Object(_)) => setup(entry),
        Some(_) => setup(Value::Null),
        None => {
            let is_ours = |name: &String| {
                let name = name.to_lowercase().replace('_', "-");
                name.starts_with("cymatix")
            };
            servers.keys().any(is_ours).then(|| setup(Value::Null))?
        }
    }
}

/// Whether it starts the tools of either version, and names a server.
fn is_canonical(entry: &Value) -> bool {
    let args: Option<Vec<&str>> = entry["args"]
        .as_array()
        .and_then(|args| args.iter().map(Value::as_str).collect());
    let args = args.unwrap_or_default();
    let command = entry["command"].as_str().unwrap_or_default();
    let is_python = command == "python" && args == ["-m", "cymatix_context.mcp_server"];
    let program = command.rsplit(['/', '\\']).next().unwrap_or_default();
    let program = program.to_lowercase();
    let program = program.strip_suffix(".exe").unwrap_or(&program);
    let is_rust =
        ["cymatix", "cymatix-rs"].contains(&program) && args.starts_with(&["mcp", "serve"]);
    let url = entry["env"]["CYMATIX_MCP_URL"].as_str();
    (is_python || is_rust) && url.is_some_and(|url| !url.is_empty())
}
