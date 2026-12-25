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

/// One that `status` asks which server it uses.
#[derive(Deserialize)]
struct StatusHost {
    host: String,
    /// Counts only when no other one is set up.
    is_fallback: bool,
    configs: Vec<(String, String)>,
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
}

/// Every file a chat program reads, in the home folder and in the project.
pub fn targets(roots: &Roots) -> Vec<Target> {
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
                }));
            }
        }
    }
    for (name, host) in all() {
        out.extend(host.plugin.iter().map(|(scope, place)| Target {
            host: name,
            scope: scope.clone(),
            path: under(base(roots, scope), place).join("mcp_config.json"),
        }));
    }
    out
}

// -- Which server the chat here uses -------------------------------------------

/// The address the only chat program that is set up here uses, project before
/// home folder (`discover_profile`). `None` when there is none, or several.
pub fn configured_url(roots: &Roots) -> Option<String> {
    for scope in ["workspace", "user"] {
        let mut found: Vec<(&StatusHost, Option<String>)> = Vec::new();
        for profile in &TABLES.status {
            let configs = profile.configs.iter().filter(|(s, _)| s == scope);
            let mut paths: Vec<_> = configs.map(|(_, p)| under(base(roots, scope), p)).collect();
            if profile.configs.is_empty() && scope == "user" {
                paths.push(under(&roots.home, &TABLES.claude_desktop[roots.platform]));
            }
            // The first file that knows us counts.
            let entry = paths.iter().find_map(|path| entry_in(path, &profile.host));
            found.extend(entry.map(|url| (profile, url)));
        }
        if found.iter().any(|(profile, _)| !profile.is_fallback) {
            found.retain(|(profile, _)| !profile.is_fallback);
        }
        match found.len() {
            0 => {}
            1 => return found.remove(0).1,
            _ => return None,
        }
    }
    None
}

/// Whether this file has an entry for us, and the address in it.
fn entry_in(path: &Path, host: &str) -> Option<Option<String>> {
    let format = all()[host].format;
    if !path.is_file() {
        return None;
    }
    let data = load(path, format)
        .map_err(|e| log::warn!("a chat program's settings were not read: {e}"))
        .ok()?;
    let servers = data.get(match format {
        Format::Json => "mcpServers",
        Format::Toml => "mcp_servers",
    })?;
    // One of the wrong shape was meant for us just the same.
    let Value::Object(servers) = servers else {
        return Some(None);
    };
    match servers.get("cymatix-context").filter(|e| !e.is_null()) {
        Some(entry) => {
            let url = entry["env"]["CYMATIX_MCP_URL"].as_str();
            Some(url.map(String::from))
        }
        None => {
            let is_ours = |name: &String| {
                let name = name.to_lowercase().replace('_', "-");
                name.starts_with("cymatix")
            };
            servers.keys().any(is_ours).then_some(None)
        }
    }
}
