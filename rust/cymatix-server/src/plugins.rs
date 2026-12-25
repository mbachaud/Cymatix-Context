//! Until the server asks plugins who may do what, it does not start beside one
//! that controls access: it must not be passed over in silence.
//!
//! Plugins installed as Python packages cannot be seen from here; the launcher
//! looks for those before it starts this server.

use std::collections::BTreeSet;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};

use cymatix_core::config::Config;
use cymatix_plugins::{folder_of, Part};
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
pub fn refuse_guards(config: &Config, env: Env<'_>) -> Result<(), ServerError> {
    if !config.plugins.enabled {
        return Ok(());
    }
    let mut folders: Vec<PathBuf> = folder_of(config, &env).into_iter().collect();
    let named = config.plugins.dir.as_str();
    if !named.is_empty() {
        // Where Python looks. It is the same folder for a full path, and for
        // settings that lie in the working folder.
        folders.push(named.into());
    }
    let mut guards = BTreeSet::new();
    let mut is_there = false;
    for folder in &folders {
        let entries = match std::fs::read_dir(folder) {
            Ok(entries) => entries,
            Err(e) if e.kind() == ErrorKind::NotFound => continue,
            Err(e) => {
                let folder = folder.display();
                let problem = format!("cannot tell which plugins there are in {folder}: {e}");
                return Err(ServerError(problem));
            }
        };
        is_there = true;
        for entry in entries.flatten().filter(|e| e.path().is_dir()) {
            let name = entry.file_name().to_string_lossy().into_owned();
            if !config.plugins.disabled.contains(&name) && is_guard(&entry.path()) {
                guards.insert(name);
            }
        }
    }
    if !is_there && !named.is_empty() {
        log::warn!("[plugins] dir = {named:?} is not there, so no plugin of it is used");
    }
    if guards.is_empty() {
        return Ok(());
    }
    let guards: Vec<String> = guards.into_iter().collect();
    Err(ServerError(format!(
        "this version does not ask plugins yet who may do what, and these control access: {}. Use the Python server, or \
         name them in [plugins] disabled",
        guards.join(", ")
    )))
}

/// A manifest that cannot be read is no guard; Python skips such a plugin too.
fn is_guard(plugin: &Path) -> bool {
    let manifest = std::fs::read(plugin.join("plugin.json")).unwrap_or_default();
    let manifest: Value = serde_json::from_slice(&manifest).unwrap_or_default();
    let list = |name: &str| manifest[name].as_array().cloned().unwrap_or_default();
    let is_old = |offer: &Value| offer.as_str().is_some_and(|offer| GUARDS.contains(&offer));
    let is_new = |offer: Value| {
        let part = serde_json::from_value::<Part>(offer);
        part.is_ok_and(Part::controls_access)
    };
    list("capabilities").iter().any(is_old) || list("provides").into_iter().any(is_new)
}
