//! `cymatix-rs launcher` as the desktop app starts it, in a made-up home.

use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use cymatix::launcher::processes::{command_line, end, find};
use reqwest::blocking::{Client, RequestBuilder};
use serde_json::{json, Value};

const PROGRAM: &str = env!("CARGO_BIN_EXE_cymatix-rs");
const TOKEN: &str = "s3cret";

/// A launcher with a project and a home folder of its own. Whatever it leaves
/// running is ended with it.
struct Launcher {
    process: Child,
    url: String,
    folder: PathBuf,
    port: u16,
}

/// Below those the system gives to connections, which another test could get.
fn free_port() -> u16 {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let first = 20_000 + std::process::id() as usize * 40 % 12_000;
    loop {
        let port = (first + NEXT.fetch_add(1, Ordering::Relaxed)) as u16;
        if std::net::TcpStream::connect(("127.0.0.1", port)).is_err() {
            return port;
        }
    }
}

fn folder() -> PathBuf {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let n = NEXT.fetch_add(1, Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!("cymatix-web-{}-{n}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("home")).unwrap();
    std::fs::write(dir.join("cymatix.toml"), "[trace]\nenabled = false\n").unwrap();
    dir
}

fn command(folder: &Path, args: &[&str]) -> Command {
    let mut command = Command::new(PROGRAM);
    command.arg("launcher").args(args).current_dir(folder);
    for (name, _) in std::env::vars().filter(|(name, _)| name.starts_with("CYMATIX_")) {
        command.env_remove(name);
    }
    for name in ["HOME", "USERPROFILE", "APPDATA"] {
        command.env(name, folder.join("home"));
    }
    command.stdin(Stdio::null());
    command
}

impl Launcher {
    fn start(more: &[&str], env: &[(&str, String)]) -> Self {
        let (folder, port) = (folder(), free_port());
        let port_text = port.to_string();
        let args = ["--headless", "--port", "0", "--cymatix-port", &port_text];
        let mut process = command(&folder, &[&args, more].concat())
            .env("CYMATIX_LAUNCHER_TOKEN", TOKEN)
            .envs(env.iter().map(|(name, value)| (name, value)))
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let mut line = String::new();
        let mut out = BufReader::new(process.stdout.take().unwrap());
        out.read_line(&mut line).unwrap();
        let ready = line.strip_prefix("CYMATIX_LAUNCHER_READY ").expect(&line);
        let ready: Value = serde_json::from_str(ready).unwrap();
        assert_eq!(ready["pid"], process.id());
        assert_eq!(ready["host"], "127.0.0.1");
        Self {
            url: format!("http://127.0.0.1:{}", ready["port"]),
            process,
            folder,
            port,
        }
    }

    fn request(&self, method: &str, path: &str) -> RequestBuilder {
        let http = Client::builder().no_proxy().build().unwrap();
        http.request(method.parse().unwrap(), format!("{}{path}", self.url))
    }

    fn ask(&self, method: &str, path: &str, body: Value) -> (u16, Value) {
        let request = self.request(method, path).bearer_auth(TOKEN);
        let reply = request.body(body.to_string()).send().unwrap();
        let status = reply.status().as_u16();
        (
            status,
            serde_json::from_slice(&reply.bytes().unwrap()).unwrap(),
        )
    }

    fn state(&self) -> Value {
        self.ask("GET", "/api/state", Value::Null).1
    }

    fn servers(&self) -> Vec<u32> {
        let port = self.port.to_string();
        let is_mine = |line: &[String]| {
            line.get(1).is_some_and(|word| word == "serve") && line.contains(&port)
        };
        find(is_mine).into_iter().map(|(pid, _)| pid).collect()
    }

    fn until(&self, what: &str, is_so: impl Fn(&Value) -> bool) {
        let started = Instant::now();
        while !is_so(&self.state()) {
            assert!(
                started.elapsed() < Duration::from_secs(20),
                "{what}: {:#}",
                self.state()
            );
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    fn has_ended(&mut self) -> bool {
        let started = Instant::now();
        while started.elapsed() < Duration::from_secs(20) {
            if self.process.try_wait().unwrap().is_some() {
                return true;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        false
    }
}

impl Drop for Launcher {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
        self.servers().into_iter().for_each(end);
        let _ = std::fs::remove_dir_all(&self.folder);
    }
}

fn path_of(state: &Value) -> String {
    let path = state["database"]["live"]["path"].as_str();
    path.unwrap_or_default().replace('\\', "/")
}

#[test]
fn only_this_computer_and_only_with_the_token() {
    let it = Launcher::start(&["--no-autostart"], &[]);
    let status = |request: RequestBuilder| request.send().unwrap().status().as_u16();
    for path in [
        "/",
        "/api/state",
        "/static/launcher.js",
        "/api/plugins",
        "/nowhere",
    ] {
        assert_eq!(status(it.request("GET", path)), 401, "{path}");
        assert_eq!(status(it.request("GET", path).bearer_auth("other")), 401);
    }
    let cookie = format!("x=y; cymatix_launcher_token={TOKEN}");
    assert_eq!(status(it.request("GET", "/").header("Cookie", cookie)), 200);

    let known = |method: &str, path: &str| it.request(method, path).bearer_auth(TOKEN);
    let port = it.url.rsplit_once(':').unwrap().1;
    for host in ["localhost", "[::1]", "127.0.0.1"] {
        let host = format!("{host}:{port}");
        assert_eq!(status(known("GET", "/api/lanes").header("Host", host)), 200);
    }
    // A name of another site that leads here, and a page of another site.
    let evil = known("GET", "/").header("Host", "evil.example");
    assert_eq!(status(evil), 403);
    let press = |origin: &str| {
        let request = known("POST", "/api/control/stop");
        status(request.header("Origin", origin))
    };
    assert_eq!(press("http://evil.example"), 403);
    assert_eq!(press("null"), 403);
    assert_eq!(
        press(&it.url),
        409,
        "nothing runs, but the request is let in"
    );
    let plugin = "/api/plugins/x/actions/y";
    assert_eq!(status(known("POST", plugin)), 403);
    assert_eq!(
        status(known("POST", plugin).header("X-Cymatix-Action", "1")),
        404
    );
}

#[test]
fn the_end_of_the_app_is_the_end_of_its_servers() {
    let mut it = Launcher::start(&[], &[]);
    let servers = it.servers();
    assert_eq!(servers.len(), 1);
    #[cfg(target_os = "linux")]
    {
        let env = std::fs::read(format!("/proc/{}/environ", servers[0])).unwrap();
        assert!(!String::from_utf8_lossy(&env).contains(TOKEN));
    }
    let (status, done) = it.ask("POST", "/api/shutdown", Value::Null);
    assert_eq!((status, &done["stopped"]), (200, &json!(["stable"])));
    assert!(it.has_ended());
    assert!(command_line(servers[0]).is_none());
}

#[test]
fn a_killed_app_takes_the_launcher_with_it() {
    // Anything that runs for a while stands in for the app.
    let app_folder = folder();
    let mut app = Command::new(PROGRAM)
        .args(["mcp", "serve"])
        .env("HOME", &app_folder)
        .env("USERPROFILE", &app_folder)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let parent = ("CYMATIX_DESKTOP_PARENT_PID", app.id().to_string());
    let mut it = Launcher::start(&[], &[parent]);
    assert_eq!(it.servers().len(), 1);
    std::thread::sleep(Duration::from_secs(1));
    assert!(it.process.try_wait().unwrap().is_none());
    app.kill().unwrap();
    app.wait().unwrap();
    assert!(it.has_ended());
    assert!(it.servers().is_empty());
    let _ = std::fs::remove_dir_all(app_folder);
}

#[test]
fn stores_are_made_chosen_and_frozen() {
    let it = Launcher::start(&[], &[]);
    let main = "genomes/main/genome.db";
    it.until("the first store", |state| path_of(state).ends_with(main));
    let server = it.servers();

    let new = it.folder.join("genomes/new/one.db");
    let (status, _) = it.ask("POST", "/api/genome/create", json!({"path": new}));
    assert_eq!(status, 202);
    it.until("the new store", |state| {
        path_of(state).ends_with("new/one.db")
    });
    assert_ne!(it.servers(), server);
    let choice = it
        .folder
        .join("home/.cymatix/launcher/selected_genome.json");
    let choice: Value = serde_json::from_slice(&std::fs::read(choice).unwrap()).unwrap();
    assert!(choice["genome_path"].as_str().unwrap().ends_with("one.db"));

    // A store that is used is served anew with its settings.
    let freeze = json!({"path": new, "frozen": true});
    let (status, done) = it.ask("POST", "/api/genome/settings", freeze);
    assert_eq!((status, &done["restarting"]), (202, &json!(true)));
    let add = || {
        let http = Client::builder().no_proxy().build().unwrap();
        let request = http.post(format!("http://127.0.0.1:{}/ingest", it.port));
        let request = request.header("Content-Type", "application/json");
        let sent = request
            .body(json!({"content": "some text"}).to_string())
            .send();
        sent.map_or(0, |reply| reply.status().as_u16())
    };
    let started = Instant::now();
    while add() != 409 {
        assert!(
            started.elapsed() < Duration::from_secs(20),
            "it still takes documents"
        );
        std::thread::sleep(Duration::from_millis(100));
    }
    // One that is not used needs no new server.
    let first = it.folder.join(main);
    let (status, _) = it.ask(
        "POST",
        "/api/genome/settings",
        json!({"path": first, "frozen": true}),
    );
    assert_eq!(status, 200);
    let (status, _) = it.ask("POST", "/api/genome/select", json!({"path": "nowhere.db"}));
    assert_eq!(status, 404);
}

#[test]
fn what_it_cannot_do_is_said_at_once() {
    let folder = folder();
    let taken = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = taken.local_addr().unwrap().port().to_string();
    for (args, code, word) in [
        (
            vec!["--headless", "--host", "0.0.0.0", "--port", "0"],
            1,
            "only for this computer",
        ),
        (vec!["--headless", "--port", &port], 1, "cannot listen"),
        (vec!["--tray"], 2, "desktop app"),
        (vec!["--native"], 2, "desktop app"),
    ] {
        let mut child = command(&folder, &args)
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let mut said = String::new();
        child
            .stderr
            .take()
            .unwrap()
            .read_to_string(&mut said)
            .unwrap();
        assert_eq!(child.wait().unwrap().code(), Some(code), "{args:?}: {said}");
        assert!(said.contains(word), "{args:?}: {said}");
    }
    let _ = std::fs::remove_dir_all(folder);
}
