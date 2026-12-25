//! Which lanes may run side by side, and what each of them starts
//! (`lanes.py`, `launcher/lane_supervisors.py`, `launcher/snapshot.py`).

use std::collections::HashMap;
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

use cymatix_core::config::Lane;
use cymatix_core::lanes::PRIMARY;
use rusqlite::backup::{Backup, StepResult};
use rusqlite::{Connection, OpenFlags};

use super::supervisor::{Spec, Version};

const BENCH: &str = "bench";
/// Ports that belong to something else.
const RESERVED: [(i64, &str); 3] = [
    (11438, "the launcher UI"),
    (11440, "the encoder daemon (#376)"),
    (8787, "the Headroom proxy"),
];

/// An absolute path without `.` and `..`, from the folder of the launcher.
pub fn resolved(path: &str, base: &Path) -> PathBuf {
    let whole = base.join(path);
    let whole = std::path::absolute(&whole).unwrap_or(whole);
    // As far as it exists it is taken as the system sees it, links and all.
    for at in whole.ancestors() {
        if let (Ok(real), Ok(rest)) = (at.canonicalize(), whole.strip_prefix(at)) {
            let mut out = without_sign(real);
            for part in rest.components() {
                match part {
                    Component::ParentDir => _ = out.pop(),
                    part => out.push(part),
                }
            }
            return out;
        }
    }
    whole
}

/// Windows writes `\\?\` before a real path, which few programs understand.
fn without_sign(path: PathBuf) -> PathBuf {
    let text = path.to_string_lossy();
    match text.strip_prefix(r"\\?\") {
        Some(plain) if !plain.starts_with("UNC") => plain.into(),
        _ => path,
    }
}

/// As Python shows a text in a message.
fn quoted(text: &str) -> String {
    let mark = match text.contains('\'') && !text.contains('"') {
        true => '"',
        false => '\'',
    };
    let text = text.replace('\\', "\\\\");
    let text = match mark {
        '\'' => text.replace('\'', "\\'"),
        _ => text,
    };
    format!("{mark}{text}{mark}")
}

fn is_good_name(name: &str) -> bool {
    let is_plain = |b: u8| b.is_ascii_lowercase() || b.is_ascii_digit();
    let bytes = name.as_bytes();
    (1..=32).contains(&bytes.len())
        && is_plain(bytes[0])
        && bytes.iter().all(|b| is_plain(*b) || b"-_".contains(b))
}

/// Says all that is wrong with this set of lanes. `metrics.json` lies beside
/// each store, so no two lanes may share a folder.
pub fn validate(lanes: &[Lane], base: &Path) -> Result<(), String> {
    let mut problems = Vec::new();
    let mut names: Vec<&str> = Vec::new();
    let mut ports: HashMap<i64, &str> = HashMap::new();
    let mut folders: HashMap<PathBuf, &str> = HashMap::new();
    for (i, lane) in lanes.iter().enumerate() {
        let name = quoted(&lane.name);
        if !is_good_name(&lane.name) {
            problems.push(format!(
                "lane name {name} is invalid (use 1-32 lowercase letters, digits, '-' or '_')"
            ));
        }
        if lane.name == PRIMARY && i != 0 {
            problems.push(format!(
                "lane name {} is reserved for the primary lane ([server] port + [genome] path); \
                 pick another name",
                quoted(PRIMARY)
            ));
        }
        if names.contains(&lane.name.as_str()) {
            problems.push(format!("lane name {name} is declared more than once"));
        }
        names.push(&lane.name);

        let port = lane.port;
        if let Some((_, owner)) = RESERVED.iter().find(|(reserved, _)| *reserved == port) {
            problems.push(format!("lane {name}: port {port} is reserved for {owner}"));
        } else if let Some(other) = ports.get(&port) {
            let other = quoted(other);
            problems.push(format!(
                "lane {name}: port {port} is already used by lane {other}"
            ));
        } else {
            ports.insert(port, &lane.name);
        }

        let store = resolved(&lane.genome_path, base);
        let folder = store.parent().unwrap_or(&store).to_path_buf();
        if let Some(other) = folders.get(&folder) {
            problems.push(format!(
                "lane {name}: knowledge-store directory {} is shared with lane {}; give each lane \
                 its own directory",
                folder.display(),
                quoted(other)
            ));
        } else {
            folders.insert(folder, &lane.name);
        }
    }
    for lane in lanes.iter().filter(|lane| !lane.program.is_empty()) {
        let name = quoted(&lane.name);
        if lane.name == PRIMARY {
            problems.push(format!(
                "lane {name}: the primary lane cannot have a program"
            ));
        } else if !lane.python_executable.is_empty() || !lane.engine_path.is_empty() {
            problems.push(format!(
                "lane {name}: program cannot be combined with python_executable or engine_path"
            ));
        }
    }
    for lane in lanes.iter().filter(|lane| !lane.genome_source.is_empty()) {
        let (name, source) = (quoted(&lane.name), &lane.genome_source);
        match source
            .strip_prefix("snapshot:")
            .filter(|from| !from.is_empty())
        {
            None => problems.push(format!(
                "lane {name}: genome_source {} is not 'snapshot:<lane>'",
                quoted(source)
            )),
            Some(from) if from == lane.name => {
                problems.push(format!("lane {name}: genome_source cannot snapshot itself"))
            }
            Some(from) if !names.contains(&from) => problems.push(format!(
                "lane {name}: genome_source names unknown lane {}",
                quoted(from)
            )),
            Some(_) => {}
        }
    }
    match problems.is_empty() {
        true => Ok(()),
        false => Err(problems.join("; ")),
    }
}

/// The lane whose store this one serves a copy of.
fn source_of<'a>(lane: &Lane, lanes: &'a [Lane]) -> Option<&'a Lane> {
    let from = lane.genome_source.strip_prefix("snapshot:")?;
    lanes.iter().find(|other| other.name == from)
}

// -- What a lane starts --------------------------------------------------------

/// What the server of a lane finds in its environment. Paths are absolute: it
/// may run in another folder.
pub fn environment(
    lane: &Lane,
    base: &Path,
    inherited_path: Option<&str>,
) -> Vec<(String, String)> {
    let shown = |path: &str| resolved(path, base).to_string_lossy().into_owned();
    let mut env = vec![
        ("CYMATIX_LANE".into(), lane.name.clone()),
        ("CYMATIX_SERVER_PORT".into(), lane.port.to_string()),
        ("CYMATIX_GENOME_PATH".into(), shown(&lane.genome_path)),
    ];
    if !lane.config_path.is_empty() {
        env.push(("CYMATIX_CONFIG".into(), shown(&lane.config_path)));
    }
    if !lane.engine_path.is_empty() {
        let before = inherited_path.filter(|path| !path.is_empty());
        let paths = [Some(shown(&lane.engine_path)), before.map(String::from)];
        let mark = if cfg!(windows) { ";" } else { ":" };
        let paths: Vec<String> = paths.into_iter().flatten().collect();
        env.push(("PYTHONPATH".into(), paths.join(mark)));
    }
    env
}

/// The command line of a lane's server. A lane that names a Python or a
/// source tree of it runs the Python server; one that names a program runs
/// that; every other one runs this program.
pub fn command(lane: &Lane, host: &str, base: &Path, this: &Path) -> Vec<String> {
    let port = lane.port.to_string();
    if !lane.python_executable.is_empty() || !lane.engine_path.is_empty() {
        let usual = if cfg!(windows) { "python" } else { "python3" };
        let python = match lane.python_executable.as_str() {
            "" => usual,
            python => python,
        };
        let line = [python, "-m", "uvicorn", "cymatix_context._asgi:app"];
        let place = ["--host", host, "--port", &port];
        return line.into_iter().chain(place).map(String::from).collect();
    }
    let shown = |path: &str| resolved(path, base).to_string_lossy().into_owned();
    let program = match lane.program.as_str() {
        "" => this.to_string_lossy().into_owned(),
        program => shown(program),
    };
    let mut line = vec![program, "serve".into()];
    if !lane.config_path.is_empty() {
        line.extend(["--config".into(), shown(&lane.config_path)]);
    }
    line.extend(["--store".into(), shown(&lane.genome_path)]);
    line.extend(["--host".into(), host.into(), "--port".into(), port]);
    line
}

/// Where the launcher keeps what it knows about a lane's server, and its log.
/// The names of the lane for measurements are older than lanes.
pub fn state_files(name: &str, folder: &Path) -> (PathBuf, PathBuf) {
    let (state, log) = match name {
        PRIMARY => ("state.json".into(), "cymatix.log".into()),
        BENCH => ("bench-state.json".into(), "cymatix-bench.log".into()),
        name => (format!("{name}-state.json"), format!("cymatix-{name}.log")),
    };
    (folder.join(state), folder.join(log))
}

/// A lane as the launcher runs it.
pub struct Plan {
    pub lane: Lane,
    pub spec: Spec,
    /// The store a copy is taken from, and where to.
    pub snapshot: Option<(PathBuf, PathBuf)>,
}

pub struct Setting<'a> {
    pub host: &'a str,
    /// The folder of the launcher.
    pub base: &'a Path,
    /// This program.
    pub program: &'a Path,
    /// Where the state files lie: `~/.cymatix/launcher`.
    pub state: &'a Path,
    /// `PYTHONPATH` as the launcher found it.
    pub python_path: Option<&'a str>,
}

/// Works out all lanes, the primary one first, or says why they do not fit.
pub fn plan(lanes: &[Lane], setting: &Setting<'_>) -> Result<Vec<Plan>, String> {
    validate(lanes, setting.base)?;
    Ok(unchecked(lanes, setting))
}

/// The same for lanes that are known to fit.
pub fn unchecked(lanes: &[Lane], setting: &Setting<'_>) -> Vec<Plan> {
    let plans = lanes.iter().map(|lane| {
        let base = setting.base;
        let (state, log) = state_files(&lane.name, setting.state);
        let own = [&lane.program, &lane.python_executable, &lane.engine_path];
        let tree = Some(&lane.engine_path).filter(|path| !path.is_empty());
        let store = |lane: &Lane| resolved(&lane.genome_path, base);
        Plan {
            spec: Spec {
                command: command(lane, setting.host, base, setting.program),
                env: environment(lane, base, setting.python_path),
                folder: tree.map(|tree| resolved(tree, base)),
                host: setting.host.into(),
                port: u16::try_from(lane.port).unwrap_or_default(),
                state,
                log,
                // Those run other versions on purpose.
                version: own.into_iter().all(String::is_empty).then(Version::this),
            },
            snapshot: source_of(lane, lanes).map(|source| (store(source), store(lane))),
            lane: lane.clone(),
        }
    });
    plans.collect()
}

// -- Copies of a store ---------------------------------------------------------

#[derive(Debug)]
pub struct Copied {
    pub source: PathBuf,
    pub dest: PathBuf,
    pub bytes: u64,
    pub seconds: f64,
}

/// Takes the copy a lane serves, when there is none yet or when asked to.
/// Its server must not run then.
pub fn ensure_snapshot(plan: &Plan, refresh: bool) -> Result<Option<Copied>, String> {
    match &plan.snapshot {
        Some((from, to)) if refresh || !to.exists() => copy_store(from, to).map(Some),
        _ => Ok(None),
    }
}

/// Copies a store that may be in use, as it is at one moment.
pub fn copy_store(from: &Path, to: &Path) -> Result<Copied, String> {
    let shown = from.display();
    if !from.is_file() {
        return Err(format!("snapshot source {shown} does not exist"));
    }
    if from == to {
        return Err(format!(
            "snapshot source and destination are the same file: {shown}"
        ));
    }
    let failed = |e: &dyn std::fmt::Display| format!("backup of {shown} failed: {e}");
    let folder = to.parent().unwrap_or(Path::new("."));
    std::fs::create_dir_all(folder).map_err(|e| failed(&e))?;
    let name = to.file_name().unwrap_or_default().to_string_lossy();
    let half = folder.join(format!(".{name}.snapshot-tmp"));
    let _ = std::fs::remove_file(&half);

    let started = Instant::now();
    if let Err(e) = back_up(from, &half) {
        let _ = std::fs::remove_file(&half);
        return Err(failed(&e));
    }
    // What the old copy had not written back yet does not belong to the new.
    for ending in ["-wal", "-shm"] {
        let mut beside = to.as_os_str().to_owned();
        beside.push(ending);
        match std::fs::remove_file(PathBuf::from(beside)) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => return Err(failed(&e)),
            _ => {}
        }
    }
    std::fs::rename(&half, to).map_err(|e| failed(&e))?;
    let bytes = std::fs::metadata(to).map_err(|e| failed(&e))?.len();
    Ok(Copied {
        source: from.to_path_buf(),
        dest: to.to_path_buf(),
        bytes,
        seconds: started.elapsed().as_secs_f64(),
    })
}

fn back_up(from: &Path, to: &Path) -> rusqlite::Result<()> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let from = Connection::open_with_flags(from, flags)?;
    let mut to = Connection::open(to)?;
    let backup = Backup::new(&from, &mut to)?;
    let until = Instant::now() + Duration::from_secs(30);
    // All pages at once: writes in between would make it begin again.
    loop {
        match backup.step(-1)? {
            StepResult::Done => return Ok(()),
            StepResult::Busy | StepResult::Locked if Instant::now() > until => {
                let busy = rusqlite::ffi::Error::new(rusqlite::ffi::SQLITE_BUSY);
                let why = Some("it is in use".into());
                return Err(rusqlite::Error::SqliteFailure(busy, why));
            }
            _ => std::thread::sleep(Duration::from_millis(100)),
        }
    }
}
