//! Every place on this computer that Cymatix looks at, in one value
//! (`lifecycle/roots.py`). Tests make their own, so they never reach the real
//! home folder.

use std::path::{Path, PathBuf};

use crate::commands::Env;

#[derive(Debug, Clone)]
pub struct Roots {
    pub home: PathBuf,
    /// What Cymatix notes for itself: `~/.cymatix`.
    pub state: PathBuf,
    /// Where this program was started, or the project that was named.
    pub cwd: PathBuf,
    /// `win32`, `darwin` or `linux`, as Python names them.
    pub platform: &'static str,
    /// Where Windows programs keep their settings.
    pub appdata: Option<PathBuf>,
    /// This program.
    pub program: PathBuf,
}

impl Roots {
    /// The places on this computer.
    pub fn real(env: Env<'_>) -> Result<Self, String> {
        // A guard, not a rule: tests of the program itself set the variables.
        if cfg!(test) {
            return Err("a test must not look at the real machine".into());
        }
        let set = |name: &str| env(name).filter(|value| !value.is_empty());
        let home = set(if cfg!(windows) { "USERPROFILE" } else { "HOME" });
        let home = home.map(PathBuf::from).or_else(std::env::home_dir);
        let home = home.ok_or("there is no home folder")?;
        let failed = |e: std::io::Error| e.to_string();
        Ok(Self {
            state: home.join(".cymatix"),
            home,
            cwd: std::env::current_dir().map_err(failed)?,
            platform: match std::env::consts::OS {
                "windows" => "win32",
                "macos" => "darwin",
                _ => "linux",
            },
            appdata: set("APPDATA").map(PathBuf::from),
            program: std::env::current_exe().map_err(failed)?,
        })
    }

    /// The same with another home folder or project.
    pub fn moved(mut self, home: Option<&Path>, project: Option<&Path>) -> Self {
        if let Some(home) = home {
            self.home = home.to_path_buf();
            self.state = home.join(".cymatix");
        }
        if let Some(project) = project {
            self.cwd = project.to_path_buf();
        }
        self
    }
}

/// `folder / "a/b"`, with the separators of this system.
pub fn under(folder: &Path, path: &str) -> PathBuf {
    let mut whole = folder.to_path_buf();
    whole.extend(path.split('/'));
    whole
}
