//! Installs, updates and removes plugins (`plugins/install.py`).
//!
//! A bundle is unpacked beside the plugin folder and checked there exactly as
//! when a plugin is started. Only then it is moved to its place. One that is
//! refused leaves the folder as it was. It always needs a signature.

use std::collections::HashSet;
use std::fs;
use std::io::{Cursor, Read, Write};
use std::path::{Path, PathBuf};

use cymatix_core::config::Plugins;
use zip::ZipArchive;

use crate::folder::{look, Rules};
use crate::manifest::is_good_name;
use crate::signature::{is_link, is_safe, Key};
use crate::version::order;

const LARGEST_UNPACKED: u64 = 256 * 1024 * 1024;
const MOST_FILES: usize = 5000;
const STAGING: &str = ".cymatix-plugin-staging";

pub struct Install<'a> {
    pub zip: &'a [u8],
    pub name: &'a str,
    /// The folder with the plugins.
    pub root: &'a Path,
    pub keys: &'a [Key],
    /// The version of this program.
    pub core: &'a str,
    /// The one the service said it sends.
    pub version: Option<&'a str>,
    /// Called once all is checked and there is an older one: it has to end.
    pub before_replace: &'a dyn Fn(),
}

#[derive(Debug)]
pub struct Installed {
    pub version: String,
    pub replaced: bool,
}

/// Why nothing changed.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct NotDone {
    /// For programs.
    pub code: &'static str,
    /// For the user.
    pub text: String,
}

impl NotDone {
    pub fn new(code: &'static str, text: impl Into<String>) -> Self {
        Self {
            code,
            text: text.into(),
        }
    }
}

fn bad(why: impl std::fmt::Display) -> NotDone {
    NotDone::new(
        "bad_bundle",
        format!("The plugin bundle was refused: {why}."),
    )
}

pub fn install(wanted: &Install<'_>) -> Result<Installed, NotDone> {
    let Install {
        zip,
        name,
        root,
        keys,
        core,
        version,
        before_replace,
    } = *wanted;
    if !is_good_name(name) {
        return Err(NotDone::new(
            "bad_name",
            format!("{name:?} is no plugin name."),
        ));
    }
    let files = unpacked(zip, name, LARGEST_UNPACKED)?;
    let work = Work::new(root, "install")?;
    let staged = work.0.join(name);
    write_all(&staged, &files).map_err(|e| failed("The plugin could not be unpacked", &e))?;

    let refuse = |why: &str| {
        let text = format!("The plugin failed verification: {why}.");
        NotDone::new("verify_failed", text)
    };
    let rules = Rules {
        keys,
        allows_unsigned: false,
        core,
    };
    let found = look(&staged, &Plugins::default(), &rules);
    let plugin = found.plugin.map_err(|why| refuse(&why))?;
    let is = plugin.manifest.version;
    if let Some(said) = version.filter(|said| *said != is) {
        return Err(refuse(&format!(
            "it is version {is}, and not {said} as the service says"
        )));
    }
    make_executable(&plugin.program).map_err(|e| failed("The plugin cannot be started", &e))?;

    fs::create_dir_all(root).map_err(|e| failed("There is no plugin folder", &e))?;
    let place = root.join(name);
    if leads_elsewhere(root) || leads_elsewhere(&place) {
        let text = "The plugin folder is a link; nothing is written there.";
        return Err(NotDone::new("unsafe_target", text));
    }
    let replaced = place.exists();
    if replaced {
        // It is signed, too, but what was wrong with it would be back. A copy
        // that is damaged says nothing one could believe.
        let there = look(&place, &Plugins::default(), &rules);
        let is_older = |there: &str| order(&is, there).is_none_or(|order| order.is_lt());
        if there.is_signed && is_older(&there.version) {
            let there = there.version;
            return Err(refuse(&format!(
                "version {is} is older than {there}, which is installed"
            )));
        }
    }
    let old = work.0.join("previous");
    if replaced {
        before_replace();
        fs::rename(&place, &old).map_err(|e| in_use(name, &e))?;
    }
    if let Err(e) = fs::rename(&staged, &place) {
        if replaced {
            if let Err(e) = fs::rename(&old, &place) {
                log::error!("the plugin {name} from before could not be put back: {e}");
            }
        }
        return Err(failed("The plugin could not be moved to its place", &e));
    }
    log::info!("installed plugin {name} {is}");
    Ok(Installed {
        version: is,
        replaced,
    })
}

/// Removes a plugin. The files it wrote itself are somewhere else and stay.
pub fn remove(name: &str, root: &Path) -> Result<(), NotDone> {
    // It can have been put there by hand, under any name of a folder.
    if !is_safe(name) || name.contains('/') {
        return Err(NotDone::new(
            "bad_name",
            format!("{name:?} is no plugin name."),
        ));
    }
    let place = root.join(name);
    if leads_elsewhere(&place) {
        let text = "The folder of the plugin is a link; remove it by hand.";
        return Err(NotDone::new("unsafe_target", text));
    }
    if !place.is_dir() {
        let text = format!("{name} is not in the plugin folder.");
        return Err(NotDone::new("not_installed", text));
    }
    let work = Work::new(root, "remove")?;
    fs::rename(&place, work.0.join(name)).map_err(|e| in_use(name, &e))?;
    log::info!("removed plugin {name}");
    Ok(())
}

fn failed(what: &str, e: &std::io::Error) -> NotDone {
    NotDone::new("io_error", format!("{what}: {e}."))
}

fn in_use(name: &str, e: &std::io::Error) -> NotDone {
    let text = format!(
        "The files of {name} are in use ({e}). If a server uses this plugin, stop the server and \
         try again."
    );
    NotDone::new("in_use", text)
}

fn leads_elsewhere(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|about| is_link(&about))
}

/// A folder to work in, on the disk of the plugin folder. It goes with this.
struct Work(PathBuf);

impl Work {
    fn new(root: &Path, what: &str) -> Result<Self, NotDone> {
        let no_place = |e| failed("There is no place to work in", &e);
        let mut random = [0u8; 8];
        getrandom::fill(&mut random).map_err(|e| no_place(std::io::Error::other(e.to_string())))?;
        let random = u64::from_le_bytes(random);
        let beside = root.parent().unwrap_or(Path::new("")).join(STAGING);
        fs::create_dir_all(&beside).map_err(no_place)?;
        let dir = beside.join(format!("{what}-{random:016x}"));
        fs::create_dir(&dir).map_err(no_place)?;
        Ok(Self(dir))
    }
}

impl Drop for Work {
    fn drop(&mut self) {
        if let Err(e) = fs::remove_dir_all(&self.0) {
            log::warn!("{} is left over: {e}", self.0.display());
        }
        // Unless another one is at work.
        if let Some(beside) = self.0.parent() {
            let _ = fs::remove_dir(beside);
        }
    }
}

type Files = Vec<(String, Vec<u8>)>;

/// What is in the archive, by plain paths.
fn unpacked(zip: &[u8], name: &str, largest: u64) -> Result<Files, NotDone> {
    let mut zip = ZipArchive::new(Cursor::new(zip)).map_err(|_| bad("it is no zip file"))?;
    if zip.len() > MOST_FILES {
        return Err(bad("it has too many files"));
    }
    let inside = format!("{name}/");
    let is_inside = !zip.is_empty()
        && zip
            .file_names()
            .all(|one| one.is_ok_and(|one| one.starts_with(&inside)));
    let mut left = largest;
    let mut seen = HashSet::new();
    let mut files = Vec::new();
    for at in 0..zip.len() {
        let mut file = zip.by_index(at).map_err(bad)?;
        let named = file.name().map_err(bad)?.to_string();
        let path = match is_inside {
            true => &named[inside.len()..],
            false => &named,
        };
        if path.is_empty() {
            continue; // the folder of the plugin
        }
        let kind = file.unix_mode().unwrap_or_default() & 0o170_000;
        if ![0, 0o100_000, 0o040_000].contains(&kind) {
            return Err(bad(format!("{named:?} is no plain file")));
        }
        let plain = path.strip_suffix('/').unwrap_or(path);
        if !is_safe(plain) || !plain.split('/').all(is_file_everywhere) {
            return Err(bad(format!("it has an unsafe path, {named:?}")));
        }
        // Windows and macOS would take them for one file.
        if !seen.insert(plain.to_lowercase()) {
            return Err(bad(format!("it has {named:?} twice")));
        }
        if file.is_dir() {
            continue;
        }
        // What it says of its size can be a lie.
        let mut bytes = Vec::new();
        let read = file.by_ref().take(left + 1).read_to_end(&mut bytes);
        read.map_err(|e| bad(format!("{named:?} cannot be read: {e}")))?;
        left = left
            .checked_sub(bytes.len() as u64)
            .ok_or_else(|| bad("it is too large when unpacked"))?;
        files.push((plain.to_string(), bytes));
    }
    Ok(files)
}

/// Windows gives some names a meaning of their own, and cuts others.
pub(crate) fn is_file_everywhere(name: &str) -> bool {
    let stem = name.split('.').next().unwrap_or_default().trim();
    let stem = stem.to_ascii_lowercase();
    let is_device = match stem.as_str() {
        "con" | "prn" | "aux" | "nul" => true,
        stem => {
            let number = stem.strip_prefix("com").or(stem.strip_prefix("lpt"));
            number.is_some_and(|n| n.chars().count() == 1 && n != "0")
        }
    };
    !is_device && !name.ends_with(['.', ' ']) && !name.contains(|c: char| c.is_control())
}

fn write_all(dir: &Path, files: &Files) -> std::io::Result<()> {
    fs::create_dir_all(dir)?;
    for (path, bytes) in files {
        let mut whole = dir.to_path_buf();
        whole.extend(path.split('/'));
        fs::create_dir_all(whole.parent().unwrap_or(dir))?;
        // Never over something that is there.
        fs::File::create_new(whole)?.write_all(bytes)?;
    }
    Ok(())
}

#[cfg(unix)]
fn make_executable(program: &Path) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    fs::set_permissions(program, fs::Permissions::from_mode(0o755))
}

#[cfg(not(unix))]
fn make_executable(_: &Path) -> std::io::Result<()> {
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_that_unpacks_to_too_much_is_refused() {
        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        for name in ["a", "b"] {
            let options = zip::write::SimpleFileOptions::default();
            zip.start_file(name, options).unwrap();
            zip.write_all(&[0; 60]).unwrap();
        }
        let zip = zip.finish().unwrap().into_inner();
        assert_eq!(unpacked(&zip, "demo", 120).unwrap().len(), 2);
        let error = unpacked(&zip, "demo", 119).unwrap_err();
        assert!(error.text.contains("too large"), "{}", error.text);
    }
}
