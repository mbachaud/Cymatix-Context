//! What a launcher knows about a server, in a file that outlives it
//! (`launcher/state.py`). The Python launcher reads and writes the same file,
//! so fields this one does not know are kept.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Map, Value};

use crate::chats::entries::native;
use crate::output::Style;

pub struct State {
    path: PathBuf,
    fields: Map<String, Value>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Tracked {
    pub pid: u32,
    pub since: Option<f64>,
    /// A launcher started it. `None` when the Python one wrote this, which
    /// does not say.
    pub is_ours: Option<bool>,
}

pub fn now() -> f64 {
    let now = SystemTime::now().duration_since(UNIX_EPOCH);
    now.unwrap_or_default().as_secs_f64()
}

/// The fields of Python's `LauncherState`.
fn fresh() -> Map<String, Value> {
    let fields = json!({
        "cymatix_pid": null,
        "cymatix_port": 11437,
        "cymatix_start_time": null,
        "cymatix_command": [],
        "launcher_pid": null,
        "launcher_start_time": null,
        "last_restart_reason": null,
        "last_restart_at": null,
        "headroom_pid": null,
        "headroom_port": 8787,
        "headroom_start_time": null,
        "headroom_command": [],
        "headroom_owned": false,
    });
    match fields {
        Value::Object(fields) => fields,
        _ => unreachable!("an object was written"),
    }
}

impl State {
    /// A file that cannot be read counts as none.
    pub fn open(path: &Path) -> Self {
        let mut fields = fresh();
        match fs::read(path) {
            Ok(text) => match serde_json::from_slice::<Map<String, Value>>(&text) {
                Ok(saved) => fields.extend(saved),
                Err(e) => log::warn!("{} is damaged and is begun again: {e}", path.display()),
            },
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => log::warn!("cannot read {}: {e}", path.display()),
        }
        Self {
            path: path.to_path_buf(),
            fields,
        }
    }

    pub fn tracked(&self) -> Option<Tracked> {
        let pid = self.fields["cymatix_pid"].as_u64()?;
        Some(Tracked {
            pid: u32::try_from(pid).ok().filter(|pid| *pid > 0)?,
            since: self.fields["cymatix_start_time"].as_f64(),
            is_ours: self.fields.get("cymatix_owned").and_then(Value::as_bool),
        })
    }

    pub fn track(&mut self, pid: u32, command: &[String], port: u16, is_ours: bool) {
        self.set(json!({
            "cymatix_pid": pid,
            "cymatix_command": command,
            "cymatix_port": port,
            "cymatix_start_time": now(),
            "cymatix_owned": is_ours,
        }));
    }

    pub fn forget(&mut self) {
        self.fields.shift_remove("cymatix_owned");
        self.set(json!({
            "cymatix_pid": null,
            "cymatix_start_time": null,
            "cymatix_command": [],
        }));
    }

    pub fn note_restart(&mut self, reason: &str) {
        self.set(json!({"last_restart_reason": reason, "last_restart_at": now()}));
    }

    /// Why it was last stopped or started again, and when.
    pub fn last_restart(&self) -> (Value, Value) {
        let field = |name: &str| self.fields[name].clone();
        (field("last_restart_reason"), field("last_restart_at"))
    }

    pub fn note_launcher(&mut self) {
        self.set(json!({"launcher_pid": std::process::id(), "launcher_start_time": now()}));
    }

    /// A launcher that cannot write this down still looks after its servers.
    fn set(&mut self, changes: Value) {
        if let Value::Object(changes) = changes {
            self.fields.extend(changes);
        }
        if let Err(e) = self.write() {
            log::warn!("{} could not be written: {e}", self.path.display());
        }
    }

    fn write(&self) -> io::Result<()> {
        let style = Style {
            sorts: true,
            indents: true,
            is_tight: false,
            is_ascii: true,
        };
        let folder = self.path.parent().unwrap_or(Path::new("."));
        fs::create_dir_all(folder)?;
        let half = folder.join(format!("state_{}_{}.tmp", std::process::id(), now()));
        let text = style.text(&Value::from(self.fields.clone()));
        let written = fs::write(&half, native(&text));
        written
            .and_then(|()| fs::rename(&half, &self.path))
            .inspect_err(|_| _ = fs::remove_file(&half))
    }
}
