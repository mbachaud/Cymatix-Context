//! A running server on a copy of the fixture store, asked over a socket.
#![allow(dead_code)] // each test file uses a part of this

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::thread::JoinHandle;

use cymatix_server::{Options, Server};
use serde_json::Value;

pub fn parity(name: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity");
    dir.join(name)
}

/// Stopped when dropped.
pub struct Running {
    pub address: SocketAddr,
    pub store: PathBuf,
    pub dir: PathBuf,
    stop: Option<tokio::sync::oneshot::Sender<()>>,
    thread: Option<JoinHandle<()>>,
}

pub const ENV: [(&str, &str); 3] = [
    ("CYMATIX_TEST_NOW", "1798000000"),
    ("CYMATIX_PARTY_ID", "parity-caller"),
    ("CYMATIX_STAGE_DUMP", "1"),
];

pub fn scratch() -> PathBuf {
    use std::sync::atomic::{AtomicUsize, Ordering};
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let n = NEXT.fetch_add(1, Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!("cymatix-http-{}-{n}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// Tries to open a server with these additions to the shipped `[server]`.
pub fn open(
    dir: &Path,
    host: &str,
    settings: &str,
    env: &[(&str, &str)],
) -> Result<Server, String> {
    open_as(false, dir, host, settings, env)
}

pub fn open_as(
    read_only: bool,
    dir: &Path,
    host: &str,
    settings: &str,
    env: &[(&str, &str)],
) -> Result<Server, String> {
    let store = dir.join("store.db");
    std::fs::copy(parity("store.db"), &store).unwrap();
    let config = dir.join("cymatix.toml");
    std::fs::write(&config, format!("[server]\n{settings}\n")).unwrap();
    let options = Options {
        config: Some(config),
        store: Some(store),
        host: host.into(),
        port: Some(0),
        read_only,
        plugin_data: dir.join("plugin-data"),
    };
    let env = |name: &str| {
        let found = env.iter().find(|(n, _)| *n == name);
        found.map(|(_, value)| value.to_string())
    };
    Server::open(&options, &env).map_err(|e| e.to_string())
}

pub fn start_with(settings: &str, env: &[(&str, &str)]) -> Running {
    let dir = scratch();
    let server = open(&dir, "127.0.0.1", settings, env).unwrap();
    running(server, dir)
}

pub fn running(server: Server, dir: PathBuf) -> Running {
    let address = server.address();
    let (stop, stopped) = tokio::sync::oneshot::channel();
    let thread = std::thread::spawn(move || {
        let ended = async {
            let _ = stopped.await;
        };
        server.run(ended).unwrap();
    });
    Running {
        address,
        store: dir.join("store.db"),
        stop: Some(stop),
        thread: Some(thread),
        dir,
    }
}

pub fn start_read_only() -> Running {
    let dir = scratch();
    let server = open_as(true, &dir, "127.0.0.1", "", &ENV).unwrap();
    running(server, dir)
}

pub fn start() -> Running {
    start_with("", &ENV)
}

pub struct Reply {
    pub status: u16,
    pub head: String,
    pub body: String,
}

impl Reply {
    pub fn json(&self) -> Value {
        serde_json::from_str(&self.body).unwrap_or_else(|_| panic!("not JSON: {}", self.body))
    }
}

impl Running {
    pub fn stop(&mut self) {
        if let Some(stop) = self.stop.take() {
            let _ = stop.send(());
        }
        if let Some(thread) = self.thread.take() {
            thread.join().unwrap();
        }
    }

    pub fn send(&self, line: &str, headers: &str, body: &[u8]) -> Reply {
        let mut stream = TcpStream::connect(self.address).unwrap();
        let host = if headers.contains("Host:") {
            ""
        } else {
            "Host: localhost\r\n"
        };
        let length = body.len();
        let head = format!(
            "{line} HTTP/1.1\r\n{host}{headers}Content-Length: {length}\r\nConnection: close\r\n\r\n"
        );
        stream.write_all(head.as_bytes()).unwrap();
        // A server that refuses early may close before it read everything.
        let _ = stream.write_all(body);
        let mut raw = Vec::new();
        let _ = stream.read_to_end(&mut raw);
        let text = String::from_utf8(raw).unwrap();
        let (head, body) = text.split_once("\r\n\r\n").unwrap();
        Reply {
            status: head.split(' ').nth(1).unwrap().parse().unwrap(),
            head: head.to_lowercase(),
            body: body.to_string(),
        }
    }

    pub fn post(&self, path: &str, body: &[u8]) -> Reply {
        self.send(&format!("POST {path}"), "", body)
    }

    pub fn get(&self, path: &str, headers: &str) -> Reply {
        self.send(&format!("GET {path}"), headers, b"")
    }

    /// Posts JSON and reads JSON.
    pub fn tell(&self, path: &str, body: Value) -> (u16, Value) {
        let reply = self.post(path, body.to_string().as_bytes());
        (reply.status, reply.json())
    }

    pub fn read(&self, path: &str) -> (u16, Value) {
        let reply = self.get(path, "");
        (reply.status, reply.json())
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.stop();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}
