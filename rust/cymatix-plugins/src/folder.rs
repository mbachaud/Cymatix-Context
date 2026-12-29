//! The folder with the plugins (`plugins/loader.py`).

use std::fs;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};

use cymatix_core::config::{Config, Plugins};

use serde_json::Value;

use crate::manifest::{system, Manifest, Part};
use crate::signature::{is_link, verify, Key, Refused, MANIFEST, SIGNATURE};
use crate::version::admits;
use crate::TRUSTED;

/// What decides whether a plugin may run.
pub struct Rules<'a> {
    pub keys: &'a [Key],
    /// `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1`
    pub allows_unsigned: bool,
    /// The version of this program.
    pub core: &'a str,
}

/// A plugin that may run.
#[derive(Clone, Debug)]
pub struct Plugin {
    pub manifest: Manifest,
    /// The one for this system.
    pub program: PathBuf,
    dir: PathBuf,
    /// Checked again whenever it is started. Empty for an unsigned one.
    keys: Vec<Key>,
}

#[derive(Clone, Debug)]
pub struct Found {
    /// Its folder.
    pub name: String,
    pub version: String,
    pub is_signed: bool,
    /// It says so itself, also when it does not run, and one for the Python
    /// version too.
    pub controls_access: bool,
    /// Or why it does not run.
    pub plugin: Result<Plugin, String>,
}

impl Plugin {
    /// Whether it is still what was checked when it was found.
    pub(crate) fn is_unchanged(&self) -> Result<(), Refused> {
        match self.keys.is_empty() {
            true => Ok(()),
            false => verify(&self.dir, &self.keys).map(drop),
        }
    }
}

/// The folder with the plugins: the one the settings name, which lies beside
/// the settings file, else the usual one.
pub fn folder_of(config: &Config, env: &dyn Fn(&str) -> Option<String>) -> Option<PathBuf> {
    match config.plugins.dir.as_str() {
        "" => default_folder(env),
        dir => {
            let beside = Path::new(&config.source.path).parent();
            Some(beside.unwrap_or(Path::new("")).join(dir))
        }
    }
}

/// Whether the settings may lead to a plugin nobody signed. Those of the
/// folder somebody works in may not: they came with that project, and the
/// plugin could have too. A relative path means a file in that folder.
pub fn may_be_unsigned(config: &Config) -> bool {
    let source = &config.source;
    let is_chosen = source.via != "cwd" && Path::new(&source.requested).is_absolute();
    config.plugins.dir.is_empty() || is_chosen
}

/// Where plugins are when the settings do not say
/// (`platformdirs.user_data_dir("cymatix")`).
fn default_folder(env: &dyn Fn(&str) -> Option<String>) -> Option<PathBuf> {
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

/// What plugins for the Python version call the parts that decide who can do
/// what.
const OLD_GUARDS: [&str; 6] = [
    "auth",
    "authz",
    "retrieval_scope",
    "audit",
    "ingest_policy",
    "classify_route",
];

/// With a manifest that is there and cannot be read nobody can tell, so it
/// counts as one. A folder without any is no plugin.
fn is_guard(plugin: &Path) -> bool {
    let manifest = match fs::read(plugin.join(MANIFEST)) {
        Ok(manifest) => manifest,
        Err(e) => return e.kind() != ErrorKind::NotFound,
    };
    let manifest: Value = match serde_json::from_slice(&manifest) {
        Ok(Value::Object(fields)) => fields.into(),
        _ => return true,
    };
    let list = |name: &str| manifest[name].as_array().cloned().unwrap_or_default();
    let is_old = |offer: &Value| {
        offer
            .as_str()
            .is_some_and(|offer| OLD_GUARDS.contains(&offer))
    };
    let is_new = |offer: Value| {
        let part = serde_json::from_value::<Part>(offer);
        part.is_ok_and(Part::controls_access)
    };
    list("capabilities").iter().any(is_old) || list("provides").into_iter().any(is_new)
}

/// Every plugin the settings lead to, for a program of this version. Fails
/// when the folder is there and cannot be read: nobody knows then what is in
/// it.
pub fn find(
    config: &Config,
    env: &dyn Fn(&str) -> Option<String>,
    core: &str,
) -> Result<Vec<Found>, String> {
    let mut allows_unsigned = env("CYMATIX_ALLOW_UNSIGNED_PLUGINS").as_deref() == Some("1");
    if allows_unsigned && !may_be_unsigned(config) {
        log::warn!(
            "[plugins] dir leads to signed plugins only here; give CYMATIX_CONFIG the full path of \
             the settings file to allow others"
        );
        allows_unsigned = false;
    }
    let rules = Rules {
        keys: TRUSTED,
        allows_unsigned,
        core,
    };
    let Some(folder) = folder_of(config, env).filter(|_| config.plugins.enabled) else {
        return Ok(Vec::new());
    };
    match fs::read_dir(&folder) {
        Err(e) if e.kind() == ErrorKind::NotFound => {
            let named = &config.plugins.dir;
            if !named.is_empty() {
                log::warn!("[plugins] dir = {named:?} is not there, so no plugin of it is used");
            }
        }
        Err(e) => {
            let folder = folder.display();
            return Err(format!(
                "cannot tell which plugins there are in {folder}: {e}"
            ));
        }
        Ok(_) => {}
    }
    let mut found = discover(&config.plugins, &folder, &rules);
    // Python looks for a relative path in the working folder. A plugin there
    // that controls access was meant to, so nobody may pass it over.
    let named = Path::new(&config.plugins.dir);
    if named.is_relative() && !config.plugins.dir.is_empty() && !is_same(named, &folder) {
        let mut others = discover(&config.plugins, named, &rules);
        others.retain(|one| one.controls_access && !found.iter().any(|f| f.name == one.name));
        for one in &mut others {
            one.plugin = Err("it lies in the working folder, not beside the settings".into());
        }
        found.extend(others);
    }
    Ok(found)
}

fn is_same(a: &Path, b: &Path) -> bool {
    let real = |path: &Path| fs::canonicalize(path).ok();
    real(a).is_some_and(|a| Some(a) == real(b))
}

/// Looks at every folder in this one. No plugin runs for that.
pub fn discover(config: &Plugins, folder: &Path, rules: &Rules<'_>) -> Vec<Found> {
    if !config.enabled {
        return Vec::new();
    }
    // Usually there is none.
    let entries = fs::read_dir(folder).into_iter().flatten().flatten();
    let entries = entries.filter(|entry| entry.path().is_dir());
    let mut dirs: Vec<PathBuf> = entries.map(|entry| entry.path()).collect();
    dirs.sort();
    dirs.iter().map(|dir| look(dir, config, rules)).collect()
}

pub(crate) fn look(dir: &Path, config: &Plugins, rules: &Rules<'_>) -> Found {
    let name = dir.file_name().unwrap_or_default().to_string_lossy();
    let mut found = Found {
        name: name.into_owned(),
        version: "?".into(),
        is_signed: false,
        controls_access: is_guard(dir),
        plugin: Err(String::new()),
    };
    found.plugin = check(dir, config, rules, &mut found).map_err(|refused| refused.0);
    if let Err(why) = &found.plugin {
        // Unless somebody wanted that.
        let level = match config.disabled.contains(&found.name) {
            true => log::Level::Info,
            false => log::Level::Warn,
        };
        log::log!(level, "plugin {} does not run: {why}", found.name);
    }
    found
}

fn check(
    dir: &Path,
    config: &Plugins,
    rules: &Rules<'_>,
    found: &mut Found,
) -> Result<Plugin, Refused> {
    let refused = |why: String| Err(Refused(why));
    if config.disabled.contains(&found.name) {
        return refused("disabled in [plugins]".into());
    }
    let about = fs::symlink_metadata(dir).map_err(|e| Refused(e.to_string()))?;
    if is_link(&about) {
        return refused("the folder is a link".into());
    }
    // A signature that is there must be good, whatever is allowed.
    let is_signed = fs::symlink_metadata(dir.join(SIGNATURE)).is_ok();
    let manifest = if is_signed || !rules.allows_unsigned {
        verify(dir, rules.keys)?
    } else {
        let text = fs::read(dir.join(MANIFEST));
        Manifest::read(&text.map_err(|e| Refused(format!("cannot read {MANIFEST}: {e}")))?)?
    };
    found.is_signed = is_signed;
    found.version = manifest.version.clone();
    if manifest.name != found.name {
        let (folder, name) = (&found.name, &manifest.name);
        return refused(format!(
            "the folder {folder:?} does not match the name {name:?}"
        ));
    }
    if !admits(&manifest.requires_core, rules.core).map_err(Refused)? {
        let (wanted, core) = (&manifest.requires_core, rules.core);
        return refused(format!("requires_core {wanted} does not match {core}"));
    }
    let system = system();
    let Some(program) = manifest.programs.get(&system) else {
        return refused(format!("it has no program for {system}"));
    };
    if is_signed && !manifest.files.contains_key(program) {
        return refused(format!("the program {program} is not in files"));
    }
    let mut whole = dir.to_path_buf();
    whole.extend(program.split('/'));
    Ok(Plugin {
        program: whole,
        dir: dir.into(),
        keys: if is_signed {
            rules.keys.to_vec()
        } else {
            Vec::new()
        },
        manifest,
    })
}
