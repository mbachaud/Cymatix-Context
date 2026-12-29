//! Whose a program of Cymatix is: this install's, another one's, or nobody's
//! any more.
//!
//! This version is a single file, so an install is a program that is there. The
//! Python version is a package in an environment, which can be gone while its
//! Python is still there.

use std::path::{Path, PathBuf};

use cymatix_core::files::is_network_path;

use super::files::{children, is_same, name_of};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Whose {
    This,
    Other,
    /// What it leads to is gone.
    Nobody,
}

/// `C:/x/Cymatix-Server.exe` is `cymatix-server`, on every system.
pub fn stem(program: &str) -> String {
    let name = program.rsplit(['/', '\\']).next().unwrap_or_default();
    let name = name.to_lowercase();
    name.strip_suffix(".exe").unwrap_or(&name).into()
}

/// `python3.12`, `pythonw`, `py`
pub fn is_python(stem: &str) -> bool {
    let stem = stem.trim_end_matches(|c: char| c.is_ascii_digit() || c == '.');
    ["python", "pythonw", "pypy", "py"].contains(&stem)
}

pub fn is_absolute(program: &str) -> bool {
    // Settings can come from another system.
    let is_drive = program.as_bytes().get(1) == Some(&b':');
    program.starts_with(['/', '\\']) || is_drive
}

/// Whether the package of the Python version is where this Python finds it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Package {
    There,
    Missing,
    /// It has no folder of packages where they usually are.
    Unknown,
}

fn package_of(python: &Path, home: &Path) -> Package {
    let folder = python.parent().unwrap_or(Path::new(""));
    let above = folder.parent().unwrap_or(Path::new(""));
    let mut roots = vec![folder.to_path_buf(), above.to_path_buf()];
    if above == Path::new("/usr") {
        roots.push("/usr/local".into());
    }
    let mut places = Vec::new();
    for root in &roots {
        places.push(root.join("Lib"));
        for lib in ["lib", "lib64"] {
            places.extend(children_of_linked(&root.join(lib)));
        }
    }
    let of_a_python = |place: &PathBuf| ["site-packages", "dist-packages"].map(|n| place.join(n));
    let has_us = |place: &PathBuf| {
        children_of_linked(place).iter().any(|path| {
            let name = name_of(path);
            name == "cymatix_context"
                || name.starts_with("cymatix_context-")
                || name.starts_with("__editable__.cymatix_context")
        })
    };
    let all: Vec<PathBuf> = places.iter().flat_map(of_a_python).collect();
    // `pip install --user`
    let mut users = children_of_linked(&home.join(".local").join("lib"));
    users.extend(
        children_of_linked(&home.join("Library").join("Python"))
            .iter()
            .map(|p| p.join("lib").join("python")),
    );
    users.extend(children_of_linked(&home.join("AppData/Roaming/Python")));
    let users: Vec<PathBuf> = users.iter().flat_map(of_a_python).collect();
    if all.iter().chain(&users).any(has_us) {
        return Package::There;
    }
    match all.iter().any(|place| place.is_dir()) {
        true => Package::Missing,
        false => Package::Unknown,
    }
}

/// `lib64` is often a link to `lib`.
fn children_of_linked(folder: &Path) -> Vec<PathBuf> {
    let real = folder.canonicalize().unwrap_or_else(|_| folder.into());
    children(&real)
}

pub struct Owners<'a> {
    /// This program.
    pub program: &'a Path,
    /// It is a part of the desktop app.
    pub is_desktop: bool,
    pub home: &'a Path,
}

impl Owners<'_> {
    /// This program, also one that an update has put aside, or one beside it
    /// with the name from before the first release.
    pub fn is_ours(&self, program: &Path) -> bool {
        let real = |path: &Path| path.canonicalize().unwrap_or_else(|_| path.into());
        if is_same(program, self.program) || is_same(&real(program), &real(self.program)) {
            return true;
        }
        let stem = stem(&name_of(program));
        let is_older = ["cymatix.old", "cymatix-rs.old"]
            .iter()
            .any(|old| stem.starts_with(old))
            || stem == "cymatix-rs";
        let is_engine = self.is_desktop && stem == "cymatix-engine";
        let is_beside = || {
            let folder = |path: &Path| path.parent().map(real);
            folder(program)
                .is_some_and(|folder| self.folders().iter().any(|own| is_same(own, &folder)))
        };
        (is_older || is_engine) && is_beside()
    }

    fn folders(&self) -> Vec<PathBuf> {
        let real = self.program.canonicalize();
        let both = [Some(self.program.to_path_buf()), real.ok()].into_iter();
        both.flatten()
            .filter_map(|p| p.parent().map(PathBuf::from))
            .collect()
    }

    /// Whose it is, by the full path of the program. `unsure` is the answer for a
    /// Python that keeps its packages in an unusual place.
    pub fn of(&self, program: &str, unsure: Whose) -> Whose {
        let path = Path::new(program);
        // Settings of a project name it too, and Windows signs in on a computer
        // that is asked for a file.
        if is_network_path(program) && !is_same(path, self.program) {
            return Whose::Other;
        }
        if self.is_ours(path) {
            return Whose::This;
        }
        if !path.is_file() {
            return Whose::Nobody;
        }
        let stem = stem(program);
        if !is_python(&stem) && stem != "uvicorn" {
            return Whose::Other;
        }
        match package_of(path, self.home) {
            Package::There => Whose::Other,
            Package::Unknown => unsure,
            Package::Missing => Whose::Nobody,
        }
    }
}
