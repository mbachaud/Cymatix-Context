//! Our entries in the settings of chat programs: writing, finding and removing
//! them (`cli/cmd_mcp.py`, `lifecycle/mcp_entries.py`).
//!
//! These files belong to others. Each is copied before it changes, replaced in
//! one step, and left alone when it cannot be read.

use std::collections::HashSet;
use std::fs;
use std::io::{self, Write};
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use super::hosts::{self, Format, Host, Target};
use super::toml;
use crate::lifecycle::python::is_command;
use crate::output::Style;
use crate::roots::Roots;

pub const NAME: &str = "cymatix-context";
/// Which files `mcp install` wrote. Those of projects are not found otherwise.
pub const RECORD: &str = "mcp_targets.json";

/// As Python writes settings.
const SETTINGS: Style = Style {
    sorts: false,
    indents: true,
    is_tight: false,
    is_ascii: true,
};

// -- Reading -------------------------------------------------------------------

/// The settings in a file; none when there is no file.
pub fn load(path: &Path, format: Format) -> Result<Map<String, Value>, String> {
    let shown = path.display();
    let (label, kind) = match format {
        Format::Json => ("JSON", "JSON object"),
        Format::Toml => ("TOML", "TOML table"),
    };
    let unreadable =
        |why: String| format!("{shown} is not readable {label} ({why}); not modifying it");
    let text = match fs::read(path) {
        Ok(bytes) => String::from_utf8(bytes).map_err(|e| unreadable(e.to_string()))?,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Map::new()),
        Err(e) => return Err(unreadable(e.to_string())),
    };
    if format == Format::Toml {
        return toml::read(&text).map_err(unreadable);
    }
    if text.is_empty() {
        return Ok(Map::new());
    }
    match serde_json::from_str(&without_long_numbers(&text)) {
        Ok(Value::Object(settings)) => Ok(settings),
        Ok(_) => Err(format!("{shown} is not a {kind}; not modifying it")),
        Err(e) => Err(unreadable(e.to_string())),
    }
}

/// How a number too long for this program begins while it is a text.
const LONG: &str = "\"\\u0001number:";

/// Makes texts of whole numbers that would be rounded. [`with_numbers`] makes
/// them numbers again.
fn without_long_numbers(json: &str) -> String {
    let is_part = |c: char| c.is_ascii_digit() || "-+.eE".contains(c);
    let mut out = String::with_capacity(json.len());
    let mut rest = json;
    while let Some(c) = rest.chars().next() {
        let end = if c == '"' {
            // To the end of the text, past what is escaped in it.
            let mut is_escaped = false;
            let end = rest[1..].find(|c| {
                let ends = c == '"' && !is_escaped;
                is_escaped = c == '\\' && !is_escaped;
                ends
            });
            end.map_or(rest.len(), |at| at + 2)
        } else if is_part(c) {
            rest.find(|c| !is_part(c)).unwrap_or(rest.len())
        } else {
            c.len_utf8()
        };
        let (part, after) = rest.split_at(end);
        let digits = part.strip_prefix('-').unwrap_or(part);
        let is_whole = digits.len() > 18 && digits.bytes().all(|b| b.is_ascii_digit());
        if is_whole && part.parse::<i64>().is_err() && part.parse::<u64>().is_err() {
            out.extend([LONG, part, "\""]);
        } else {
            out.push_str(part);
        }
        rest = after;
    }
    out
}

fn with_numbers(json: String) -> String {
    let mut parts = json.split(LONG);
    let mut out = parts.next().unwrap_or_default().to_string();
    for part in parts {
        let is_number = |text: &str| {
            let digits = text.strip_prefix('-').unwrap_or(text);
            digits.len() > 18 && digits.bytes().all(|b| b.is_ascii_digit())
        };
        match part.split_once('"') {
            Some((number, rest)) if is_number(number) => out.extend([number, rest]),
            _ => out.extend([LONG, part]),
        }
    }
    out
}

/// The table of servers. `Ok(None)` when there is none yet.
fn servers<'a>(
    data: &'a Map<String, Value>,
    host: &Host,
    path: &Path,
) -> Result<Option<&'a Map<String, Value>>, String> {
    let mut fields = data;
    for (depth, key) in host.container.iter().enumerate() {
        fields = match fields.get(key) {
            None => return Ok(None),
            Some(Value::Object(inner)) => inner,
            Some(_) => {
                let (shown, name) = (path.display(), host.container[..=depth].join("."));
                let kind = match host.container.len() {
                    1 => "a table/object",
                    _ => "an object",
                };
                return Err(format!("{shown}: {name} is not {kind}; not modifying it"));
            }
        };
    }
    Ok(Some(fields))
}

// -- Writing -------------------------------------------------------------------

/// Which program an entry starts, instead of this one.
#[derive(Default)]
pub struct Program {
    pub command: Option<String>,
    pub args: Vec<String>,
}

pub struct Edit {
    pub path: PathBuf,
    /// The entry alone, as the file will have it.
    pub preview: String,
    content: String,
    /// The entry started the Python version.
    pub replaces_python: bool,
}

/// `cymatix-context` for the primary lane, else with the lane's name.
pub fn entry_name(lane: &str) -> String {
    match lane {
        cymatix_core::lanes::PRIMARY => NAME.into(),
        lane => format!("{NAME}-{lane}"),
    }
}

/// Works out what the file will hold with an entry for this lane.
pub fn edit(
    host_name: &str,
    path: &Path,
    lane: &str,
    url: &str,
    program: &Program,
    roots: &Roots,
) -> Result<Edit, String> {
    let host = &hosts::all()[host_name];
    let mut data = load(path, host.format)?;
    let name = entry_name(lane);
    let there = servers(&data, host, path)?.and_then(|servers| servers.get(&name));
    let there = there.and_then(Value::as_object).cloned();
    let old = there.clone().unwrap_or_default();
    let starts = Starts::of(&old);
    let new = updated(old.clone(), url, host_name, program, starts, roots);

    let mut keys: Vec<&str> = host.container.iter().map(String::as_str).collect();
    keys.push(&name);
    let mut alone = Map::new();
    put(&mut alone, &keys, new.clone());
    let (content, preview) = match host.format {
        Format::Json => {
            put(&mut data, &keys, new);
            let text = |data: Map<String, Value>| with_numbers(SETTINGS.text(&data.into())) + "\n";
            (native(&text(data)), text(alone))
        }
        Format::Toml => {
            let write = |text: &str, old| toml::update(text, &keys, old, &new);
            let text = match fs::read_to_string(path) {
                Ok(text) => text,
                Err(e) if e.kind() == io::ErrorKind::NotFound => String::new(),
                Err(e) => return Err(format!("could not read {}: {e}", path.display())),
            };
            let changed = write(&text, &old)?;
            let changed = if text.is_empty() {
                native(&changed)
            } else {
                changed
            };
            (changed, write("", &Map::new())?)
        }
    };
    Ok(Edit {
        path: path.to_path_buf(),
        preview,
        content,
        replaces_python: starts == Starts::Python && program.command.is_none(),
    })
}

impl Edit {
    /// Writes it, and returns where the file from before is.
    pub fn write(&self) -> io::Result<Option<PathBuf>> {
        write_file(&self.path, &self.content)
    }
}

fn put(fields: &mut Map<String, Value>, keys: &[&str], entry: Map<String, Value>) {
    match keys {
        [] => {}
        [last] => {
            fields.insert((*last).into(), entry.into());
        }
        [first, rest @ ..] => {
            let inner = fields.entry(*first).or_insert_with(|| json!({}));
            if let Value::Object(inner) = inner {
                put(inner, rest, entry);
            }
        }
    }
}

/// `_updated_entry`: the address and what names the chat program are set, and
/// all else in an entry stays. One that started a Cymatix of its own starts
/// this one from now on; a program somebody chose instead stays.
fn updated(
    mut entry: Map<String, Value>,
    url: &str,
    host_name: &str,
    program: &Program,
    starts: Starts,
    roots: &Roots,
) -> Map<String, Value> {
    let host = &hosts::all()[host_name];
    let (command, args) = match &program.command {
        Some(command) => (command.clone(), program.args.clone()),
        None => {
            let ours = roots.program.to_string_lossy().into_owned();
            (ours, vec!["mcp".into(), "serve".into()])
        }
    };
    let is_replaced = program.command.is_some() || matches!(starts, Starts::Python | Starts::Rust);
    let kind = match host_name {
        "opencode" => Some("local"),
        _ => host.entry_type.as_deref(),
    };
    if let Some(kind) = kind {
        entry.insert("type".into(), kind.into());
    }
    let mut set = |name: &str, value: Value| {
        if is_replaced || !entry.contains_key(name) {
            entry.insert(name.into(), value);
        }
    };
    let env = if host_name == "opencode" {
        let line: Vec<String> = std::iter::once(command).chain(args).collect();
        set("command", line.into());
        "environment"
    } else {
        set("command", command.into());
        set("args", args.into());
        match host_name {
            "codex" => _ = entry.entry("enabled").or_insert(true.into()),
            "antigravity" | "cline" => _ = entry.entry("disabled").or_insert(false.into()),
            _ => {}
        }
        "env"
    };
    let vars = entry.entry(env).or_insert_with(|| json!({}));
    if !vars.is_object() {
        *vars = json!({});
    }
    if let Value::Object(vars) = vars {
        vars.insert("CYMATIX_MCP_URL".into(), url.into());
        vars.insert("CYMATIX_MCP_HOST".into(), host_name.into());
        let kind = vars.entry("CYMATIX_AGENT_KIND");
        kind.or_insert(host.agent_kind.as_str().into());
    }
    entry
}

/// With the line ends of this system, as Python writes text.
pub fn native(text: &str) -> String {
    match cfg!(windows) {
        true => text.replace('\n', "\r\n"),
        false => text.into(),
    }
}

/// Copies the file that is there, then puts the new one in its place. A link
/// stays a link, and who may read the file stays the same.
pub fn write_file(path: &Path, content: &str) -> io::Result<Option<PathBuf>> {
    let path = &real_path(path)?;
    let folder = path.parent().unwrap_or(Path::new("."));
    fs::create_dir_all(folder)?;
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let mut backup = None;
    if path.exists() {
        let copy = folder.join(format!("{name}.bak-{}", stamp(now)?));
        fs::copy(path, &copy)?;
        backup = Some(copy);
    }
    let (id, nanos) = (std::process::id(), now.as_nanos());
    let half = folder.join(format!(".{name}.{id}-{nanos}.tmp"));
    let written = write_new(&half, content, backup.is_some().then_some(path));
    if let Err(e) = written.and_then(|()| fs::rename(&half, path)) {
        let _ = fs::remove_file(&half);
        return Err(e);
    }
    Ok(backup)
}

/// `20261224-231500-123456`. All of it is from one moment, so that the names of
/// backups are in the order they were made.
fn stamp(now: Duration) -> io::Result<String> {
    let time = crate::commands::local_time(now).map_err(io::Error::other)?;
    Ok(format!("{time}-{:06}", now.subsec_micros()))
}

/// A file only its owner can read, or whoever could read `like`.
fn write_new(path: &Path, content: &str, like: Option<&PathBuf>) -> io::Result<()> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut file = options.open(path)?;
    file.write_all(content.as_bytes())?;
    file.sync_all()?;
    drop(file);
    // On Windows this would copy "read-only" only, and the folder decides.
    #[cfg(unix)]
    if let Some(like) = like {
        fs::set_permissions(path, fs::metadata(like)?.permissions())?;
    }
    #[cfg(not(unix))]
    let _ = like;
    Ok(())
}

/// Refuses a file of a project that is not in it. A project may be somebody
/// else's, and a link in it could have any file overwritten.
pub fn stays_inside(path: &Path, scope: &str, project: &Path) -> Result<(), String> {
    let real = |path: &Path| real_path(path).map_err(|e| format!("{}: {e}", path.display()));
    let (real, root) = (real(path)?, real(project)?);
    if scope != "workspace" || real.starts_with(&root) {
        return Ok(());
    }
    let (path, real) = (path.display(), real.display());
    Err(format!(
        "{path} leads out of the project, to {real}; not writing there"
    ))
}

/// Where a path really is, also when parts of it are not there yet: every
/// link on the way is followed, whether what it names exists or not. A file is
/// checked and written by this path, so the two cannot mean different files.
fn real_path(path: &Path) -> io::Result<PathBuf> {
    let whole = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let parts = |path: &Path| -> Vec<PathBuf> {
        let parts = path.components().rev();
        parts.map(|part| PathBuf::from(part.as_os_str())).collect()
    };
    let (mut at, mut ahead, mut links) = (PathBuf::new(), parts(&whole), 0);
    while let Some(part) = ahead.pop() {
        match part.components().next() {
            Some(Component::ParentDir) => _ = at.pop(),
            Some(Component::Normal(_)) => {
                let next = at.join(&part);
                match fs::read_link(&next) {
                    // More than any chain of links that is no circle.
                    Ok(_) if links == 40 => {
                        return Err(io::Error::other("too many links, one behind the other"))
                    }
                    Ok(to) => {
                        links += 1;
                        ahead.extend(parts(&plain(&to)));
                    }
                    Err(_) => at = next,
                }
            }
            Some(Component::CurDir) | None => {}
            // The root of a system or a drive: what a link names is absolute.
            Some(_) => at.push(&part),
        }
    }
    // Without links left, this only settles how the names are written.
    let there = at
        .ancestors()
        .find_map(|there| Some((there, there.canonicalize().ok()?)));
    Ok(match there {
        Some((there, real)) => match at.strip_prefix(there) {
            Ok(rest) if !rest.as_os_str().is_empty() => plain(&real).join(rest),
            _ => plain(&real),
        },
        None => at,
    })
}

/// `C:\x` for `\\?\C:\x`, and `\\server\share` for `\\?\UNC\server\share`. Windows
/// has two ways to write these, and paths are compared as they are written.
fn plain(path: &Path) -> PathBuf {
    let text = path.to_string_lossy();
    let Some(rest) = text.strip_prefix(r"\\?\") else {
        return path.into();
    };
    match rest.strip_prefix(r"UNC\") {
        Some(share) => format!(r"\\{share}").into(),
        None if rest.as_bytes().get(1) == Some(&b':') => rest.into(),
        // A device or a volume without a letter.
        None => path.into(),
    }
}

// -- Whose an entry is ---------------------------------------------------------

/// What an entry starts.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Starts {
    Python,
    Rust,
    /// The desktop app's own server.
    Desktop,
    /// Nothing: it leads to a server on this computer.
    Address,
    Other,
}

/// `C:/x/Cymatix-Server.exe` is `cymatix-server`.
fn stem(program: &str) -> String {
    let name = program.rsplit(['/', '\\']).next().unwrap_or_default();
    let name = name.to_lowercase();
    name.strip_suffix(".exe").unwrap_or(&name).into()
}

/// The program an entry starts, and the words for it.
fn line_of(entry: &Map<String, Value>) -> Vec<String> {
    let words = |value: Option<&Value>| -> Vec<String> {
        let words = value.and_then(Value::as_array).into_iter().flatten();
        words.filter_map(|w| w.as_str().map(String::from)).collect()
    };
    let mut line = match entry.get("command") {
        Some(Value::String(command)) => vec![command.clone()],
        command => words(command),
    };
    line.extend(words(entry.get("args")));
    line.retain(|word| !word.is_empty());
    if line.len() > 2 && stem(&line[0]) == "cmd" && line[1].eq_ignore_ascii_case("/c") {
        line.drain(..2);
    }
    line
}

impl Starts {
    pub fn of(entry: &Map<String, Value>) -> Self {
        let line = line_of(entry);
        let runs_module = line.windows(2).any(|pair| {
            let module = pair[1].strip_prefix("cymatix_context");
            pair[0] == "-m" && module.is_some_and(|rest| rest.is_empty() || rest.starts_with('.'))
        });
        let program = line
            .first()
            .map(|program| stem(program))
            .unwrap_or_default();
        let is_script = program.strip_prefix("cymatix").is_some_and(|rest| {
            let mut parts = rest.split('-');
            let is_word =
                |part: &str| !part.is_empty() && part.bytes().all(|b| b.is_ascii_lowercase());
            parts.next() == Some("") && parts.all(is_word)
        });
        match program.as_str() {
            "cymatix-engine" => Self::Desktop,
            "cymatix-rs" => Self::Rust,
            // Both versions have a command of this name.
            "cymatix" if !line.first().is_some_and(|p| is_command(Path::new(p))) => Self::Rust,
            _ if runs_module || is_script => Self::Python,
            _ if leads_here(entry) => Self::Address,
            _ => Self::Other,
        }
    }
}

fn leads_here(entry: &Map<String, Value>) -> bool {
    let urls = ["url", "httpUrl", "serverUrl"].into_iter();
    let mut urls = urls.filter_map(|name| entry.get(name)?.as_str());
    urls.any(|url| {
        let place = url.split_once("://").map_or("", |(_, rest)| rest);
        let place = place.split(['/', '?', '#']).next().unwrap_or_default();
        let place = place.rsplit('@').next().unwrap_or_default().to_lowercase();
        let host = match place.strip_prefix('[') {
            Some(rest) => rest.split(']').next().unwrap_or_default(),
            None => place.split(':').next().unwrap_or_default(),
        };
        ["127.0.0.1", "localhost", "::1"].contains(&host)
    })
}

// -- Finding and removing ------------------------------------------------------

#[derive(Clone, Debug)]
pub struct Entry {
    pub host: &'static str,
    pub path: PathBuf,
    pub name: String,
    pub starts: Starts,
    /// As it is written there.
    pub program: Option<String>,
    /// The project it is in, if it is in one.
    pub project: Option<PathBuf>,
}

impl Entry {
    /// Refuses one behind a link that leads out of its project.
    pub fn stays_inside(&self) -> Result<(), String> {
        let project = self.project.iter();
        let mut checks = project.map(|project| stays_inside(&self.path, "workspace", project));
        checks.try_for_each(|check| check)
    }
}

/// `cymatix-context`, or that and the name of a lane.
fn is_our_name(name: &str) -> bool {
    name.strip_prefix(NAME).is_some_and(|rest| {
        let lane = rest.strip_prefix('-').filter(|lane| !lane.is_empty());
        let is_plain = |b: u8| b.is_ascii_alphanumeric() || b"_-".contains(&b);
        rest.is_empty() || lane.is_some_and(|lane| lane.bytes().all(is_plain))
    })
}

/// Every entry named like ours in these files, and what could not be read.
pub fn scan(targets: &[Target]) -> (Vec<Entry>, Vec<String>) {
    let (mut entries, mut problems) = (Vec::new(), Vec::new());
    let mut seen = HashSet::new();
    for target in targets {
        let key = absolute(&target.path);
        let key = if cfg!(windows) {
            key.to_lowercase()
        } else {
            key
        };
        if !seen.insert(key) {
            continue;
        }
        let host = &hosts::all()[target.host];
        let data = match load(&target.path, host.format) {
            Ok(data) => data,
            Err(problem) => {
                problems.push(problem);
                continue;
            }
        };
        let servers = servers(&data, host, &target.path).ok().flatten();
        for (name, entry) in servers.into_iter().flatten() {
            if is_our_name(name) {
                let entry = entry.as_object();
                let starts = entry.map_or(Starts::Other, Starts::of);
                let program = entry.and_then(|entry| line_of(entry).into_iter().next());
                entries.push(Entry {
                    host: target.host,
                    path: target.path.clone(),
                    name: name.clone(),
                    starts,
                    program,
                    project: target.project.clone(),
                });
            }
        }
    }
    (entries, problems)
}

/// Takes one entry out of its file, which is read again.
pub fn remove(entry: &Entry) -> Result<(String, Option<PathBuf>), String> {
    entry.stays_inside()?;
    let host = &hosts::all()[entry.host];
    let (name, shown) = (&entry.name, entry.path.display());
    let mut data = load(&entry.path, host.format)?;
    let is_there = servers(&data, host, &entry.path)
        .ok()
        .flatten()
        .is_some_and(|servers| servers.contains_key(name));
    if !is_there {
        return Ok((format!("{name} is already gone from {shown}"), None));
    }
    let mut keys: Vec<&str> = host.container.iter().map(String::as_str).collect();
    keys.push(name);
    let failed = |e: io::Error| format!("could not write {shown}: {e}");
    let raw = fs::read_to_string(&entry.path).map_err(failed)?;
    let content = match host.format {
        Format::Toml => toml::cut(&raw, &keys).map_err(|e| {
            let key = keys.join(".");
            format!("could not edit {shown} safely ({e}); delete {key} from it yourself")
        })?,
        Format::Json => {
            let mut fields = &mut data;
            for key in &host.container {
                let Some(Value::Object(inner)) = fields.get_mut(key) else {
                    unreachable!("the entry was just found there");
                };
                fields = inner;
            }
            fields.shift_remove(name);
            let style = Style {
                is_ascii: false,
                ..SETTINGS
            };
            let text = with_numbers(style.text(&data.into())) + "\n";
            match raw.contains("\r\n") {
                true => text.replace('\n', "\r\n"),
                false => text,
            }
        }
    };
    let backup = write_file(&entry.path, &content).map_err(failed)?;
    Ok((format!("removed {name} from {shown}"), backup))
}

// -- The record of what was written --------------------------------------------

/// A whole path, without following links.
fn absolute(path: &Path) -> String {
    let whole = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    whole.to_string_lossy().into_owned()
}

pub enum Wrote<'a> {
    Config(&'a Path),
    /// Its text tells later whether somebody has changed it.
    Skill(&'a Path, &'a str),
    Plugin(&'a Path),
}

/// The hash of a text, however its lines end.
pub fn digest(text: &str) -> String {
    format!("{:x}", Sha256::digest(text.replace("\r\n", "\n")))
}

/// One line of the record.
pub struct Written {
    /// `None` for settings, else `skill` or `plugin`.
    pub kind: Option<String>,
    pub host: String,
    pub path: PathBuf,
    /// Of a skill.
    pub digest: String,
}

/// What was noted so far.
pub fn recorded(roots: &Roots) -> Vec<Written> {
    let text = fs::read(roots.state.join(RECORD)).unwrap_or_default();
    let rows: Vec<Value> = serde_json::from_slice(&text).unwrap_or_default();
    let text = |row: &Value, name: &str| row[name].as_str().map(String::from);
    let rows = rows.iter().filter_map(|row| {
        Some(Written {
            kind: text(row, "kind"),
            host: text(row, "host")?,
            path: text(row, "path")?.into(),
            digest: text(row, "sha256").unwrap_or_default(),
        })
    });
    rows.collect()
}

/// The copies `mcp install` left beside a file.
pub fn backups_of(path: &Path) -> Vec<PathBuf> {
    let begin = path.file_name().unwrap_or_default().to_string_lossy() + ".bak-";
    let is_stamp = |text: &str| {
        let parts: Vec<&str> = text.split('-').collect();
        let digits = |part: &&str| part.bytes().all(|b| b.is_ascii_digit());
        parts.iter().map(|part| part.len()).eq([8, 6, 6]) && parts.iter().all(digits)
    };
    let folder = path.parent().unwrap_or(Path::new("."));
    let files = fs::read_dir(folder).into_iter().flatten().flatten();
    let files = files.filter(|file| {
        let name = file.file_name().to_string_lossy().into_owned();
        name.strip_prefix(&*begin).is_some_and(is_stamp)
    });
    let mut files: Vec<PathBuf> = files.map(|file| file.path()).collect();
    files.sort();
    files
}

/// Notes what was written, so that an uninstall finds it.
pub fn record(roots: &Roots, host: &str, wrote: &Wrote<'_>) -> io::Result<()> {
    let row = match wrote {
        Wrote::Config(path) => json!({"host": host, "path": absolute(path)}),
        Wrote::Skill(path, text) => {
            let digest = digest(text);
            json!({"kind": "skill", "host": host, "path": absolute(path), "sha256": digest})
        }
        Wrote::Plugin(path) => json!({"kind": "plugin", "host": host, "path": absolute(path)}),
    };
    let to = roots.state.join(RECORD);
    let mut rows = match fs::read_to_string(&to) {
        Ok(text) => serde_json::from_str::<Vec<Value>>(&text).unwrap_or_else(|e| {
            log::warn!("{} is damaged and is begun again: {e}", to.display());
            Vec::new()
        }),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Vec::new(),
        Err(e) => return Err(e),
    };
    rows.retain(|row| row["host"].is_string() && row["path"].is_string());
    if rows.contains(&row) {
        return Ok(());
    }
    rows.push(row);
    fs::create_dir_all(&roots.state)?;
    let half = roots.state.join(format!("{RECORD}.tmp"));
    fs::write(&half, native(&(SETTINGS.text(&rows.into()) + "\n")))?;
    fs::rename(&half, &to)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn starts(entry: Value) -> Starts {
        Starts::of(entry.as_object().unwrap())
    }

    #[test]
    fn backups_are_in_order_when_the_second_changes() {
        let at = |millis: u64| stamp(Duration::from_millis(1_798_000_000_000 + millis)).unwrap();
        assert!(at(999) < at(1_000), "{} {}", at(999), at(1_000));
        assert!(at(59_999) < at(60_001));
    }

    #[test]
    fn it_is_known_what_an_entry_starts() {
        let module = json!(["-m", "cymatix_context.mcp_server"]);
        let name = format!("cymatix-entry-{}", std::process::id());
        let folder = std::env::temp_dir().join(name);
        fs::create_dir_all(&folder).unwrap();
        let script = folder.join("cymatix");
        fs::write(&script, "#!/v/bin/python\n").unwrap();
        let python = [
            json!({"command": "python", "args": module}),
            json!({"command": "cmd", "args": ["/c", "C:\\x\\Python.exe", "-m", "cymatix_context"]}),
            json!({"command": ["/v/bin/cymatix-mcp"]}),
            json!({"command": "C:/v/Scripts/Cymatix-Server.EXE"}),
            // Only what is in it tells this one from the program here.
            json!({"command": script, "args": ["mcp", "serve"]}),
        ];
        for entry in python {
            assert_eq!(starts(entry.clone()), Starts::Python, "{entry}");
        }
        fs::remove_dir_all(&folder).unwrap();
        assert_eq!(
            starts(json!({"command": "C:/x/cymatix-rs.exe"})),
            Starts::Rust
        );
        for command in ["C:/x/cymatix.exe", "cymatix"] {
            let entry = json!({"command": command, "args": ["mcp", "serve"]});
            assert_eq!(starts(entry), Starts::Rust);
        }
        assert_eq!(
            starts(json!({"command": "cymatix-engine"})),
            Starts::Desktop
        );
        let url = json!({"serverUrl": "http://me@[::1]:11441/mcp"});
        assert_eq!(starts(url), Starts::Address);
        for other in [
            json!({}),
            json!({"command": "docker"}),
            json!({"command": "cymatixer"}),
            json!({"command": "python", "args": ["-m", "cymatix_contextual"]}),
            json!({"url": "http://localhost.example.org/"}),
        ] {
            assert_eq!(starts(other.clone()), Starts::Other, "{other}");
        }
    }

    #[test]
    fn a_path_through_a_missing_folder_is_not_trusted() {
        let project = std::env::temp_dir();
        let inside = |path: &str| stays_inside(&project.join(path), "workspace", &project);
        assert!(inside("not-there-1/x.json").is_ok());
        assert!(inside("not-there-1/../../x.json").is_err());
        assert!(stays_inside(Path::new("/elsewhere"), "user", &project).is_ok());
        for (written, meant) in [
            (r"\\?\C:\x\y", r"C:\x\y"),
            (r"\\?\UNC\server\share\y", r"\\server\share\y"),
            (r"\\?\Volume{1}\y", r"\\?\Volume{1}\y"),
            ("/x/y", "/x/y"),
        ] {
            assert_eq!(plain(Path::new(written)), Path::new(meant));
        }
    }

    #[test]
    fn long_numbers_come_out_as_they_went_in() {
        let long = "123456789012345678901";
        let text = format!(
            "{{\"{long}\": \"\\\"{long}\\\\\", \"b\": [-{long}, 18446744073709551615, {long}], \"c\": 1e300}}"
        );
        let held = without_long_numbers(&text);
        assert_eq!(held.matches(LONG).count(), 2, "{held}");
        assert!(serde_json::from_str::<Value>(&held).is_ok());
        assert_eq!(with_numbers(held), text);
        // A text that only looks like one of ours stays a text.
        let text = r#"{"a": "\u0001number:1, \"b\": 2", "c": "\u0001number:"}"#;
        assert_eq!(with_numbers(text.into()), text);
    }
}
