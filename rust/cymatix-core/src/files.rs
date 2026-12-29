//! Files as Python sees them.

use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::pytext;

/// `st_mtime`: the same number to the last bit, so that a store goes from one
/// engine to the other without reading every file again.
pub fn seconds(at: SystemTime) -> f64 {
    match at.duration_since(UNIX_EPOCH) {
        Ok(d) => d.as_secs() as f64 + 1e-9 * f64::from(d.subsec_nanos()),
        // Python counts whole seconds down and the rest up.
        Err(e) => {
            let before = e.duration();
            match before.subsec_nanos() {
                0 => -(before.as_secs() as f64),
                rest => -(before.as_secs() as f64 + 1.0) + 1e-9 * f64::from(1_000_000_000 - rest),
            }
        }
    }
}

/// Whether Windows would connect to another host for this path, and offer it
/// the user's login. Whoever wrote the document chose the path.
pub fn is_network_path(path: &str) -> bool {
    let start = pytext::char_prefix(path, 4).replace('/', "\\");
    cfg!(windows) && (start.starts_with(r"\\") || start == r"\??\")
}

/// `Path(root).expanduser().resolve()`: absolute, without links, and spelled
/// as the disk spells it. Works for a folder that is not there.
pub fn resolved(root: &str) -> PathBuf {
    let home = || {
        let variable = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
        std::env::var_os(variable).map(PathBuf::from)
    };
    let root = match root.strip_prefix('~') {
        Some(rest) if rest.is_empty() || rest.starts_with(['/', '\\']) => match home() {
            Some(home) => home.join(rest.trim_start_matches(['/', '\\'])),
            None => root.into(),
        },
        _ => PathBuf::from(root),
    };
    real_path(&root)
}

/// `os.path.realpath`: as `resolved`, with `~` as any other name.
pub fn real_path(path: &Path) -> PathBuf {
    let root = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let mut missing = Vec::new();
    let mut there = root.as_path();
    loop {
        if let Ok(real) = std::fs::canonicalize(there) {
            let real = plain(&real);
            return missing
                .into_iter()
                .rev()
                .fold(real, |path, part| path.join(part));
        }
        match (there.parent(), there.file_name()) {
            (Some(parent), Some(name)) => {
                missing.push(name.to_os_string());
                there = parent;
            }
            _ => return root,
        }
    }
}

/// Without the `\\?\` Windows puts before a resolved path.
fn plain(path: &Path) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(share) = text.strip_prefix(r"\\?\UNC\") {
        return format!(r"\\{share}").into();
    }
    match text.strip_prefix(r"\\?\") {
        Some(rest) => rest.into(),
        None => path.to_path_buf(),
    }
}
