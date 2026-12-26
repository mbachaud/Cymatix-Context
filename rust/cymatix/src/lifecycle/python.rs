//! The Python version of Cymatix, where it is still installed. Its command had
//! the name this program has now.

use std::fs::File;
use std::io::Read;
use std::path::Path;

/// The programs pip and uv make for a command on Windows are smaller than this,
/// and this one is many times larger.
const LARGEST_STUB: u64 = 2 * 1024 * 1024;

/// Whether this file starts Python: a script, or on Windows a small program with
/// the script behind it.
pub fn is_command(path: &Path) -> bool {
    let Ok(mut file) = File::open(path) else {
        return false;
    };
    let mut data = Vec::new();
    if file.by_ref().take(2).read_to_end(&mut data).is_err() {
        return false;
    }
    if data == b"#!" {
        return true;
    }
    let is_small = file
        .metadata()
        .is_ok_and(|about| about.len() < LARGEST_STUB);
    if data != b"MZ" || !is_small || file.read_to_end(&mut data).is_err() {
        return false;
    }
    data.windows(6)
        .any(|word| word.eq_ignore_ascii_case(b"python"))
}
