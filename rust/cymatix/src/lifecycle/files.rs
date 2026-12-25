//! Looking at files and deleting them without ever following a link.

use std::fs;
use std::io::{ErrorKind, Read};
use std::path::{Component, Path, PathBuf};

use serde_json::{Map, Value};

/// A symbolic link, or a junction of Windows.
pub fn is_link(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|about| about.file_type().is_symlink())
}

/// Whether there is something of this name, be it a link to nowhere.
pub fn is_there(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok()
}

/// A real file.
pub fn is_file(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|about| about.is_file())
}

/// A real folder.
pub fn is_folder(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|about| about.is_dir())
}

/// What is in a real folder, in order; nothing for a missing or linked one.
pub fn children(folder: &Path) -> Vec<PathBuf> {
    if is_link(folder) {
        return Vec::new();
    }
    let entries = fs::read_dir(folder).into_iter().flatten().flatten();
    let mut paths: Vec<PathBuf> = entries.map(|entry| entry.path()).collect();
    paths.sort();
    paths
}

/// All files below a real folder. A link counts as a file.
pub fn files_under(folder: &Path) -> Vec<PathBuf> {
    let below = children(folder).into_iter();
    below
        .flat_map(|path| match is_folder(&path) {
            true => files_under(&path),
            false => vec![path],
        })
        .collect()
}

pub fn size_of(path: &Path) -> u64 {
    match fs::symlink_metadata(path) {
        Ok(about) if about.is_dir() => children(path).iter().map(|path| size_of(path)).sum(),
        Ok(about) if about.is_file() => about.len(),
        _ => 0,
    }
}

pub fn name_of(path: &Path) -> String {
    let name = path.file_name().unwrap_or_default();
    name.to_string_lossy().into_owned()
}

/// `base / path` without `.` and `..`, as it is written: no link is looked at.
pub fn joined(base: &Path, path: &Path) -> PathBuf {
    let whole = base.join(path);
    let whole = std::path::absolute(&whole).unwrap_or(whole);
    let mut out = PathBuf::new();
    for part in whole.components() {
        match part {
            Component::ParentDir => _ = out.pop(),
            Component::CurDir => {}
            part => out.push(part),
        }
    }
    out
}

/// For comparing: Windows does not tell `A` from `a`.
fn key(path: &Path) -> PathBuf {
    let path = joined(Path::new(""), path);
    let text = path.to_string_lossy();
    let text = text.strip_prefix(r"\\?\").unwrap_or(&text);
    match cfg!(windows) {
        true => text.to_lowercase().into(),
        false => text.into(),
    }
}

pub fn is_same(a: &Path, b: &Path) -> bool {
    key(a) == key(b)
}

/// Whether `path` is this folder or in it: as it is written, and with the links
/// in the folder resolved.
pub fn is_inside(path: &Path, folder: &Path) -> bool {
    let path = key(path);
    let real = folder.canonicalize().map(|real| key(&real));
    path.starts_with(key(folder)) || real.is_ok_and(|real| path.starts_with(real))
}

/// The object in a JSON file, empty when there is none.
pub fn json(path: &Path) -> Map<String, Value> {
    let text = fs::read(path).unwrap_or_default();
    serde_json::from_slice(&text).unwrap_or_default()
}

/// Whether this is an SQLite file with the table of our documents, or of the
/// parts of a divided store.
pub fn is_store(path: &Path) -> bool {
    use rusqlite::{Connection, OpenFlags};
    let mut head = [0; 16];
    let read = fs::File::open(path).and_then(|mut file| file.read_exact(&mut head));
    if read.is_err() || head != *b"SQLite format 3\0" {
        return false;
    }
    let name = path.to_string_lossy();
    let name = name.strip_prefix(r"\\?\").unwrap_or(&name);
    let mut uri = String::from("file:");
    if cfg!(windows) {
        uri.push('/');
    }
    for byte in name.replace(std::path::MAIN_SEPARATOR, "/").bytes() {
        match byte {
            b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' | b'/' | b':' | b'.' | b'-' | b'_' => {
                uri.push(byte.into());
            }
            _ => uri.push_str(&format!("%{byte:02X}")),
        }
    }
    // Reading only sees tables that are still in the log. It fails when the
    // index of the log is missing, and then the file alone will do.
    ["?mode=ro", "?mode=ro&immutable=1"].iter().any(|how| {
        let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI;
        let sql =
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name IN ('genes', 'shards')";
        Connection::open_with_flags(format!("{uri}{how}"), flags)
            .and_then(|conn| conn.query_row(sql, [], |_| Ok(())))
            .is_ok()
    })
}

// -- Deleting ------------------------------------------------------------------

/// Deletes a file or a folder, and says what could not be deleted.
///
/// A link is refused: the path has changed since it was listed. Links in a
/// folder are deleted as links.
pub fn remove(path: &Path) -> Vec<String> {
    if !is_there(path) {
        return Vec::new();
    }
    if is_link(path) || path.parent().is_some_and(is_link) {
        return vec![format!(
            "{}: is a link now, so it was left alone",
            path.display()
        )];
    }
    let mut problems = Vec::new();
    remove_all(path, &mut problems);
    problems
}

fn remove_all(path: &Path, problems: &mut Vec<String>) {
    let before = problems.len();
    let is_real_folder = is_folder(path);
    if is_real_folder {
        for path in children(path) {
            remove_all(&path, problems);
        }
    }
    let delete = || match is_real_folder {
        true => fs::remove_dir(path),
        false => unlink(path),
    };
    let done = delete().or_else(|e| match e.kind() {
        // Windows does not delete what is read-only.
        ErrorKind::PermissionDenied if cfg!(windows) && !is_link(path) => {
            let mut rights = fs::symlink_metadata(path)?.permissions();
            #[allow(clippy::permissions_set_readonly_false)]
            rights.set_readonly(false);
            fs::set_permissions(path, rights)?;
            delete()
        }
        _ => Err(e),
    });
    match done {
        Ok(()) => {}
        Err(e) if e.kind() == ErrorKind::NotFound => {}
        // That a folder is not empty says nothing new.
        Err(_) if is_real_folder && problems.len() > before => {}
        Err(e) => problems.push(format!("{}: {e}", path.display())),
    }
}

/// Deletes a file, or a link itself.
pub fn unlink(path: &Path) -> std::io::Result<()> {
    // On Windows a link to a folder is deleted as a folder is.
    match fs::remove_file(path) {
        Err(_) if cfg!(windows) && is_link(path) => fs::remove_dir(path),
        done => done,
    }
}

/// Deletes those of these folders that are empty.
pub fn prune(folders: &[PathBuf]) {
    for folder in folders.iter().filter(|folder| !is_link(folder)) {
        let _ = fs::remove_dir(folder);
    }
}
