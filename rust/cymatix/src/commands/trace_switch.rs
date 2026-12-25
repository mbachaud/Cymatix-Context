//! `trace on`, `off`, `full` and `status`: the switch of the packet trace.
//!
//! It changes `[trace]` in the settings and leaves all else in that file as it
//! was written. A server that runs with the same file is then asked to read it
//! again.

use std::io;
use std::path::{Component, Path, PathBuf, Prefix};
use std::process::ExitCode;
use std::time::Duration;

use clap::Args;
use cymatix_core::config::Config;
use cymatix_core::trace::{files_newest_first, Settings};
use serde_json::{json, Map, Value};

use super::status::{ask_as, server_to_ask, ServerToAsk, Target};
use super::Env;
use crate::chats::{entries, toml};
use crate::output::print_json;

/// No list of settings is longer.
const MAX_DUMP: usize = 4 * 1024 * 1024;
pub(super) const PATIENCE: Duration = Duration::from_secs(10);
const VARIABLES: [&str; 2] = ["CYMATIX_TRACE_ENABLED", "CYMATIX_TRACE_LEVEL"];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Switch {
    Off,
    /// Ids, keyed hashes and times. Never a question or a text.
    On,
    /// Questions and texts as well.
    Full,
}

#[derive(Args)]
pub struct Options {
    /// The settings [default: CYMATIX_CONFIG, else ./cymatix.toml]
    #[arg(long, value_name = "FILE")]
    pub config: Option<PathBuf>,
    /// The running server [default: the one `cymatix-rs status` shows]
    #[arg(long)]
    pub url: Option<String>,
    /// Do not ask the server
    #[arg(long, conflicts_with = "url")]
    pub no_network: bool,
}

#[derive(Args)]
pub struct StatusOptions {
    #[command(flatten)]
    pub options: Options,
    /// Answer as JSON
    #[arg(long)]
    pub json: bool,
}

// -- The file ----------------------------------------------------------------

/// The settings in use, and whether somebody named them.
pub(crate) fn settings_file(named: Option<&Path>, env: Env<'_>) -> (PathBuf, bool) {
    let chosen = named.map(Path::to_path_buf);
    let chosen = chosen.or_else(|| env("CYMATIX_CONFIG").map(PathBuf::from));
    let is_named = chosen.is_some();
    let path = chosen.unwrap_or_else(|| "cymatix.toml".into());
    (std::path::absolute(&path).unwrap_or(path), is_named)
}

pub struct Changed {
    pub path: PathBuf,
    /// Where the file from before is; `None` when nothing had to change or
    /// there was no file.
    pub backup: Option<PathBuf>,
    pub was_as_wanted: bool,
}

/// Turns the switch in the file. A file that cannot be read stays as it is.
pub fn turn(path: &Path, is_named: bool, to: Switch) -> Result<Changed, String> {
    let shown = path.display();
    let text = match std::fs::read(path) {
        Ok(bytes) => String::from_utf8(bytes)
            .map_err(|e| format!("{shown} is not readable ({e}); not changing it"))?,
        Err(e) if e.kind() == io::ErrorKind::NotFound && is_named => String::new(),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            return Err(format!(
                "there are no settings at {shown}; name the file with --config, which also makes a \
                 new one"
            ))
        }
        Err(e) => return Err(format!("{shown} cannot be read ({e}); not changing it")),
    };
    let unreadable = |e: String| format!("{shown} is not readable TOML ({e}); not changing it");
    let old = match toml::read(&text).map_err(unreadable)?.get("trace") {
        None => Map::new(),
        Some(Value::Object(fields)) => fields.clone(),
        Some(_) => {
            return Err(format!(
                "{shown}: trace is not a [trace] section; not changing it"
            ))
        }
    };
    let mut new = old.clone();
    // Written down even where it is the default, so that the file says it.
    new.insert("enabled".into(), (to != Switch::Off).into());
    match to {
        Switch::Off => {}
        Switch::On => _ = new.insert("level".into(), "metadata".into()),
        Switch::Full => _ = new.insert("level".into(), "full".into()),
    }
    if new == old {
        return Ok(Changed {
            path: path.into(),
            backup: None,
            was_as_wanted: true,
        });
    }
    let changed = toml::update(&text, &["trace"], &old, &new).map_err(unreadable)?;
    let changed = match text.is_empty() {
        true => entries::native(&changed),
        false => changed,
    };
    let written = entries::write_file(path, &changed);
    Ok(Changed {
        path: path.into(),
        backup: written.map_err(|e| format!("{shown} was not changed: {e}"))?,
        was_as_wanted: false,
    })
}

// -- The server --------------------------------------------------------------

/// What became of a running server.
#[derive(Debug, PartialEq)]
pub enum Told {
    Nobody,
    /// It records, or not, at this level.
    Follows {
        recording: bool,
        level: String,
    },
    /// It runs with another file.
    OtherSettings,
    /// It reads the settings only when it starts.
    NeedsRestart,
    Failed(String),
}

/// The admin token goes only to a server on this computer.
pub(super) fn token(config: Option<&Config>, target: &Target) -> Option<String> {
    let token = config.map(|config| config.server.admin_token.clone());
    token.filter(|token| target.is_local && !token.is_empty())
}

/// `/admin/config-dump` of a server.
pub fn dump(url: &str, config: Option<&Config>) -> Option<Value> {
    let target = Target::read(url);
    let base = target.request.as_ref()?.trim_end_matches('/');
    let token = token(config, &target);
    let url = format!("{base}/admin/config-dump");
    ask_as(&url, false, token.as_deref(), PATIENCE, MAX_DUMP).filter(|d| d["config"].is_object())
}

/// Whether a server runs with this file.
pub fn uses(dump: &Value, path: &Path) -> bool {
    let real = |path: &Path| path.canonicalize().unwrap_or_else(|_| path.into());
    let Some(theirs) = dump["config_source"]["path"].as_str().map(Path::new) else {
        return false;
    };
    theirs == path || (is_on_a_disk(theirs) && real(theirs) == real(path))
}

/// Whether a path may be looked up that a server named. On Windows a look at a
/// share signs in to its computer, so only drives and relative paths count.
fn is_on_a_disk(path: &Path) -> bool {
    match path.components().next() {
        Some(Component::Prefix(start)) => {
            matches!(start.kind(), Prefix::Disk(_) | Prefix::VerbatimDisk(_))
        }
        Some(Component::RootDir) => cfg!(not(windows)),
        _ => true,
    }
}

/// Asks a server that runs with this file to read it again.
pub fn tell(url: &str, path: &Path, config: Option<&Config>) -> Told {
    let Some(before) = dump(url, config) else {
        return Told::Nobody;
    };
    if !uses(&before, path) {
        return Told::OtherSettings;
    }
    if before["trace"].is_null() {
        return Told::NeedsRestart;
    }
    let target = Target::read(url);
    let base = url.trim_end_matches('/');
    let token = token(config, &target);
    let url_of_reload = format!("{base}/admin/reload");
    let answer = ask_as(&url_of_reload, true, token.as_deref(), PATIENCE, MAX_DUMP);
    let Some(answer) = answer.filter(|answer| answer["reloaded"] == true) else {
        return Told::Failed("it did not read its settings again".into());
    };
    if let Some(problem) = answer["changes"]["config_error"].as_str() {
        return Told::Failed(problem.into());
    }
    match dump(url, config) {
        Some(now) => Told::Follows {
            recording: now["trace"]["recording"] == true,
            level: now["trace"]["level"].as_str().unwrap_or("?").into(),
        },
        None => Told::Failed("it does not answer any more".into()),
    }
}

// -- The commands ------------------------------------------------------------

/// The settings, also when the store of this version could not run with them.
fn read_config(path: &Path, env: Env<'_>) -> Option<Config> {
    let text = std::fs::read_to_string(path).ok();
    let (config, _) = Config::parse(text.as_deref(), env).ok()?;
    Some(config)
}

fn in_words(recording: bool, level: &str) -> &'static str {
    match (recording, level) {
        (false, _) => "off: nothing is recorded",
        (true, "full") => "full: questions and texts of documents are recorded",
        (true, _) => "on: ids, keyed hashes, ranks and times are recorded, never a text",
    }
}

pub fn switch(to: Switch, options: &Options, env: Env<'_>) -> ExitCode {
    let (path, is_named) = settings_file(options.config.as_deref(), env);
    let changed = match turn(&path, is_named, to) {
        Ok(changed) => changed,
        Err(e) => {
            eprintln!("{e}");
            return ExitCode::FAILURE;
        }
    };
    let (is_on, level) = (
        to != Switch::Off,
        if to == Switch::Full {
            "full"
        } else {
            "metadata"
        },
    );
    println!("The packet trace is {}", in_words(is_on, level));
    match (&changed.backup, changed.was_as_wanted) {
        (_, true) => println!("{} already said so.", path.display()),
        (Some(backup), _) => {
            println!("Changed {}", path.display());
            println!("The file from before is {}", backup.display());
        }
        (None, _) => println!("Made {}", path.display()),
    }
    if to == Switch::Full {
        eprintln!(
            "From now on questions and the texts of documents are written to a file on this \
             computer. `cymatix-rs trace on` ends that; what was written stays."
        );
    }
    let config = read_config(&path, env);
    if let Some(config) = &config {
        warn_of_variables(is_on, level, config, env);
    }
    if options.no_network {
        return ExitCode::SUCCESS;
    }
    let ServerToAsk::At(url) = server_to_ask(options.url.as_deref(), env) else {
        println!("The server is on another computer, so it was not told. Name it with --url.");
        return ExitCode::SUCCESS;
    };
    let told = tell(&url, &path, config.as_ref());
    println!("{}", in_sentence(&told, is_on, level));
    ExitCode::SUCCESS
}

/// What became of a running server that should have the trace like this.
pub fn in_sentence(told: &Told, is_on: bool, level: &str) -> String {
    match told {
        Told::Nobody => "No server answers; the next one that starts goes by it.".into(),
        Told::OtherSettings => {
            "The running server has other settings, so it goes on as before.".into()
        }
        Told::NeedsRestart => {
            "The running server is the Python version. Restart it to have it follow.".into()
        }
        Told::Failed(why) => {
            format!("The running server goes on as before: {why}. Restart it.")
        }
        Told::Follows {
            recording,
            level: now,
        } if *recording == is_on && (!is_on || now == level) => {
            "The running server follows.".into()
        }
        Told::Follows { recording, .. } => {
            let does = if *recording {
                "still records"
            } else {
                "still does not record"
            };
            format!(
                "The running server {does} otherwise: it was started with --read-only or with a \
                 CYMATIX_TRACE_ variable, which goes before the file. Restart it without."
            )
        }
    }
}

fn warn_of_variables(is_on: bool, level: &str, config: &Config, env: Env<'_>) {
    let settings = Settings::new(config, Path::new(&config.genome.path), env);
    if settings.enabled == is_on && (!is_on || settings.level() == level) {
        return;
    }
    let set = VARIABLES
        .into_iter()
        .filter(|name| env(name).is_some_and(|value| !value.trim().is_empty()));
    eprintln!(
        "But here {} is set, which goes before the file: a server started from here has the trace {}",
        set.collect::<Vec<_>>().join(" and "),
        in_words(settings.enabled, settings.level())
    );
}

/// What the settings say, what was recorded, and what the server does.
/// `None` asks none.
pub fn look(path: &Path, config: &Config, server: Option<&ServerToAsk>, env: Env<'_>) -> Value {
    let settings = Settings::new(config, Path::new(&config.genome.path), env);
    let files = files_newest_first(&settings.folder);
    let bytes = files.iter().filter_map(|file| std::fs::metadata(file).ok());
    let bytes: u64 = bytes.map(|file| file.len()).sum();
    let mut shown = json!({
        "recording": settings.enabled,
        "level": settings.level(),
        "settings": path.display().to_string(),
        "folder": settings.folder.display().to_string(),
        "files": files.len(),
        "bytes": bytes,
    });
    if let Some(server) = server {
        shown["server"] = match server {
            ServerToAsk::Elsewhere => json!({"is_on_another_computer": true}),
            ServerToAsk::At(url) => match dump(url, Some(config)) {
                None => Value::Null,
                Some(dump) if !uses(&dump, path) => json!({"has_other_settings": true}),
                Some(dump) if dump["trace"].is_null() => json!({"is_python": true}),
                Some(dump) => dump["trace"].clone(),
            },
        };
    }
    shown
}

pub fn status(options: &StatusOptions, env: Env<'_>) -> ExitCode {
    let (path, _) = settings_file(options.options.config.as_deref(), env);
    let loaded = Config::load(options.options.config.as_deref(), env);
    let config = match loaded {
        Ok((config, _)) => config,
        Err(e) => return crate::output::refused(&e.to_string(), options.json),
    };
    let asks = !options.options.no_network;
    let server = asks.then(|| server_to_ask(options.options.url.as_deref(), env));
    let shown = look(&path, &config, server.as_ref(), env);
    if options.json {
        print_json(&shown);
        return ExitCode::SUCCESS;
    }
    println!(
        "The packet trace is {}",
        in_words(
            shown["recording"] == true,
            shown["level"].as_str().unwrap_or_default()
        )
    );
    println!("Settings: {}", path.display());
    println!(
        "Records:  {} ({} files, {} bytes)",
        shown["folder"].as_str().unwrap_or_default(),
        shown["files"],
        shown["bytes"]
    );
    match shown.get("server") {
        None => {}
        Some(Value::Null) => println!("Server:   none answers"),
        Some(server) if server["recording"].is_boolean() => println!(
            "Server:   {}",
            in_words(
                server["recording"] == true,
                server["level"].as_str().unwrap_or_default()
            )
        ),
        Some(server) if server["is_python"] == true => {
            println!("Server:   the Python version, which goes by its file since it was started")
        }
        Some(server) if server["is_on_another_computer"] == true => {
            println!("Server:   on another computer; name it with --url to ask it")
        }
        Some(_) => println!("Server:   runs with other settings"),
    }
    ExitCode::SUCCESS
}

#[cfg(test)]
mod tests {
    use super::*;

    fn says(path: &str) -> Value {
        json!({"config_source": {"path": path}})
    }

    #[test]
    fn another_spelling_of_the_file_is_the_same_file() {
        let name = format!("cymatix-uses-{}", std::process::id());
        let folder = std::env::temp_dir().join(name);
        std::fs::create_dir_all(&folder).unwrap();
        let path = folder.join("cymatix.toml");
        std::fs::write(&path, "").unwrap();
        let name = path.to_str().unwrap();
        assert!(uses(&says(name), &path));
        let around = folder.join(".").join("cymatix.toml");
        assert!(uses(&says(around.to_str().unwrap()), &path));
        assert!(!uses(&says(folder.to_str().unwrap()), &path));
        assert!(!uses(&json!({}), &path));
        #[cfg(windows)]
        for start in [r"\\.\", "//./", r"\/.\", r"/\./"] {
            assert!(!uses(&says(&format!("{start}{name}")), &path), "{start}");
        }
        std::fs::remove_dir_all(&folder).unwrap();
    }

    #[cfg(windows)]
    #[test]
    fn only_paths_on_a_disk_are_looked_up() {
        for path in [
            r"C:\a\cymatix.toml",
            "C:/a/cymatix.toml",
            r"\\?\C:\a\cymatix.toml",
            "cymatix.toml",
            r"a\cymatix.toml",
        ] {
            assert!(is_on_a_disk(Path::new(path)), "{path}");
        }
        for path in [
            r"\\host\share\cymatix.toml",
            "//host/share/cymatix.toml",
            r"\/host/share/cymatix.toml",
            r"/\host\share\cymatix.toml",
            r"\\host",
            r"\\host@80\share\a",
            r"\\?\UNC\host\share\a",
            r"\\.\UNC\host\share\a",
            r"//?/UNC/host/share/a",
            r"\??\UNC\host\share\a",
            r"\\.\pipe\a",
            r"\\?\GLOBALROOT\Device\Mup\host\share\a",
        ] {
            assert!(!is_on_a_disk(Path::new(path)), "{path}");
        }
        // The own file may lie on a share. That needs no look.
        let share = r"\\host\share\cymatix.toml";
        assert!(uses(&says(share), Path::new(share)));
    }
}
