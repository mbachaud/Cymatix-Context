//! Looks after one server: starts it, stops it, and finds one that runs
//! already (`launcher/supervisor.py`).
//!
//! A server outlives the launcher that is killed. The next one finds it by
//! its state file or by its command line.

use std::fmt;
use std::fs::OpenOptions;
use std::io::{Read, Seek, SeekFrom};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use super::processes::{command_line, detached, end, find, is_gone_within};
use super::state::{now, State};
use crate::commands::client;

/// How long a server may take before it answers. A big store is slow once.
const READY_WITHIN: Duration = Duration::from_secs(90);
const FREE_WITHIN: Duration = Duration::from_secs(10);
const ASK_WITHIN: Duration = Duration::from_secs(2);

/// What to start and where to note it.
#[derive(Clone, Debug)]
pub struct Spec {
    pub command: Vec<String>,
    /// Added to the environment of the launcher.
    pub env: Vec<(String, String)>,
    pub folder: Option<PathBuf>,
    pub host: String,
    pub port: u16,
    pub state: PathBuf,
    pub log: PathBuf,
    /// Which version is installed. `None` for a lane that runs another one on
    /// purpose.
    pub version: Option<Version>,
}

#[derive(Debug, PartialEq)]
pub enum Failure {
    AlreadyRunning(u32),
    NotRunning,
    /// Something else listens there.
    PortTaken(u16),
    /// It ended before it answered; with the end of its log.
    Died(String),
    /// It was ended, but its port is still in use.
    Stuck(u16),
    Failed(String),
}

impl fmt::Display for Failure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::AlreadyRunning(pid) => write!(f, "cymatix already running (pid={pid})"),
            Self::NotRunning => f.write_str("cymatix is not running"),
            Self::PortTaken(port) => write!(
                f,
                "Port {port} is already in use by a non-cymatix process. Free the port or change \
                 it in cymatix.toml."
            ),
            Self::Died(said) if said.is_empty() => {
                f.write_str("the server ended before it answered")
            }
            Self::Died(said) => write!(f, "the server ended before it answered: {said}"),
            Self::Stuck(port) => write!(f, "Port {port} did not free up after the server ended"),
            Self::Failed(why) => f.write_str(why),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Started {
    pub pid: u32,
    /// It runs, and does not answer yet.
    pub is_pending: bool,
    /// It was running already.
    pub is_adopted: bool,
}

#[derive(Clone, Debug)]
pub struct LastError {
    pub operation: &'static str,
    pub message: String,
    pub at: f64,
}

/// What a running server says it is.
#[derive(Clone, Debug, PartialEq)]
pub struct Version {
    pub name: String,
    pub version: String,
}

impl Version {
    pub fn this() -> Self {
        Self {
            name: "cymatix".into(),
            version: env!("CARGO_PKG_VERSION").into(),
        }
    }
}

struct Inner {
    state: State,
    /// The server this launcher started.
    child: Option<Child>,
    is_pending: bool,
    last_error: Option<LastError>,
    /// The version of a server from elsewhere, if it is not this one.
    other_version: Option<Version>,
}

pub struct Supervisor {
    spec: Mutex<Arc<Spec>>,
    inner: Mutex<Inner>,
    /// Held by whoever starts or stops the server.
    turn: Mutex<()>,
}

impl Supervisor {
    pub fn new(spec: Spec) -> Self {
        Self {
            inner: Mutex::new(Inner {
                state: State::open(&spec.state),
                child: None,
                is_pending: false,
                last_error: None,
                other_version: None,
            }),
            spec: Mutex::new(Arc::new(spec)),
            turn: Mutex::default(),
        }
    }

    pub fn spec(&self) -> Arc<Spec> {
        let spec = self.spec.lock();
        spec.unwrap_or_else(PoisonError::into_inner).clone()
    }

    /// What is started the next time. The port and the files stay the same.
    pub fn change(&self, changed: Spec) {
        let spec = self.spec.lock();
        *spec.unwrap_or_else(PoisonError::into_inner) = Arc::new(changed);
    }

    fn inner(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn turn(&self) -> MutexGuard<'_, ()> {
        self.turn.lock().unwrap_or_else(PoisonError::into_inner)
    }

    // -- What runs -------------------------------------------------------------

    /// Its process, if it runs. A process that has its number by now is not it.
    pub fn pid(&self) -> Option<u32> {
        let mut inner = self.inner();
        if let Some(child) = &mut inner.child {
            // Else a server that ended stays in the list of processes.
            if !matches!(child.try_wait(), Ok(None)) {
                inner.child = None;
            }
        }
        let tracked = inner.state.tracked()?;
        // Nobody else can have the number of a child that still runs. Its
        // command line is empty for a moment after it was started.
        if inner.child.as_ref().map(Child::id) == Some(tracked.pid) {
            return Some(tracked.pid);
        }
        let is_it = command_line(tracked.pid).is_some_and(|line| self.is_ours(&line));
        if !is_it {
            log::info!("the server with pid {} is gone", tracked.pid);
            inner.state.forget();
            inner.is_pending = false;
            return None;
        }
        Some(tracked.pid)
    }

    pub fn uptime_s(&self) -> Option<f64> {
        self.pid()?;
        let since = self.inner().state.tracked()?.since?;
        Some((now() - since).max(0.0))
    }

    /// Whether this launcher started it. Others are left running at the end.
    pub fn owns_it(&self) -> bool {
        self.inner().child.is_some()
    }

    pub fn is_pending(&self) -> bool {
        self.inner().is_pending
    }

    pub fn note_launcher(&self) {
        self.inner().state.note_launcher();
    }

    /// Why it was last stopped or started again, and when.
    pub fn last_restart(&self) -> (Value, Value) {
        self.inner().state.last_restart()
    }

    /// A server on this port that no launcher looks after.
    pub fn stranger(&self) -> Option<u32> {
        if !self.is_taken() {
            return None;
        }
        let found = find(|line| self.is_ours(line));
        found.first().map(|(pid, _)| *pid)
    }

    pub fn last_error(&self) -> Option<LastError> {
        self.inner().last_error.clone()
    }

    /// `Running 0.14.1, installed 0.14.2`, for a server from elsewhere.
    pub fn version_note(&self) -> Option<String> {
        let spec = self.spec();
        let inner = self.inner();
        let other = inner.other_version.as_ref()?;
        let (this, name) = (spec.version.as_ref()?, &other.name);
        Some(format!(
            "Running {name} {}, installed {} {}. Restart to update",
            other.version, this.name, this.version
        ))
    }

    /// Whether this is the command line of a server on this port: this
    /// program, the one this lane names, or the Python server.
    fn is_ours(&self, line: &[String]) -> bool {
        let spec = self.spec();
        is_server(line, spec.port, spec.command.first())
    }

    /// Whether something listens on the port. On this computer that is known at
    /// once, and Windows takes two seconds to say that nobody does.
    fn is_taken(&self) -> bool {
        let spec = self.spec();
        let address = (spec.host.as_str(), spec.port).to_socket_addrs();
        let connects = |address: SocketAddr| {
            let patience = if address.ip().is_loopback() { 200 } else { 500 };
            TcpStream::connect_timeout(&address, Duration::from_millis(patience)).is_ok()
        };
        address.is_ok_and(|mut addresses| addresses.any(connects))
    }

    /// `/health`, if a server answers there.
    fn health(&self) -> Option<Value> {
        if !self.is_taken() {
            return None;
        }
        let spec = self.spec();
        let url = format!("http://{}:{}/health", spec.host, spec.port);
        let reply = client(ASK_WITHIN).ok()?.get(url).send().ok()?;
        let reply = reply.error_for_status().ok()?;
        let body = serde_json::from_slice::<Value>(&reply.bytes().ok()?).ok()?;
        body.get("status").is_some().then_some(body)
    }

    // -- Starting --------------------------------------------------------------

    /// Starts the server, or takes over one that runs on its port already.
    pub fn start(&self) -> Result<Started, Failure> {
        let _turn = self.turn();
        self.noted("start", self.start_now())
    }

    fn start_now(&self) -> Result<Started, Failure> {
        let spec = self.spec();
        if let Some(pid) = self.pid() {
            return Err(Failure::AlreadyRunning(pid));
        }
        if self.is_taken() {
            return match self.take_over() {
                Some(pid) => Ok(Started {
                    pid,
                    is_pending: false,
                    is_adopted: true,
                }),
                None => Err(Failure::PortTaken(spec.port)),
            };
        }
        let failed = |what: &str, e: std::io::Error| Failure::Failed(format!("{what}: {e}"));
        if let Some(folder) = spec.log.parent() {
            std::fs::create_dir_all(folder).map_err(|e| failed("no folder for the log", e))?;
        }
        let log = OpenOptions::new().create(true).append(true).open(&spec.log);
        let mut log = log.map_err(|e| failed("the log cannot be written", e))?;
        let from = log.seek(SeekFrom::End(0)).unwrap_or_default();
        let errors = log.try_clone();
        let errors = errors.map_err(|e| failed("the log cannot be written", e))?;

        let (program, args) = spec.command.split_first().expect("a lane has a program");
        let mut command = Command::new(program);
        command
            .args(args)
            .envs(spec.env.iter().map(|(name, value)| (name, value)))
            .stdin(Stdio::null())
            .stdout(log)
            .stderr(errors);
        if let Some(folder) = &spec.folder {
            command.current_dir(folder);
        }
        let child = detached(&mut command).spawn();
        let child = child.map_err(|e| failed(&format!("{program} cannot be started"), e))?;
        let pid = child.id();
        {
            let mut inner = self.inner();
            let (command, port) = (&spec.command, spec.port);
            inner.state.track(pid, command, port, true);
            inner.child = Some(child);
            inner.is_pending = true;
            inner.other_version = None;
        }
        self.until_it_answers(pid, from)
    }

    fn until_it_answers(&self, pid: u32, log_from: u64) -> Result<Started, Failure> {
        let until = Instant::now() + READY_WITHIN;
        let mut pause = Duration::from_millis(50);
        loop {
            if self.pid() != Some(pid) {
                return Err(Failure::Died(self.end_of_log(log_from)));
            }
            if self.health().is_some() {
                self.inner().is_pending = false;
                log::info!("the server on port {} runs (pid {pid})", self.spec().port);
                return Ok(Started {
                    pid,
                    is_pending: false,
                    is_adopted: false,
                });
            }
            if Instant::now() > until {
                // Ending it now would only make the user start it again.
                log::warn!("the server with pid {pid} does not answer yet");
                return Ok(Started {
                    pid,
                    is_pending: true,
                    is_adopted: false,
                });
            }
            std::thread::sleep(pause);
            pause = (pause * 2).min(Duration::from_millis(500));
        }
    }

    /// The last lines the server wrote since it was started.
    fn end_of_log(&self, from: u64) -> String {
        let read = || -> std::io::Result<Vec<u8>> {
            let mut file = std::fs::File::open(&self.spec().log)?;
            let length = file.metadata()?.len();
            file.seek(SeekFrom::Start(from.max(length.saturating_sub(4_096))))?;
            let mut text = Vec::new();
            file.read_to_end(&mut text)?;
            Ok(text)
        };
        let text = read().unwrap_or_default();
        let text = String::from_utf8_lossy(&text);
        let lines: Vec<&str> = text
            .lines()
            .filter(|line| !line.trim().is_empty())
            .collect();
        lines[lines.len().saturating_sub(3)..].join("\n")
    }

    // -- Finding ---------------------------------------------------------------

    /// Looks for a server that runs already. An older version that a launcher
    /// started is started again as this one.
    pub fn adopt(&self) -> Option<Started> {
        let spec = self.spec();
        let _turn = self.turn();
        let pid = match self.pid() {
            Some(pid) => pid,
            None => self.take_over()?,
        };
        let (is_mine, was_ours) = {
            let inner = self.inner();
            let tracked = inner.state.tracked();
            let was_ours = tracked.and_then(|tracked| tracked.is_ours) == Some(true);
            (inner.child.is_some(), was_ours)
        };
        let adopted = Started {
            pid,
            is_pending: false,
            is_adopted: true,
        };
        let port = spec.port;
        let Some(this) = spec.version.as_ref().filter(|_| !is_mine) else {
            return Some(adopted);
        };
        let Some(other) = self.version() else {
            log::info!("the server on port {port} does not say its version; it goes on");
            return Some(adopted);
        };
        if other == *this {
            self.inner().other_version = None;
            return Some(adopted);
        }
        if !was_ours {
            self.inner().other_version = Some(other);
            if let Some(note) = self.version_note() {
                log::warn!("port {port}: {note}");
            }
            return Some(adopted);
        }
        log::info!("the server on port {port} is {other:?}; it is started again");
        let done = self
            .stop_now("another version of the launcher started")
            .and_then(|()| self.start_now());
        match self.noted("restart", done) {
            Ok(started) => Some(started),
            Err(e) => {
                log::warn!("the server on port {port} could not be started again: {e}");
                None
            }
        }
    }

    fn version(&self) -> Option<Version> {
        let health = self.health()?;
        let text = |name: &str| health["engine"][name].as_str().map(String::from);
        Some(Version {
            name: text("name")?,
            version: text("version")?,
        })
    }

    /// The server on this port that nobody here started.
    fn take_over(&self) -> Option<u32> {
        self.health()?;
        let mut found = find(|line| self.is_ours(line));
        // Two on one port: only one of them listens, and it is not known which.
        if found.len() != 1 {
            log::debug!("{} processes fit port {}", found.len(), self.spec().port);
            return None;
        }
        let (pid, line) = found.remove(0);
        log::info!(
            "a server runs on port {} already (pid {pid})",
            self.spec().port
        );
        let mut inner = self.inner();
        inner.state.track(pid, &line, self.spec().port, false);
        inner.child = None;
        inner.is_pending = false;
        Some(pid)
    }

    // -- Stopping --------------------------------------------------------------

    pub fn stop(&self, reason: &str) -> Result<(), Failure> {
        // A server that is just being started must be stopped at once, so this
        // does not wait for its turn.
        self.noted("stop", self.stop_now(reason))
    }

    fn stop_now(&self, reason: &str) -> Result<(), Failure> {
        let pid = self.pid().ok_or(Failure::NotRunning)?;
        self.announce(reason);
        self.inner().state.note_restart(reason);
        end(pid);
        if let Some(mut child) = self.inner().child.take() {
            let _ = child.wait();
        }
        let until = Instant::now() + FREE_WITHIN;
        while !is_gone_within(pid, Duration::from_millis(200)) || self.is_taken() {
            if Instant::now() > until {
                return Err(Failure::Stuck(self.spec().port));
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        let mut inner = self.inner();
        inner.state.forget();
        inner.is_pending = false;
        inner.other_version = None;
        log::info!("the server with pid {pid} is stopped");
        Ok(())
    }

    /// Tells the sessions of a Python server that it will be gone for a
    /// moment. The Rust server has no such place.
    fn announce(&self, reason: &str) {
        let spec = self.spec();
        let (host, port) = (&spec.host, spec.port);
        let url = format!("http://{host}:{port}/admin/announce_restart");
        let body = json!({
            "actor": "launcher",
            "reason": reason,
            "expected_downtime_s": FREE_WITHIN.as_secs(),
        });
        let sent = client(ASK_WITHIN).ok().and_then(|http| {
            let request = http.post(url).header("Content-Type", "application/json");
            request.body(body.to_string()).send().ok()
        });
        if sent.is_some_and(|reply| reply.status().is_success()) {
            // Long enough for whoever listens to see it.
            std::thread::sleep(Duration::from_millis(750));
        }
    }

    pub fn restart(&self, reason: &str) -> Result<Started, Failure> {
        let _turn = self.turn();
        let stopped = match self.stop_now(reason) {
            Ok(()) | Err(Failure::NotRunning) => Ok(()),
            Err(e) => Err(e),
        };
        self.noted("restart", stopped.and_then(|()| self.start_now()))
    }

    /// When the launcher ends: stops the server it started, and leaves any
    /// other one running. Says whether it stopped one.
    pub fn stop_if_mine(&self, reason: &str) -> bool {
        match self.pid() {
            Some(pid) if !self.owns_it() => {
                let port = self.spec().port;
                log::info!(
                    "the server on port {port} (pid {pid}) goes on: it was started elsewhere"
                );
                false
            }
            Some(_) => match self.stop(reason) {
                Ok(()) => true,
                Err(e) => {
                    log::warn!("the server could not be stopped: {e}");
                    false
                }
            },
            None => false,
        }
    }

    /// Remembers what went wrong, for the dashboard.
    fn noted<T>(&self, operation: &'static str, done: Result<T, Failure>) -> Result<T, Failure> {
        let is_no_error = matches!(
            done,
            Err(Failure::AlreadyRunning(_)) | Err(Failure::NotRunning)
        );
        if !is_no_error {
            self.inner().last_error = done.as_ref().err().map(|e| LastError {
                operation,
                message: e.to_string(),
                at: now(),
            });
        }
        done
    }
}

/// The number behind `--port`.
fn port_in(line: &[String]) -> Option<u16> {
    let behind = |pair: &[String]| (pair[0] == "--port").then(|| pair[1].clone());
    let joined = |word: &String| word.strip_prefix("--port=").map(String::from);
    let port = line.windows(2).find_map(behind);
    port.or_else(|| line.iter().find_map(joined))?.parse().ok()
}

/// Whether this is the command line of a server on this port. `own` is the
/// program of a lane that has one.
fn is_server(line: &[String], port: u16, own: Option<&String>) -> bool {
    let is_python = line.iter().any(|p| p.contains("cymatix_context._asgi:app"));
    let stem = |program: &String| {
        let name = program.rsplit(['/', '\\']).next().unwrap_or_default();
        let name = name.to_lowercase();
        name.strip_suffix(".exe").unwrap_or(&name).to_string()
    };
    let program = line.first().map(stem);
    let is_rust = line.get(1).is_some_and(|word| word == "serve")
        && (["cymatix", "cymatix-rs"]
            .map(|name| Some(name.into()))
            .contains(&program)
            || program == own.map(stem));
    // It may have another port from its settings: who asks also looks who answers.
    let usual = (program == Some("cymatix".into())).then_some(11437);
    (is_python || is_rust) && port_in(line).or(usual) == Some(port)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn servers_of_both_versions_are_known_by_their_command_line() {
        let is_ours = |line: &str| {
            let line: Vec<String> = line.split(' ').map(String::from).collect();
            is_server(&line, 11500, Some(&"D:\\own\\Server.exe".into()))
        };
        for line in [
            "C:\\x\\Cymatix-RS.exe serve --store s --port 11500",
            "C:\\x\\Cymatix.exe serve --port 11500",
            "/x/cymatix-rs serve --port=11500",
            "/x/server serve --port 11500",
            "python3 -m uvicorn cymatix_context._asgi:app --host 127.0.0.1 --port 11500",
        ] {
            assert!(is_ours(line), "{line}");
        }
        for line in [
            "",
            "/x/cymatix-rs serve",
            "/x/cymatix-rs serve --port 11501",
            "/x/cymatix-rs mcp serve --port 11500",
            "/x/other serve --port 11500",
            "python3 -m uvicorn other:app --port 11500",
        ] {
            assert!(!is_ours(line), "{line}");
        }
        // Without a port it is the usual one.
        let usual: Vec<String> = ["/x/cymatix", "serve"].map(String::from).into();
        assert!(is_server(&usual, 11437, None) && !is_server(&usual, 11500, None));
    }
}
