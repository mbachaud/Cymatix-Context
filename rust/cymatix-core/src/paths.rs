//! Words taken from a document's source path
//! (`knowledge_store.path_tokens`, `file_tokens`).

use std::collections::BTreeSet;

use crate::pytext;

/// Too common in paths to say anything about a document.
#[rustfmt::skip]
const NOISE: &[&str] = &[
    "f", "c", "d", "e", "g", "h",
    "projects", "project", "src", "lib", "app", "apps", "test", "tests",
    "docs", "doc", "main", "master", "common", "shared", "core", "util",
    "utils", "include", "includes", "public", "private", "tmp", "temp",
    "cache", "dist", "build", "bin", "obj", "x64", "x86", "arm64", "debug",
    "release", "data", "file", "files", "assets", "resources", "scripts",
    "config", "configs", "node_modules", "pycache", "__pycache__",
    "init", "index", "new", "old", "copy", "readme", "license",
    "py", "js", "ts", "tsx", "jsx", "md", "txt", "json", "toml", "yaml",
    "yml", "ini", "cfg", "xml", "html", "css", "scss", "rs", "go",
    "java", "cpp", "hpp", "sh", "bat", "ps1", "log",
];

/// The words of the whole path, folders included.
pub fn path_tokens(path: &str) -> BTreeSet<String> {
    // Hyphens and underscores separate too, so no word needs a second split.
    path.split(|c: char| "\\/-_.:".contains(c) || pytext::is_space(c))
        .map(pytext::lower)
        .filter(|word| pytext::char_len(word) > 1 && !NOISE.contains(&word.as_str()))
        .collect()
}

/// The words of the file name only.
pub fn file_tokens(path: &str) -> BTreeSet<String> {
    let separator = if path.contains('/') { '/' } else { '\\' };
    path_tokens(path.rsplit(separator).next().unwrap_or_default())
}
