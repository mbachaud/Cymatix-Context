//! Plugins run in the Python server only. Here one is noticed, so that a
//! plugin that guards the store is not passed over in silence.
//!
//! Plugins installed as Python packages cannot be seen from here; the launcher
//! looks for those before it starts this server.

use std::io::ErrorKind;
use std::path::{Path, PathBuf};

use cymatix_core::config::Plugins;
use serde_json::Value;

use crate::{Env, ServerError};

/// What a plugin may offer that decides who can do what, or keeps the record
/// of it.
const GUARDS: [&str; 6] = [
    "auth",
    "authz",
    "retrieval_scope",
    "audit",
    "ingest_policy",
    "classify_route",
];

/// Refuses to start beside a plugin that controls access. Whether its
/// signature is good does not matter: somebody meant it to be there.
pub fn refuse_guards(config: &Plugins, env: Env<'_>) -> Result<(), ServerError> {
    let folder = match config.dir.as_str() {
        "" => default_folder(env),
        dir => Some(PathBuf::from(dir)),
    };
    let Some(folder) = folder.filter(|_| config.enabled) else {
        return Ok(());
    };
    let entries = match std::fs::read_dir(&folder) {
        Ok(entries) => entries,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(()), // the normal case
        Err(e) => {
            let folder = folder.display();
            let problem = format!("cannot tell which plugins there are in {folder}: {e}");
            return Err(ServerError(problem));
        }
    };
    let mut guards = Vec::new();
    for entry in entries.flatten().filter(|e| e.path().is_dir()) {
        let name = entry.file_name().to_string_lossy().into_owned();
        if config.disabled.contains(&name) {
            continue;
        }
        if is_guard(&entry.path()) {
            guards.push(name);
        } else {
            log::warn!("plugin {name} is not used: this version runs no plugins");
        }
    }
    if guards.is_empty() {
        return Ok(());
    }
    guards.sort();
    Err(ServerError(format!(
        "this version runs no plugins, and these control access: {}. Use the Python server, or \
         name them in [plugins] disabled",
        guards.join(", ")
    )))
}

/// A manifest that cannot be read is no guard; Python skips such a plugin too.
fn is_guard(plugin: &Path) -> bool {
    let manifest = std::fs::read(plugin.join("plugin.json")).unwrap_or_default();
    let manifest: Value = serde_json::from_slice(&manifest).unwrap_or_default();
    let offers = manifest["capabilities"].as_array();
    let mut offers = offers.into_iter().flatten().filter_map(Value::as_str);
    offers.any(|offer| GUARDS.contains(&offer))
}

/// `platformdirs.user_data_dir("cymatix")`, where Python looks.
fn default_folder(env: Env<'_>) -> Option<PathBuf> {
    let path = |name: &str| env(name).filter(|v| !v.is_empty()).map(PathBuf::from);
    let data = if cfg!(windows) {
        path("LOCALAPPDATA")?.join("cymatix")
    } else if cfg!(target_os = "macos") {
        path("HOME")?.join("Library/Application Support")
    } else {
        path("XDG_DATA_HOME").or_else(|| Some(path("HOME")?.join(".local/share")))?
    };
    Some(data.join("cymatix").join("plugins"))
}
