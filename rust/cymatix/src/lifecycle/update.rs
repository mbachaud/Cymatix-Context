//! `update`: puts a newer program in the place of this one.
//!
//! The new one is downloaded beside it, checked, and started once to say its
//! version. Only then the two change places. Servers and launchers that run
//! the old one are started again; if a server does not come up with the new
//! one, the old one comes back. Chats keep what they run until they end.

use std::fs;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use cymatix_core::config::Config;
use cymatix_plugins::order;
use serde_json::Value;
use sysinfo::{ProcessRefreshKind, ProcessesToUpdate, System, UpdateKind};

use super::release::{Release, Source};
use crate::commands::client;
use crate::launcher::processes::{detached, end, is_gone_within};

/// The install script leaves this beside the program.
pub const MARKER: &str = ".cymatix-install.json";
/// The same, before the first release.
pub const OLD_MARKER: &str = ".cymatix-rs-install.json";

#[derive(Default)]
pub struct Wanted {
    pub version: Option<String>,
    pub only_checks: bool,
    /// Say what would happen.
    pub is_dry: bool,
}

pub struct Setup<'a> {
    pub program: &'a Path,
    /// Its version.
    pub current: &'a str,
    pub source: &'a Source,
    /// Where servers that are started again write.
    pub logs: &'a Path,
    /// The free space of the disk with this folder.
    pub free: &'a dyn Fn(&Path) -> Option<u64>,
    pub say: &'a dyn Fn(&str),
    /// Asks the user.
    pub agrees: &'a dyn Fn() -> bool,
    /// For a server to answer.
    pub patience: Duration,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Done {
    Current,
    Available(String),
    Updated(String),
    NotWanted,
}

// -- How it was installed ------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Script,
    Desktop,
    Pip,
    Pipx,
    Uv,
    /// Built by somebody, or copied.
    Unknown,
}

pub fn kind(program: &Path) -> Kind {
    let folder = program.parent().unwrap_or(Path::new(""));
    let above = folder.parent().unwrap_or(Path::new(""));
    let has = |name: &str| above.join(name).exists();
    if folder.join(MARKER).exists() {
        Kind::Script
    } else if folder.ends_with("resources/engine") || folder.ends_with("Resources/engine") {
        Kind::Desktop
    } else if has("uv-receipt.toml") {
        Kind::Uv
    } else if has("pipx_metadata.json") {
        Kind::Pipx
    } else if has("pyvenv.cfg") || has_package(above) {
        Kind::Pip
    } else {
        Kind::Unknown
    }
}

/// Whether Python packages of this folder have ours.
fn has_package(prefix: &Path) -> bool {
    let list = |dir: PathBuf| fs::read_dir(dir).into_iter().flatten().flatten();
    let versions = list(prefix.join("lib")).map(|one| one.path().join("site-packages"));
    let mut places = versions.chain([prefix.join("Lib").join("site-packages")]);
    places.any(|place| {
        list(place).any(|one| {
            let name = one.file_name().to_string_lossy().into_owned();
            name.starts_with("cymatix_context-") && name.ends_with(".dist-info")
        })
    })
}

impl Kind {
    /// What to do instead.
    pub fn advice(self) -> &'static str {
        match self {
            Self::Script => "",
            Self::Desktop => {
                "This program is a part of the desktop app, which updates itself: see its menu."
            }
            Self::Pip => {
                "pip installed this program. Update it with:\n  python -m pip install --upgrade \
                 cymatix-context"
            }
            Self::Pipx => {
                "pipx installed this program. Update it with:\n  pipx upgrade cymatix-context"
            }
            Self::Uv => {
                "uv installed this program. Update it with:\n  uv tool upgrade cymatix-context"
            }
            Self::Unknown => {
                "The install script did not put this program here, so it is left alone. Get the \
                 new version the way you got this one."
            }
        }
    }
}

// -- What runs -----------------------------------------------------------------

#[derive(Clone, Debug)]
pub struct Running {
    pub pid: u32,
    args: Vec<String>,
    env: Vec<(String, String)>,
    folder: Option<PathBuf>,
}

#[derive(Clone, Copy, PartialEq)]
enum Role {
    Server,
    Launcher,
    Other,
}

/// The processes of this program, besides the one that asks.
pub fn running(program: &Path) -> Vec<Running> {
    look(program).0
}

/// The same, and the numbers of those of other accounts. What they were
/// started with is not to be trusted, above all not by an administrator, so
/// nothing of that is started again.
fn look(program: &Path) -> (Vec<Running>, Vec<u32>) {
    let mut system = System::new();
    let what = ProcessRefreshKind::nothing()
        .with_exe(UpdateKind::Always)
        .with_cmd(UpdateKind::Always)
        .with_cwd(UpdateKind::Always)
        .with_environ(UpdateKind::Always)
        .with_user(UpdateKind::Always);
    system.refresh_processes_specifics(ProcessesToUpdate::All, true, what);
    let real = |path: &Path| path.canonicalize().unwrap_or_else(|_| path.into());
    let program = real(program);
    let all = system.processes().iter();
    let ours = all.filter(|(pid, one)| {
        pid.as_u32() != std::process::id()
            && one.thread_kind().is_none()
            && one.exe().is_some_and(|exe| real(exe) == program)
    });
    let texts = |all: &[std::ffi::OsString]| -> Vec<String> {
        all.iter()
            .map(|one| one.to_string_lossy().into_owned())
            .collect()
    };
    let me = system.process(sysinfo::Pid::from_u32(std::process::id()));
    let me = me.and_then(|me| me.user_id());
    let (own, foreign): (Vec<_>, Vec<_>) =
        ours.partition(|(_, one)| me.is_some() && one.user_id() == me);
    let foreign = foreign.iter().map(|(pid, _)| pid.as_u32()).collect();
    let own = own.into_iter().map(|(pid, one)| Running {
        pid: pid.as_u32(),
        args: texts(one.cmd()).into_iter().skip(1).collect(),
        env: texts(one.environ())
            .iter()
            // Windows has some that begin with `=`.
            .filter_map(|line| line.split_once('=').filter(|(name, _)| !name.is_empty()))
            .map(|(name, value)| (name.into(), value.into()))
            .collect(),
        folder: one.cwd().map(PathBuf::from),
    });
    (own.collect(), foreign)
}

impl Running {
    fn role(&self) -> Role {
        match self.args.first().map(String::as_str) {
            Some("serve") => Role::Server,
            Some("launcher") => Role::Launcher,
            _ => Role::Other,
        }
    }

    fn after(&self, name: &str) -> Option<&str> {
        let with = format!("{name}=");
        let mut args = self.args.iter();
        while let Some(arg) = args.next() {
            if arg == name {
                return args.next().map(String::as_str);
            }
            if let Some(value) = arg.strip_prefix(&with) {
                return Some(value);
            }
        }
        None
    }

    fn port(&self) -> u16 {
        let port = self.after("--port").and_then(|port| port.parse().ok());
        port.unwrap_or_else(|| match self.role() {
            Role::Launcher => 11438,
            _ => self.port_of_settings().unwrap_or(11437),
        })
    }

    /// `serve` without a port takes this one: the settings are those it found
    /// from its own folder and with its own variables.
    fn port_of_settings(&self) -> Option<u16> {
        let env = |name: &str| {
            let mut all = self.env.iter();
            all.find(|(one, _)| one == name).map(|(_, v)| v.clone())
        };
        let named = self.after("--config").map(String::from);
        let named = named.or_else(|| env("CYMATIX_CONFIG").filter(|path| !path.is_empty()));
        let path = self
            .folder
            .as_ref()?
            .join(named.unwrap_or("cymatix.toml".into()));
        let (config, _) = Config::load(Some(&path), &env).ok()?;
        config.server.port.try_into().ok()
    }

    fn url(&self) -> String {
        let host = match self.after("--host").unwrap_or("127.0.0.1") {
            "0.0.0.0" | "::" => "127.0.0.1",
            host => host,
        };
        let host = match host.contains(':') && !host.starts_with('[') {
            true => format!("[{host}]"),
            false => host.into(),
        };
        format!("http://{host}:{}", self.port())
    }

    fn shown(&self) -> String {
        let what = match self.role() {
            Role::Server => "server",
            Role::Launcher => "launcher",
            Role::Other => "process",
        };
        format!("{what} on port {} (process {})", self.port(), self.pid)
    }

    /// Starts it again as it was, with the program that is there now.
    fn start(&self, program: &Path, logs: &Path) -> Result<u32, String> {
        let failed = |e: std::io::Error| format!("the {} cannot be started: {e}", self.shown());
        fs::create_dir_all(logs).map_err(failed)?;
        let log = logs.join(format!("update-{}.log", self.port()));
        let log = fs::OpenOptions::new().create(true).append(true).open(log);
        let log = log.map_err(failed)?;
        let mut command = Command::new(program);
        command.args(&self.args);
        // It is not the user who starts it now.
        let is_quiet = ["--no-browser", "--headless"]
            .iter()
            .any(|name| self.args.iter().any(|arg| arg == name));
        if self.role() == Role::Launcher && !is_quiet {
            command.arg("--no-browser");
        }
        if !self.env.is_empty() {
            command.env_clear().envs(self.env.iter().cloned());
        }
        if let Some(folder) = self.folder.as_ref().filter(|folder| folder.is_dir()) {
            command.current_dir(folder);
        }
        command
            .stdin(Stdio::null())
            .stdout(log.try_clone().map_err(failed)?)
            .stderr(log);
        Ok(detached(&mut command).spawn().map_err(failed)?.id())
    }

    /// The version of the server that answers there, `?` if it does not say.
    fn version(&self) -> Option<String> {
        let http = client(Duration::from_secs(2)).ok()?;
        let answer = http.get(format!("{}/health", self.url())).send().ok()?;
        let body: Value = serde_json::from_slice(&answer.bytes().ok()?).ok()?;
        body.get("status")?;
        let version = body["engine"]["version"].as_str();
        Some(version.unwrap_or("?").into())
    }

    fn answers_within(&self, patience: Duration) -> Option<String> {
        let until = Instant::now() + patience;
        loop {
            match self.version() {
                Some(version) => return Some(version),
                None if Instant::now() > until => return None,
                None => std::thread::sleep(Duration::from_millis(100)),
            }
        }
    }
}

// -- The files -----------------------------------------------------------------

/// Names beside the program.
struct Files<'a> {
    program: &'a Path,
}

impl Files<'_> {
    fn beside(&self, what: &str) -> PathBuf {
        let stem = self.program.file_stem().unwrap_or_default();
        let mut name = stem.to_os_string();
        name.push(format!(".{what}{}", std::env::consts::EXE_SUFFIX));
        self.program.with_file_name(name)
    }

    /// Removes what earlier updates left. What still runs stays.
    fn tidy(&self) {
        let stem = self.program.file_stem().unwrap_or_default();
        let stem = stem.to_string_lossy();
        let starts = [format!("{stem}.old"), format!("{stem}.new")];
        let folder = self.program.parent().unwrap_or(Path::new("."));
        for file in fs::read_dir(folder).into_iter().flatten().flatten() {
            let name = file.file_name().to_string_lossy().into_owned();
            if starts.iter().any(|start| name.starts_with(start.as_str())) {
                let _ = fs::remove_file(file.path());
            }
        }
    }

    /// Puts `new` in the place of the program. Returns where that is now.
    fn swap(&self, new: &Path) -> Result<PathBuf, String> {
        let mut old = self.beside("old");
        if old.exists() {
            // A chat still runs the one before.
            old = self.beside(&format!("old-{}", std::process::id()));
        }
        let failed = |e: std::io::Error| {
            let program = self.program.display();
            format!("{program} cannot be replaced: {e}. It is as it was.")
        };
        // Under two names for a moment, so that there is always one to start.
        #[cfg(unix)]
        {
            fs::hard_link(self.program, &old)
                .or_else(|_| fs::copy(self.program, &old).map(drop))
                .map_err(failed)?;
            fs::rename(new, self.program).map_err(|e| {
                let _ = fs::remove_file(&old);
                failed(e)
            })?;
        }
        // Windows lets nobody write over a program that runs, but renames it.
        #[cfg(not(unix))]
        {
            rename_when_free(self.program, &old).map_err(failed)?;
            if let Err(e) = rename_when_free(new, self.program) {
                return Err(match rename_when_free(&old, self.program) {
                    Ok(()) => failed(e),
                    Err(_) => format!(
                        "the new program could not be put in its place ({e}), nor the old one \
                         back. Rename {} to {}.",
                        old.display(),
                        self.program.display()
                    ),
                });
            }
        }
        Ok(old)
    }
}

/// Windows or a virus scanner can hold a program for a moment after it ran, and
/// it cannot be renamed then. Tries for up to five seconds.
#[cfg(not(unix))]
fn rename_when_free(from: &Path, to: &Path) -> std::io::Result<()> {
    // No access, in use, locked. Anything else does not pass by waiting.
    const HELD: [i32; 3] = [5, 32, 33];
    let until = Instant::now() + Duration::from_secs(5);
    loop {
        match fs::rename(from, to) {
            Err(e) if e.raw_os_error().is_some_and(|code| HELD.contains(&code)) => {
                if Instant::now() >= until {
                    return Err(e);
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            done => return done,
        }
    }
}

/// Starts the new program once: it has to run on this computer, and to be what
/// it is said to be.
fn check(new: &Path, version: &str) -> Result<(), String> {
    let mut command = Command::new(new);
    command
        .arg("--version")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    let cannot = |why: String| format!("the new program can not be started here: {why}");
    let until = Instant::now() + Duration::from_secs(30);
    let mut child = loop {
        match detached(&mut command).spawn() {
            // A process that was started while the file was written holds it
            // open for a moment, and Linux does not start such a program.
            Err(e) if e.kind() == ErrorKind::ExecutableFileBusy && Instant::now() < until => {
                std::thread::sleep(Duration::from_millis(50));
            }
            started => break started.map_err(|e| cannot(e.to_string()))?,
        }
    };
    while matches!(child.try_wait(), Ok(None)) {
        if Instant::now() > until {
            let _ = child.kill();
            return Err(cannot("it does not end".into()));
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let done = child
        .wait_with_output()
        .map_err(|e| cannot(e.to_string()))?;
    let said = String::from_utf8_lossy(&done.stdout).trim().to_string();
    match said.strip_prefix("cymatix ") {
        Some(is) if is == version => Ok(()),
        Some(is) => Err(format!(
            "the new program says it is {is}, and not {version}"
        )),
        None => Err(cannot(format!("it ended with {}", done.status))),
    }
}

// -- Updating ------------------------------------------------------------------

pub fn update(wanted: &Wanted, setup: &Setup<'_>) -> Result<Done, String> {
    let Setup { program, say, .. } = *setup;
    let release = setup.source.latest(wanted.version.as_deref())?;
    let (current, version) = (setup.current, release.version.clone());
    let compared = order(&version, current);
    let is_newer = compared.is_some_and(|order| order.is_gt());
    if version == current || (wanted.version.is_none() && !is_newer) {
        say(&format!("cymatix {current} is the newest version."));
        return Ok(Done::Current);
    }
    say(&format!(
        "cymatix {version} can take the place of {current}."
    ));
    if !is_newer {
        say(
            "It is an older version. It may not be able to read a store that this one has \
             written, so copy your stores first.",
        );
    }
    if wanted.only_checks {
        return Ok(Done::Available(version));
    }

    let (all, foreign) = look(program);
    let of = |role: Role| -> Vec<&Running> {
        let some = all.iter().filter(|one| one.role() == role);
        some.collect()
    };
    let (servers, launchers, others) = (of(Role::Server), of(Role::Launcher), of(Role::Other));
    for one in launchers.iter().chain(&servers) {
        say(&format!("Started again: the {}", one.shown()));
    }
    for one in &others {
        let what = one.args.first().map_or("", String::as_str);
        say(&format!(
            "Goes on with {current} until it ends: {what} (process {}). Start your chat program \
             again to change that.",
            one.pid
        ));
    }
    if !foreign.is_empty() {
        say(&format!(
            "Other accounts run it, too, and have to start it again themselves: processes {foreign:?}"
        ));
    }
    if wanted.is_dry {
        return Ok(Done::Available(version));
    }
    if !(setup.agrees)() {
        return Ok(Done::NotWanted);
    }

    let files = Files { program };
    let _one = lock(setup.logs)?;
    files.tidy();
    let folder = program.parent().unwrap_or(Path::new("."));
    // The archive is kept in memory; both programs are on the disk.
    let size = fs::metadata(program).map_or(0, |about| about.len());
    let needed = size.max(release.size) * 2;
    if (setup.free)(folder).is_some_and(|free| free < needed) {
        let folder = folder.display();
        let needed = needed / (1024 * 1024) + 1;
        return Err(format!(
            "{folder} has not enough space: {needed} MB are needed"
        ));
    }
    let new = files.beside("new");
    let ready = prepared(setup, &release, &new);
    let old = ready.and_then(|()| files.swap(&new)).inspect_err(|_| {
        let _ = fs::remove_file(&new);
    })?;

    say("Starting what ran before.");
    launchers.iter().chain(&servers).for_each(|one| stop(one));
    let begun = begin_again(setup, &launchers, &servers, &version);
    if let Err(why) = begun {
        say(&format!("{why}. Putting {current} back."));
        // Whatever the new one runs by now.
        let started = running(program);
        started
            .iter()
            .filter(|one| one.role() != Role::Other)
            .for_each(stop);
        let broken = files.swap(&old)?;
        let back = begin_again(setup, &launchers, &servers, current);
        let _ = fs::remove_file(broken);
        let back = match back {
            Ok(()) => format!("{current} is back and runs again"),
            Err(why) => format!("{current} is back, but {why}"),
        };
        return Err(format!("{version} was not installed: {why}. {back}"));
    }
    if fs::remove_file(&old).is_err() && old.exists() {
        say(&format!(
            "{} is still in use. The next update removes it.",
            old.display()
        ));
    }
    Ok(Done::Updated(version))
}

fn prepared(setup: &Setup<'_>, release: &Release, new: &Path) -> Result<(), String> {
    let size = release.size.div_ceil(1024 * 1024);
    (setup.say)(&format!("Downloading {size} MB"));
    setup.source.fetch(release, new)?;
    check(new, &release.version)
}

/// Held for as long as an update goes on. It ends with this process.
fn lock(folder: &Path) -> Result<fs::File, String> {
    let path = folder.join("update.lock");
    let failed = |e: std::io::Error| format!("{} cannot be written: {e}", path.display());
    fs::create_dir_all(folder).map_err(failed)?;
    let file = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(&path)
        .map_err(failed)?;
    match fs4::FileExt::try_lock(&file) {
        Ok(()) => Ok(file),
        Err(_) => Err("another update is under way".into()),
    }
}

fn stop(one: &Running) {
    end(one.pid);
    if !is_gone_within(one.pid, Duration::from_secs(10)) {
        log::warn!("the {} does not end", one.shown());
    }
}

/// Starts all of them; they have ended. A launcher looks after its servers itself, so
/// a server is only started here when nobody else did.
fn begin_again(
    setup: &Setup<'_>,
    launchers: &[&Running],
    servers: &[&Running],
    version: &str,
) -> Result<(), String> {
    for one in launchers {
        one.start(setup.program, setup.logs)?;
    }
    let is_started = |one: &Running| {
        let its = launchers.first().and_then(|_| {
            // Its first server takes a moment.
            one.answers_within(setup.patience.min(Duration::from_secs(15)))
        });
        its.is_some()
    };
    for one in servers {
        if !is_started(one) {
            one.start(setup.program, setup.logs)?;
        }
    }
    for one in servers {
        match one.answers_within(setup.patience) {
            // Without signing in it does not say.
            Some(is) if is == version || is == "?" => {}
            Some(is) => return Err(format!("the {} still answers as {is}", one.shown())),
            None => return Err(format!("the {} does not answer", one.shown())),
        }
    }
    Ok(())
}
