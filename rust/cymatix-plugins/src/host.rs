//! Runs plugins and asks them. Each has a thread that starts it again when it
//! ends.

use std::fmt;
use std::io::{Read, Write};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use reqwest::blocking::Client;
use serde_json::{json, Value};

use cymatix_core::config::Config;

use crate::folder::{Found, Plugin};
use crate::manifest::Part;

const READY: &str = "CYMATIX_PLUGIN_READY ";
const READY_WITHIN: Duration = Duration::from_secs(10);
const ANSWER_WITHIN: Duration = Duration::from_secs(5);
const END_WITHIN: Duration = Duration::from_secs(5);
const LONGEST_ANSWER: usize = 1 << 20;
/// Seconds before it is started again, each time it fails.
const PAUSES: [u64; 7] = [1, 2, 4, 8, 16, 32, 60];
/// After running this long it counts as healthy again.
const HEALTHY_AFTER: Duration = Duration::from_secs(60);
const LOOK_EVERY: Duration = Duration::from_millis(100);
/// More of one line is not kept.
const LONGEST_LINE: usize = 4096;

/// What the plugins of a host are told.
pub struct Belongs {
    /// `launcher` or `server`
    pub role: &'static str,
    /// The Cymatix server.
    pub url: String,
    /// Each plugin gets a folder of its own in this one.
    pub data: PathBuf,
    /// Other variables.
    pub more: Vec<(&'static str, String)>,
}

impl Belongs {
    /// With the path of this program and of its settings.
    pub fn new(role: &'static str, url: String, data: PathBuf, config: &Config) -> Self {
        let mut more = Vec::new();
        let mut tell = |name, path: std::io::Result<PathBuf>| {
            if let Some(path) = path.ok().and_then(|path| path.to_str().map(String::from)) {
                more.push((name, path));
            }
        };
        tell("CYMATIX_PROGRAM", std::env::current_exe());
        if config.source.status == "file" {
            // Not as CYMATIX_CONFIG: a full path there also allows plugins
            // that nobody signed.
            let path = std::path::absolute(&config.source.path);
            tell("CYMATIX_PLUGIN_SETTINGS", path);
        }
        Self {
            role,
            url,
            data,
            more,
        }
    }
}

/// Why there is no answer.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Problem {
    Unknown,
    NotOffered,
    NotRunning,
    BadAnswer(String),
}

impl fmt::Display for Problem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Unknown => f.write_str("unknown plugin"),
            Self::NotOffered => f.write_str("the plugin does not offer this"),
            Self::NotRunning => f.write_str("the plugin does not run"),
            Self::BadAnswer(why) => write!(f, "the plugin gave no good answer: {why}"),
        }
    }
}

impl std::error::Error for Problem {}

/// All plugins that run for this program.
pub struct Host {
    belongs: Arc<Belongs>,
    /// All that may run, also those that offer nothing for this role.
    plugins: Vec<Plugin>,
    runners: Vec<Arc<Runner>>,
    threads: Mutex<Vec<(String, JoinHandle<()>)>>,
}

/// One plugin and its process.
struct Runner {
    plugin: Plugin,
    belongs: Arc<Belongs>,
    http: Client,
    now: Mutex<Now>,
    changed: Condvar,
}

#[derive(Default)]
struct Now {
    running: Option<Running>,
    restarts: u64,
    next_start: Option<Instant>,
    problem: Option<String>,
    is_ending: bool,
}

struct Running {
    pid: u32,
    port: u16,
    token: String,
}

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Host {
    /// Starts those that offer something for this role, and goes on without
    /// waiting for them.
    pub fn start(found: Vec<Found>, belongs: Belongs) -> Self {
        let belongs = Arc::new(belongs);
        let plugins: Vec<Plugin> = found
            .into_iter()
            .filter_map(|one| one.plugin.ok())
            .collect();
        let http = Client::builder()
            .timeout(ANSWER_WITHIN)
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            // Plugins run on this computer. Not every system has certificates.
            .tls_certs_only([])
            .build()
            .expect("a client without settings of its own");
        let is_ours = |plugin: &&Plugin| {
            let mut parts = plugin.manifest.provides.iter();
            parts.any(|part| part.role() == Some(belongs.role))
        };
        let runners = plugins.iter().filter(is_ours).map(|plugin| {
            Arc::new(Runner {
                plugin: plugin.clone(),
                belongs: belongs.clone(),
                http: http.clone(),
                now: Mutex::default(),
                changed: Condvar::new(),
            })
        });
        let runners: Vec<Arc<Runner>> = runners.collect();
        let mut threads = Vec::new();
        for runner in &runners {
            let (this, name) = (runner.clone(), &runner.plugin.manifest.name);
            let thread = std::thread::Builder::new().name(format!("plugin {name}"));
            match thread.spawn(move || this.run()) {
                Ok(thread) => threads.push((name.clone(), thread)),
                Err(e) => log::error!("plugin {name} cannot be started: {e}"),
            }
        }
        Self {
            belongs,
            plugins,
            runners,
            threads: Mutex::new(threads),
        }
    }

    fn runner(&self, name: &str) -> Option<&Arc<Runner>> {
        self.runners
            .iter()
            .find(|one| one.plugin.manifest.name == name)
    }

    /// Asks a plugin. The answer is an object.
    pub fn call(&self, name: &str, part: Part, question: &Value) -> Result<Value, Problem> {
        self.call_for(name, part, question, LONGEST_ANSWER)
    }

    /// The same for an answer that can be this long, in bytes.
    pub fn call_for(
        &self,
        name: &str,
        part: Part,
        question: &Value,
        limit: usize,
    ) -> Result<Value, Problem> {
        self.runner(name)
            .ok_or(Problem::Unknown)?
            .call(part, question, limit)
    }

    /// Waits until all run, and names those that do not.
    pub fn wait_until_ready(&self, patience: Duration) -> Vec<&str> {
        let until = Instant::now() + patience;
        loop {
            let runners = self.runners.iter();
            let waits: Vec<&str> = runners
                .filter(|one| held(&one.now).running.is_none())
                .map(|one| one.name())
                .collect();
            if waits.is_empty() || Instant::now() > until {
                return waits;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    /// The plugins that offer this part and are run for it.
    pub fn with(&self, part: Part) -> Vec<&str> {
        let offers = self.runners.iter().map(|one| &one.plugin.manifest);
        let offers = offers.filter(|manifest| manifest.provides.contains(&part));
        offers.map(|manifest| manifest.name.as_str()).collect()
    }

    /// Those that run or should.
    pub fn status(&self) -> Vec<Value> {
        self.runners.iter().map(|one| one.status()).collect()
    }

    /// The program of a plugin that offers a command, with the words that
    /// follow its name.
    pub fn command(&self, name: &str, words: &[String]) -> Option<Command> {
        let mut plugins = self.plugins.iter();
        let plugin = plugins.find(|plugin| plugin.manifest.name == name)?;
        command(plugin, &self.belongs, words)
    }

    /// Ends all and waits for it.
    pub fn stop(&self) {
        for runner in &self.runners {
            held(&runner.now).is_ending = true;
            runner.changed.notify_all();
        }
        for (_, thread) in held(&self.threads).drain(..) {
            let _ = thread.join();
        }
    }

    /// Ends one for good, so that its files can be replaced, and waits for it.
    pub fn end(&self, name: &str) {
        let Some(runner) = self.runner(name) else {
            return;
        };
        held(&runner.now).is_ending = true;
        runner.changed.notify_all();
        let thread = {
            let mut threads = held(&self.threads);
            let at = threads.iter().position(|(other, _)| other == name);
            at.map(|at| threads.swap_remove(at).1)
        };
        if let Some(thread) = thread {
            let _ = thread.join();
        }
    }
}

impl Drop for Host {
    fn drop(&mut self) {
        self.stop();
    }
}

/// The program of a plugin as a command in the terminal of the user.
pub fn command(plugin: &Plugin, belongs: &Belongs, words: &[String]) -> Option<Command> {
    if !plugin.manifest.provides.contains(&Part::Command) {
        return None;
    }
    if let Err(e) = plugin.is_unchanged() {
        log::error!("plugin {} is not started: {e}", plugin.manifest.name);
        return None;
    }
    let mut command = Command::new(&plugin.program);
    command.args(words);
    prepare(&mut command, plugin, belongs, "command");
    Some(command)
}

/// Passwords and keys that Cymatix reads itself. No plugin gets them, whatever
/// it is called.
const OURS: [&str; 7] = [
    "CYMATIX_BENCH_SPAWN_TOKEN",
    "CYMATIX_ADMIN_TOKEN",
    "CYMATIX_API_TOKEN",
    "CYMATIX_MCP_HTTP_TOKEN",
    "CYMATIX_LAUNCHER_TOKEN",
    "CYMATIX_PLUGIN_TOKEN",
    "CYMATIX_MCP_TOKEN",
];

/// The environment of a plugin: what the contract names, its own variables,
/// and none of the passwords of Cymatix.
fn prepare(command: &mut Command, plugin: &Plugin, belongs: &Belongs, role: &str) {
    let secret = ["TOKEN", "KEY", "SECRET", "PASSWORD"];
    let own = plugin.manifest.name.to_uppercase().replace('-', "_");
    let own = format!("CYMATIX_{own}_");
    for (name, _) in std::env::vars_os() {
        let shown = name.to_string_lossy().to_uppercase();
        let is_secret = shown.starts_with("CYMATIX_") && secret.iter().any(|w| shown.contains(w));
        let is_its_own = shown.starts_with(&own) && !OURS.contains(&shown.as_str());
        if is_secret && !is_its_own {
            log::info!("plugin {} is not given {shown}", plugin.manifest.name);
            command.env_remove(&name);
        }
    }
    command.envs(belongs.more.iter().map(|(name, value)| (name, value)));
    let data = belongs.data.join(&plugin.manifest.name);
    if let Err(e) = std::fs::create_dir_all(&data) {
        log::warn!("{} cannot be made: {e}", data.display());
    }
    command
        .env("CYMATIX_PLUGIN_ROLE", role)
        .env("CYMATIX_PLUGIN_DATA", data)
        .env("CYMATIX_URL", &belongs.url);
}

impl Runner {
    fn name(&self) -> &str {
        &self.plugin.manifest.name
    }

    /// Until the host ends.
    fn run(&self) {
        let mut failures = 0;
        loop {
            let began = Instant::now();
            let problem = self.run_once();
            let mut now = held(&self.now);
            now.running = None;
            if now.is_ending {
                return;
            }
            if began.elapsed() >= HEALTHY_AFTER {
                failures = 0;
            }
            let pause = Duration::from_secs(PAUSES[failures.min(PAUSES.len() - 1)]);
            failures += 1;
            log::warn!(
                "plugin {} is started again in {pause:?}: {problem}",
                self.name()
            );
            now.problem = Some(problem);
            now.next_start = Some(Instant::now() + pause);
            let wait = self
                .changed
                .wait_timeout_while(now, pause, |now| !now.is_ending);
            let mut now = wait.unwrap_or_else(PoisonError::into_inner).0;
            if now.is_ending {
                return;
            }
            now.next_start = None;
            now.restarts += 1;
        }
    }

    /// Whether the host ends, after a moment.
    fn is_ending_soon(&self) -> bool {
        let now = held(&self.now);
        let wait = self
            .changed
            .wait_timeout_while(now, LOOK_EVERY, |now| !now.is_ending);
        wait.unwrap_or_else(PoisonError::into_inner).0.is_ending
    }

    /// Starts the program and waits for its end. Says why it ended.
    fn run_once(&self) -> String {
        // It may have been changed since it was found.
        if let Err(e) = self.plugin.is_unchanged() {
            return e.to_string();
        }
        let token = match token() {
            Ok(token) => token,
            Err(e) => return format!("no token: {e}"),
        };
        let mut command = Command::new(&self.plugin.program);
        prepare(&mut command, &self.plugin, &self.belongs, self.belongs.role);
        command
            .env("CYMATIX_PLUGIN_TOKEN", &token)
            .current_dir(self.belongs.data.join(self.name()))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        apart(&mut command);
        let mut child = match command.spawn() {
            Ok(child) => child,
            Err(e) => return format!("it cannot be started: {e}"),
        };
        let ready = self.listen(&mut child);
        let began = Instant::now();
        let mut is_ready = false;
        loop {
            match child.try_wait() {
                Ok(None) => {}
                Ok(Some(status)) => return format!("it ended ({status})"),
                Err(e) => return format!("it is lost: {e}"),
            }
            if !is_ready {
                match ready.try_recv() {
                    Ok(Some(port)) => {
                        is_ready = true;
                        log::info!("plugin {} runs (pid {})", self.name(), child.id());
                        let mut now = held(&self.now);
                        now.problem = None;
                        now.running = Some(Running {
                            pid: child.id(),
                            port,
                            token: token.clone(),
                        });
                    }
                    Ok(None) => {
                        end(&mut child);
                        return "its READY line makes no sense".into();
                    }
                    Err(_) if began.elapsed() > READY_WITHIN => {
                        end(&mut child);
                        return format!("it was not ready within {READY_WITHIN:?}");
                    }
                    Err(_) => {}
                }
            }
            if self.is_ending_soon() {
                held(&self.now).running = None;
                end(&mut child);
                return "Cymatix ends".into();
            }
        }
    }

    /// Reads all it prints for as long as it runs: a full pipe would stop it.
    /// Hands over the port once it says so.
    fn listen(&self, child: &mut Child) -> Receiver<Option<u16>> {
        let (send, ready) = mpsc::channel();
        let name = self.name().to_string();
        if let Some(errors) = child.stderr.take() {
            let name = name.clone();
            std::thread::spawn(move || lines(errors, |line| log::info!("plugin {name}: {line}")));
        }
        if let Some(out) = child.stdout.take() {
            std::thread::spawn(move || {
                lines(out, |line| {
                    if let Some(said) = line.strip_prefix(READY) {
                        let said = serde_json::from_str::<Value>(said).unwrap_or_default();
                        let port = said["port"].as_u64().and_then(|port| port.try_into().ok());
                        let _ = send.send(port.filter(|port| *port > 0));
                    }
                });
            });
        }
        ready
    }

    fn call(&self, part: Part, question: &Value, limit: usize) -> Result<Value, Problem> {
        if !self.plugin.manifest.provides.contains(&part) {
            return Err(Problem::NotOffered);
        }
        let (url, token) = {
            let now = held(&self.now);
            let running = now.running.as_ref().ok_or(Problem::NotRunning)?;
            let url = format!("http://127.0.0.1:{}/v1/{}", running.port, part.name());
            (url, running.token.clone())
        };
        let bad = |why: String| Problem::BadAnswer(why);
        // The address holds nothing secret, but it is of no use to a reader.
        let failed = |e: reqwest::Error| bad(e.without_url().to_string());
        let until = Instant::now() + ANSWER_WITHIN;
        let request = self.http.post(url).bearer_auth(token);
        let request = request.header("Content-Type", "application/json");
        let mut reply = request.body(question.to_string()).send().map_err(failed)?;
        if reply.status() != 200 {
            return Err(bad(format!("status {}", reply.status().as_u16())));
        }
        let mut answer = Vec::new();
        let mut part = [0; 16 * 1024];
        loop {
            match reply.read(&mut part) {
                Ok(0) => break,
                Ok(n) => answer.extend_from_slice(&part[..n]),
                Err(e) => return Err(bad(e.to_string())),
            }
            if answer.len() > limit {
                return Err(bad(format!("it is longer than {limit} bytes")));
            }
            // One that sends a little now and then would never be too slow.
            if Instant::now() > until {
                return Err(bad("it took too long".into()));
            }
        }
        match serde_json::from_slice(&answer) {
            Ok(answer @ Value::Object(_)) => Ok(answer),
            _ => Err(bad("it is no JSON object".into())),
        }
    }

    fn status(&self) -> Value {
        let now = held(&self.now);
        let next = now
            .next_start
            .map(|at| at.saturating_duration_since(Instant::now()));
        json!({
            "plugin": self.name(),
            "running": now.running.is_some(),
            "pid": now.running.as_ref().map(|running| running.pid),
            "restarts": now.restarts,
            "next_restart_in_s": next.map(|next| next.as_secs_f64()),
            "problem": now.problem,
        })
    }
}

/// A new secret.
fn token() -> Result<String, getrandom::Error> {
    let mut bytes = [0; 32];
    getrandom::fill(&mut bytes)?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// Without a window, and not ended by a Ctrl+C that is meant for Cymatix.
fn apart(command: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
}

/// Closes its standard input, which asks it to end, and ends it if it stays.
fn end(child: &mut Child) {
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.flush();
    }
    let until = Instant::now() + END_WITHIN;
    while Instant::now() < until {
        if !matches!(child.try_wait(), Ok(None)) {
            return;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let _ = child.kill();
    let _ = child.wait();
}

/// Calls `with` for each line, of which only the beginning is kept.
fn lines(mut from: impl Read, mut with: impl FnMut(&str)) {
    let (mut line, mut part) = (Vec::new(), [0; 8192]);
    while let Ok(n) = from.read(&mut part) {
        if n == 0 {
            break;
        }
        for byte in &part[..n] {
            match byte {
                b'\n' => {
                    with(String::from_utf8_lossy(&line).trim_end());
                    line.clear();
                }
                byte if line.len() < LONGEST_LINE => line.push(*byte),
                _ => {}
            }
        }
    }
    if !line.is_empty() {
        with(String::from_utf8_lossy(&line).trim_end());
    }
}
