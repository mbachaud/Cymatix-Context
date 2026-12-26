//! Lanes, and the launcher's hold on real servers: this program, on free
//! ports, with stores and state files of its own.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use cymatix::launcher::lanes::{self, Setting};
use cymatix::launcher::processes::{command_line, end};
use cymatix::launcher::state::State;
use cymatix::launcher::supervisor::{Failure, Spec, Supervisor, Version};
use cymatix_core::config::{Config, Lane};
use rusqlite::Connection;
use serde_json::Value;

const PROGRAM: &str = env!("CARGO_BIN_EXE_cymatix-rs");

/// A folder of its own. Servers that a failed test left are ended with it.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("cymatix-lanes-{}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("cymatix.toml"), "[trace]\nenabled = false\n").unwrap();
        Self(dir.canonicalize().unwrap())
    }

    fn spec(&self, port: u16) -> Spec {
        let plain = |path: PathBuf| {
            let path = path.to_string_lossy().into_owned();
            path.strip_prefix(r"\\?\").unwrap_or(&path).to_string()
        };
        let line = [
            PROGRAM.to_string(),
            "serve".into(),
            "--config".into(),
            plain(self.0.join("cymatix.toml")),
            "--store".into(),
            plain(self.0.join("store/genome.db")),
            "--host".into(),
            "127.0.0.1".into(),
            "--port".into(),
            port.to_string(),
        ];
        Spec {
            command: line.into(),
            env: vec![("CYMATIX_LANE".into(), "tested".into())],
            folder: None,
            host: "127.0.0.1".into(),
            port,
            state: self.0.join("state/state.json"),
            log: self.0.join("state/cymatix.log"),
            version: Some(Version::this()),
        }
    }

    fn state(&self) -> Value {
        let text = std::fs::read(self.0.join("state/state.json")).unwrap();
        serde_json::from_slice(&text).unwrap()
    }

    fn log(&self) -> String {
        std::fs::read_to_string(self.0.join("state/cymatix.log")).unwrap_or_default()
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        if let Some(left) = State::open(&self.0.join("state/state.json")).tracked() {
            let is_mine =
                |line: &Vec<String>| line.iter().any(|part| part.contains("cymatix-lanes-"));
            if command_line(left.pid).is_some_and(|line| is_mine(&line)) {
                end(left.pid);
            }
        }
        for _ in 0..20 {
            if std::fs::remove_dir_all(&self.0).is_ok() {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }
}

/// Below those the system gives to connections, which another test could get.
fn free_port() -> u16 {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let first = 20_000 + std::process::id() as usize * 40 % 12_000;
    loop {
        let port = (first + NEXT.fetch_add(1, Ordering::Relaxed)) as u16;
        // Not by listening: a program that is started just then would keep that
        // socket open for a moment.
        if TcpStream::connect(("127.0.0.1", port)).is_err() {
            return port;
        }
    }
}

fn health(port: u16) -> Option<Value> {
    let mut stream = TcpStream::connect(("127.0.0.1", port)).ok()?;
    let request = "GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n";
    stream.write_all(request.as_bytes()).ok()?;
    let mut reply = String::new();
    stream.read_to_string(&mut reply).ok()?;
    serde_json::from_str(reply.split_once("\r\n\r\n")?.1).ok()
}

/// A server somebody started by hand.
struct Stranger(Child);

impl Drop for Stranger {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn by_hand(spec: &Spec) -> Stranger {
    let mut command = Command::new(&spec.command[0]);
    command
        .args(&spec.command[1..])
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let started = Stranger(command.spawn().unwrap());
    let until = Instant::now() + Duration::from_secs(30);
    while health(spec.port).is_none() {
        assert!(Instant::now() < until, "it does not answer");
        std::thread::sleep(Duration::from_millis(50));
    }
    started
}

// -- Lanes -------------------------------------------------------------------

/// Windows takes two seconds to say that nobody listens on a port.
#[test]
fn a_server_is_not_kept_waiting_for_an_answer_that_cannot_come() {
    let folder = Folder::new();
    let one = Supervisor::new(folder.spec(free_port()));
    let since = Instant::now();
    assert!(one.adopt().is_none(), "nobody is there");
    assert!(
        since.elapsed() < Duration::from_secs(1),
        "{:?}",
        since.elapsed()
    );
}

#[test]
fn lanes_are_judged_as_python_judges_them() {
    let rows: Vec<Value> = serde_json::from_str(include_str!("data/lane_vectors.json")).unwrap();
    let folder = Folder::new();
    let base = lanes::resolved(".", &folder.0);
    let here = base.to_string_lossy().into_owned();
    let shown = |text: &str| {
        let mut parts = text.split(here.as_str()).map(String::from);
        let mut out = parts.next().unwrap_or_default();
        for part in parts {
            let end = part.find(' ').unwrap_or(part.len());
            out += &format!("BASE{}{}", part[..end].replace('\\', "/"), &part[end..]);
        }
        out
    };
    assert!(rows.len() > 30);
    for row in rows {
        let lanes: Vec<Lane> = row["lanes"].as_array().unwrap().iter().map(lane).collect();
        let found = lanes::validate(&lanes, &base).map_err(|e| shown(&e));
        assert_eq!(
            found.err().as_deref(),
            row["error"].as_str(),
            "{}",
            row["lanes"]
        );
        if row["error"].is_null() {
            let last = lanes.last().unwrap();
            let env = lanes::environment(last, &base, None);
            for (name, value) in env.iter().filter(|(name, _)| name != "PYTHONPATH") {
                assert_eq!(row["env"][name], shown(value), "{name}");
            }
            if let Some(line) = row["command"].as_array() {
                let found = lanes::command(last, "127.0.0.1", &base, Path::new(PROGRAM));
                let found: Vec<String> = found.iter().map(|part| shown(part)).collect();
                assert_eq!(Value::from(found), Value::from(line.clone()));
            }
        }
    }
}

fn lane(from: &Value) -> Lane {
    let text = |name: &str| from[name].as_str().unwrap().to_string();
    Lane {
        name: text("name"),
        port: from["port"].as_i64().unwrap(),
        genome_path: text("genome_path"),
        role: text("role"),
        python_executable: text("python_executable"),
        engine_path: text("engine_path"),
        program: text("program"),
        config_path: text("config_path"),
        autostart: from["autostart"].as_bool().unwrap(),
        genome_source: text("genome_source"),
    }
}

#[test]
fn each_lane_starts_what_it_names() {
    let folder = Folder::new();
    let text = "[[lanes]]\nname = 'tree'\nport = 1\ngenome_path = 'a/x.db'\nengine_path = 'wt'\n\
                [[lanes]]\nname = 'plain'\nport = 2\ngenome_path = 'b/x.db'\n\
                genome_source = 'snapshot:stable'\n";
    let (config, _) = Config::parse(Some(text), &|_| None).unwrap();
    let state = folder.0.join("state");
    let setting = Setting {
        host: "127.0.0.1",
        base: &folder.0,
        program: Path::new(PROGRAM),
        state: &state,
        python_path: Some("before"),
    };
    let plans = lanes::plan(&cymatix_core::lanes::resolve(&config), &setting).unwrap();
    let [stable, tree, plain] = &plans[..] else {
        panic!("three lanes");
    };
    assert_eq!(stable.spec.command[..2], [PROGRAM, "serve"]);
    assert_eq!(stable.spec.state, state.join("state.json"));
    assert!(stable.spec.version.is_some() && stable.snapshot.is_none());

    assert_eq!(
        tree.spec.command[1..4],
        ["-m", "uvicorn", "cymatix_context._asgi:app"]
    );
    assert!(tree.spec.version.is_none());
    assert_eq!(tree.spec.folder, Some(lanes::resolved("wt", &folder.0)));
    let path = tree.spec.env.iter().find(|(name, _)| name == "PYTHONPATH");
    assert!(path.unwrap().1.ends_with("before"));

    assert_eq!(plain.spec.command[..2], [PROGRAM, "serve"]);
    assert_eq!(plain.spec.log, state.join("cymatix-plain.log"));
    assert!(plain.snapshot.is_some());
}

#[test]
fn a_lane_can_serve_a_copy_of_a_store_in_use() {
    let folder = Folder::new();
    let (from, to) = (folder.0.join("a.db"), folder.0.join("new/b.db"));
    let live = Connection::open(&from).unwrap();
    live.pragma_update(None, "journal_mode", "WAL").unwrap();
    live.execute_batch("CREATE TABLE t (x); INSERT INTO t VALUES (1)")
        .unwrap();
    let count = |path: &Path| -> i64 {
        let conn = Connection::open(path).unwrap();
        conn.query_row("SELECT COUNT(*) FROM t", [], |row| row.get(0))
            .unwrap()
    };
    let copied = lanes::copy_store(&from, &to).unwrap();
    assert_eq!((count(&to), copied.bytes > 0), (1, true));

    live.execute_batch("INSERT INTO t VALUES (2)").unwrap();
    std::fs::write(folder.0.join("new/b.db-wal"), "of the old copy").unwrap();
    lanes::copy_store(&from, &to).unwrap();
    assert_eq!(count(&to), 2);

    assert!(lanes::copy_store(&folder.0.join("nowhere.db"), &to).is_err());
    assert!(lanes::copy_store(&to, &to).is_err());
    assert_eq!(count(&to), 2);
}

// -- Servers -----------------------------------------------------------------

#[test]
fn a_server_is_started_restarted_and_stopped() {
    let (folder, port) = (Folder::new(), free_port());
    let server = Supervisor::new(folder.spec(port));
    assert_eq!(server.stop("test"), Err(Failure::NotRunning));
    assert!(server.last_error().is_none());

    let started = server.start().unwrap();
    assert!(!started.is_adopted && !started.is_pending && server.owns_it());
    assert_eq!(server.pid(), Some(started.pid));
    assert_eq!(health(port).unwrap()["status"], "ok");
    assert_eq!(server.start(), Err(Failure::AlreadyRunning(started.pid)));
    let state = folder.state();
    assert_eq!(state["cymatix_pid"], started.pid);
    assert_eq!(state["cymatix_port"], port);
    assert_eq!(state["cymatix_command"][1], "serve");
    assert_eq!(state["headroom_port"], 8787);
    assert!(server.uptime_s().unwrap() < 60.0);

    let again = server.restart("a reason").unwrap();
    assert_ne!(again.pid, started.pid);
    assert!(command_line(started.pid).is_none());
    assert_eq!(folder.state()["last_restart_reason"], "a reason");

    server.stop("test").unwrap();
    assert!(health(port).is_none() && server.pid().is_none() && !server.owns_it());
    assert!(command_line(again.pid).is_none());
    assert_eq!(folder.state()["cymatix_pid"], Value::Null);
}

#[test]
fn a_server_that_ends_at_once_says_why() {
    let (folder, port) = (Folder::new(), free_port());
    std::fs::write(folder.0.join("cymatix.toml"), "[server\n").unwrap();
    let server = Supervisor::new(folder.spec(port));
    let began = Instant::now();
    let Err(Failure::Died(said)) = server.start() else {
        panic!("it cannot run");
    };
    assert!(began.elapsed() < Duration::from_secs(10));
    assert!(said.contains("not valid TOML"), "{said}");
    assert!(folder.log().contains("not valid TOML"));
    let error = server.last_error().unwrap();
    assert_eq!(error.operation, "start");
    assert!(error.message.contains("not valid TOML") && server.pid().is_none());

    // What went wrong once is forgotten when it goes well.
    std::fs::write(folder.0.join("cymatix.toml"), "").unwrap();
    server.start().unwrap();
    assert!(server.last_error().is_none());
    server.stop("test").unwrap();
}

#[test]
fn a_port_that_somebody_else_uses_is_left_alone() {
    let folder = Folder::new();
    let taken = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = taken.local_addr().unwrap().port();
    let server = Supervisor::new(folder.spec(port));
    assert_eq!(server.start(), Err(Failure::PortTaken(port)));
    assert!(server.adopt().is_none() && server.pid().is_none());
    assert_eq!(folder.log(), "");
}

#[test]
fn a_server_from_elsewhere_is_taken_over_and_outlives_the_launcher() {
    let (folder, port) = (Folder::new(), free_port());
    let spec = folder.spec(port);
    let stranger = by_hand(&spec);
    for how in ["start", "adopt"] {
        let server = Supervisor::new(spec.clone());
        let found = match how {
            "start" => server.start().ok(),
            _ => server.adopt(),
        };
        let found = found.expect(how);
        assert!(found.is_adopted && !server.owns_it());
        assert_eq!(found.pid, stranger.0.id());
        assert!(!server.stop_if_mine("the launcher ends"));
        assert!(health(port).is_some());
        let _ = std::fs::remove_file(&spec.state);
    }
    // But who asks for it can stop it.
    let server = Supervisor::new(spec);
    server.adopt().unwrap();
    server.stop("test").unwrap();
    assert!(health(port).is_none());
}

#[test]
fn a_killed_launcher_leaves_its_server_to_the_next_one() {
    let (folder, port) = (Folder::new(), free_port());
    let first = Supervisor::new(folder.spec(port));
    let pid = first.start().unwrap().pid;
    // As when it is killed: nothing is tidied up.
    std::mem::forget(first);

    let next = Supervisor::new(folder.spec(port));
    let found = next.adopt().unwrap();
    assert_eq!((found.pid, next.owns_it()), (pid, false));
    assert!(next.version_note().is_none());
    next.stop("test").unwrap();
    assert!(health(port).is_none());
}

#[test]
fn a_number_that_another_process_has_by_now_is_not_the_server() {
    let (folder, port) = (Folder::new(), free_port());
    let spec = folder.spec(port);
    let mine = std::process::id();
    State::open(&spec.state).track(mine, &spec.command, port, true);
    let server = Supervisor::new(spec);
    assert!(server.pid().is_none() && server.adopt().is_none());
    assert_eq!(server.stop("test"), Err(Failure::NotRunning));
    assert_eq!(folder.state()["cymatix_pid"], Value::Null);
}

#[test]
fn a_server_can_be_stopped_while_it_starts() {
    let (folder, port) = (Folder::new(), free_port());
    // It listens only after it has the store, which is in use.
    let store = folder.0.join("store/genome.db");
    std::fs::create_dir_all(store.parent().unwrap()).unwrap();
    let holder = Connection::open(&store).unwrap();
    holder
        .execute_batch("CREATE TABLE t (x); BEGIN EXCLUSIVE")
        .unwrap();
    let server = Arc::new(Supervisor::new(folder.spec(port)));
    let starting = {
        let server = server.clone();
        std::thread::spawn(move || server.start())
    };
    let until = Instant::now() + Duration::from_secs(10);
    while !server.is_pending() {
        assert!(Instant::now() < until);
        std::thread::sleep(Duration::from_millis(10));
    }
    server.stop("test").unwrap();
    assert!(matches!(starting.join().unwrap(), Err(Failure::Died(_))));
    assert!(server.pid().is_none() && !server.is_pending());
}

#[test]
fn another_version_is_started_again_if_it_is_ours_and_named_if_not() {
    let (folder, port) = (Folder::new(), free_port());
    let newer = Spec {
        version: Some(Version {
            name: "cymatix-rs".into(),
            version: "99.0.0".into(),
        }),
        ..folder.spec(port)
    };
    // From elsewhere: it goes on, and the launcher says what it is.
    let stranger = by_hand(&newer);
    let server = Supervisor::new(newer.clone());
    assert_eq!(server.adopt().unwrap().pid, stranger.0.id());
    let note = server.version_note().unwrap();
    assert!(note.contains("installed cymatix-rs 99.0.0"), "{note}");
    // Also for the launcher after that.
    let next = Supervisor::new(newer.clone());
    assert_eq!(next.adopt().unwrap().pid, stranger.0.id());
    assert!(next.version_note().is_some());
    drop(stranger);

    // One a launcher started: the new launcher starts it again.
    let first = Supervisor::new(folder.spec(port));
    let pid = first.start().unwrap().pid;
    std::mem::forget(first);
    let next = Supervisor::new(newer.clone());
    let again = next.adopt().unwrap();
    assert!(again.pid != pid && next.owns_it() && next.version_note().is_none());
    assert!(command_line(pid).is_none());
    next.stop("test").unwrap();

    // A lane with a version of its own is left alone.
    let first = Supervisor::new(folder.spec(port));
    let pid = first.start().unwrap().pid;
    std::mem::forget(first);
    let own = Supervisor::new(Spec {
        version: None,
        ..newer
    });
    assert_eq!(own.adopt().unwrap().pid, pid);
    assert!(own.version_note().is_none());
    own.stop("test").unwrap();
}

#[test]
fn a_server_is_there_from_the_moment_it_is_started() {
    // On Linux its command line is empty at first, which must not count as gone.
    let (folder, port) = (Folder::new(), free_port());
    let server = Supervisor::new(folder.spec(port));
    std::thread::scope(|scope| {
        let starting = scope.spawn(|| server.start());
        let until = Instant::now() + Duration::from_secs(10);
        while server.pid().is_none() && Instant::now() < until {}
        while !starting.is_finished() {
            assert!(server.pid().is_some());
        }
        starting.join().unwrap().unwrap();
    });
    server.stop("test").unwrap();
}
