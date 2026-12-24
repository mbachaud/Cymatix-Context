//! The running server, asked over a socket.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::thread::JoinHandle;

use cymatix_server::{Options, Server};
use serde_json::{json, Value};

fn parity(name: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity");
    dir.join(name)
}

/// A server on a copy of the fixture store, stopped when dropped.
struct Running {
    address: SocketAddr,
    store: PathBuf,
    stop: Option<tokio::sync::oneshot::Sender<()>>,
    thread: Option<JoinHandle<()>>,
    dir: PathBuf,
}

const ENV: [(&str, &str); 3] = [
    ("CYMATIX_TEST_NOW", "1798000000"),
    ("CYMATIX_PARTY_ID", "parity-caller"),
    ("CYMATIX_STAGE_DUMP", "1"),
];

fn scratch() -> PathBuf {
    use std::sync::atomic::{AtomicUsize, Ordering};
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let n = NEXT.fetch_add(1, Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!("cymatix-http-{}-{n}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// Tries to open a server with these additions to the shipped `[server]`.
fn open(dir: &Path, host: &str, settings: &str, env: &[(&str, &str)]) -> Result<Server, String> {
    open_as(false, dir, host, settings, env)
}

fn open_as(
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
        port: 0,
        read_only,
    };
    let env = |name: &str| {
        let found = env.iter().find(|(n, _)| *n == name);
        found.map(|(_, value)| value.to_string())
    };
    Server::open(&options, &env).map_err(|e| e.to_string())
}

fn start_with(settings: &str, env: &[(&str, &str)]) -> Running {
    let dir = scratch();
    let server = open(&dir, "127.0.0.1", settings, env).unwrap();
    running(server, dir)
}

fn running(server: Server, dir: PathBuf) -> Running {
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

fn start() -> Running {
    start_with("", &ENV)
}

struct Reply {
    status: u16,
    head: String,
    body: String,
}

impl Reply {
    fn json(&self) -> Value {
        serde_json::from_str(&self.body).unwrap_or_else(|_| panic!("not JSON: {}", self.body))
    }
}

impl Running {
    fn stop(&mut self) {
        if let Some(stop) = self.stop.take() {
            let _ = stop.send(());
        }
        if let Some(thread) = self.thread.take() {
            thread.join().unwrap();
        }
    }

    fn send(&self, line: &str, headers: &str, body: &[u8]) -> Reply {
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

    fn post(&self, path: &str, body: &[u8]) -> Reply {
        self.send(&format!("POST {path}"), "", body)
    }

    fn get(&self, path: &str, headers: &str) -> Reply {
        self.send(&format!("GET {path}"), headers, b"")
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.stop();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

#[test]
fn questions_are_answered() {
    let server = start();
    let query = br#"{"query": "how does the cache eviction policy work"}"#;
    let reply = server.post("/context", query);
    assert_eq!(reply.status, 200);
    let body = reply.json();
    assert_eq!(body[0]["name"], "Cymatix Genome Context");
    let id = body[0]["packet_id"].as_str().unwrap().to_lowercase();
    assert!(reply.head.contains(&format!("x-cymatix-packet-id: {id}")));
    assert!(reply.head.contains("content-type: application/json"));

    let packet = server.post("/context/packet", query).json();
    assert_eq!(packet["response_mode"], "packet");
}

#[test]
fn refused_requests_say_why() {
    let server = start();
    for path in ["/context", "/context/packet"] {
        let empty = server.post(path, br#"{"query": ""}"#);
        assert_eq!(empty.status, 400);
        assert_eq!(empty.body, r#"{"error":"No query provided"}"#);

        // Python crashes on these and answers 500.
        for bad in [&b"{bad"[..], b"", b"\xff\xfe", b"[1]", b"\"x\"", b"null"] {
            let reply = server.post(path, bad);
            assert_eq!(reply.status, 400, "{bad:?}");
            let error = reply.json()["error"].as_str().unwrap().to_string();
            assert!(
                error.starts_with("the body must be a JSON object"),
                "{error}"
            );
        }
        // Broken JSON is told apart from JSON of another kind.
        let broken = server.post(path, b"{\"query\": \"a\" \"b\"}").body;
        assert!(broken.contains("line 1 column 15"), "{broken}");
        let marked = [b"\xef\xbb\xbf", &br#"{"query": ""}"#[..]].concat();
        assert_eq!(server.post(path, &marked).body, empty.body);
    }
    let unknown = server.get("/nope", "");
    assert_eq!(
        (unknown.status, unknown.body.as_str()),
        (404, r#"{"detail":"Not Found"}"#)
    );
    let method = server.get("/context", "");
    assert_eq!(method.status, 405);
    assert_eq!(method.body, r#"{"detail":"Method Not Allowed"}"#);
}

/// JavaScript sends this for a text that was cut in the middle of an emoji.
/// Python takes it.
#[test]
fn half_an_emoji_is_no_reason_to_refuse() {
    let server = start();
    let whole = server
        .post("/context", r#"{"query": "cache eviction"}"#.as_bytes())
        .json();
    for half in [
        r"\ud83d",
        r"\uDE00",
        r"\ud83d\ud83d",
        r"\\\ud83d",
        r"\ud83d\n",
    ] {
        let body = format!(r#"{{"query": "cache eviction {half}"}}"#);
        let reply = server.post("/context", body.as_bytes());
        assert_eq!(reply.status, 200, "{half}: {}", reply.body);
        let delivery = |v: &Value| v[0]["delivery"]["delivered_gene_ids"].clone();
        assert_eq!(delivery(&reply.json()), delivery(&whole), "{half}");
    }
    // A whole emoji and an escaped backslash stay what they are.
    let body =
        r#"{"query": "cache \ud83d\ude00 \\ud83d", "task_type": "\ud83d\ude00 \\ud83d \ud83d"}"#;
    let packet = server.post("/context/packet", body.as_bytes()).json();
    assert_eq!(packet["query"], "cache 😀 \\ud83d");
    assert_eq!(packet["task_type"], "😀 \\ud83d \u{fffd}");
}

#[test]
fn a_body_over_the_limit_is_refused() {
    let server = start_with("max_request_bytes = 200", &ENV);
    let long = json!({"query": "x".repeat(300)}).to_string();
    let reply = server.post("/context", long.as_bytes());
    assert_eq!(reply.status, 413);
    assert_eq!(reply.body, r#"{"error":"Request body too large"}"#);
    assert_eq!(
        server.post("/context", br#"{"query": "cache"}"#).status,
        200
    );

    // No limit is set by default, as in Python.
    let server = start();
    let long = json!({"query": "cache", "padding": "x".repeat(5_000_000)}).to_string();
    assert_eq!(server.post("/context", long.as_bytes()).status, 200);
}

#[test]
fn only_this_computer_is_served() {
    let dir = scratch();
    for host in ["0.0.0.0", "192.168.1.5", "::", "example.com"] {
        let error = open(&dir, host, "", &[]).err().unwrap();
        assert!(error.contains("loopback"), "{host}: {error}");
    }
    let error = open(&dir, "127.0.0.1", "require_auth = true", &[])
        .err()
        .unwrap();
    assert!(error.contains("server.require_auth"), "{error}");
    // Protections this version does not have.
    for (key, setting) in [
        ("server.rate_limit_rpm", "rate_limit_rpm = 5"),
        ("server.trusted_hosts", "trusted_hosts = ['a']"),
        (
            "server.cors_allowed_origins",
            "cors_allowed_origins = ['*']",
        ),
    ] {
        let error = open(&dir, "127.0.0.1", setting, &[]).err().unwrap();
        assert!(error.contains(key), "{error}");
    }
    std::fs::remove_dir_all(dir).unwrap();

    // A web page can point its own name at this address.
    let server = start();
    let foreign = server.get("/health", "Host: evil.example\r\n");
    assert_eq!(foreign.status, 400);
    for host in [
        "localhost",
        "localhost:80",
        "127.0.0.1:11442",
        "[::1]:11442",
    ] {
        assert_eq!(
            server.get("/health", &format!("Host: {host}\r\n")).status,
            200
        );
    }
}

#[test]
fn a_session_can_be_listed() {
    let server = start();
    server.post("/context", br#"{"query": "cache", "session_id": "a b"}"#);
    let all = server.get("/session/a%20b/manifest", "").json();
    assert_eq!(all["session_id"], "a b");
    let count = all["count"].as_u64().unwrap();
    assert!(count > 1 && all["deliveries"].as_array().unwrap().len() as u64 == count);
    let one = server.get("/session/a%20b/manifest?limit=5&limit=1", "");
    assert_eq!(one.json()["count"], 1);
    let refused = server.get("/session/s/manifest?limit=many", "");
    assert_eq!(refused.status, 422);
    let problem = &refused.json()["detail"][0];
    assert_eq!(problem["loc"], json!(["query", "limit"]));
    assert_eq!(problem["input"], "many");
}

/// A browser lets any page post here without asking first, and names the page.
#[test]
fn a_web_page_from_elsewhere_cannot_write() {
    let server = start();
    let ask = |origin: &str| {
        let headers = format!("Origin: {origin}\r\nContent-Type: text/plain\r\n");
        server.send("POST /context", &headers, br#"{"query": "cache"}"#)
    };
    for origin in [
        "https://example.com",
        "http://localhost.example.com",
        "http://127.0.0.1.example.com:80",
        "http://example.com:127",
        "null",
        "file://",
        "",
    ] {
        let reply = ask(origin);
        assert_eq!(reply.status, 403, "{origin}");
        assert_eq!(reply.body, r#"{"error":"Invalid origin"}"#);
    }
    for origin in [
        "http://localhost:3000",
        "https://127.0.0.1",
        "http://[::1]:8080",
    ] {
        assert_eq!(ask(origin).status, 200, "{origin}");
    }
}

#[test]
fn a_missing_config_or_store_is_an_error() {
    let dir = scratch();
    let options = |config: &str, store: &str| Options {
        config: Some(dir.join(config)),
        store: Some(dir.join(store)),
        host: "127.0.0.1".into(),
        port: 0,
        read_only: false,
    };
    let error = Server::open(&options("no.toml", "no.db"), &|_| None)
        .err()
        .unwrap();
    assert!(error.to_string().contains("no.toml"), "{error}");
    std::fs::write(dir.join("empty.toml"), "").unwrap();
    let error = Server::open(&options("empty.toml", "no.db"), &|_| None)
        .err()
        .unwrap();
    assert!(error.to_string().contains("no.db"), "{error}");
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_dump_needs_the_environment_and_the_request() {
    let asks = br#"{"query": "cache", "stage_dump": true}"#;
    let has_dump = |server: &Running, body: &[u8]| {
        let reply = server.post("/context/packet", body);
        reply.json().get("stage_dump").is_some()
    };
    let server = start();
    assert!(has_dump(&server, asks));
    assert!(!has_dump(&server, br#"{"query": "cache"}"#));
    let without = start_with("", &ENV[..2]);
    assert!(!has_dump(&without, asks));
}

#[test]
fn health_and_config_name_this_engine() {
    let server = start();
    let health = server.get("/health", "").json();
    assert_eq!(health["status"], "ok");
    assert_eq!(health["genes"], 282);

    let dump = server.get("/admin/config-dump", "").json();
    assert_eq!(dump["engine"]["name"], "cymatix-rs");
    assert!(dump["engine"]["version"].is_string());
    assert!(dump["engine"].get("commit").is_some());
    let store = server.store.to_str().unwrap();
    assert_eq!(dump["genome"]["path"], store);
    assert_eq!(dump["genome"]["total_genes"], 282);
    let bytes = std::fs::metadata(&server.store).unwrap().len();
    assert_eq!(dump["genome"]["bytes"], bytes);
    assert_eq!(dump["genome"]["read_only"], false);
    assert_eq!(dump["config"]["retrieval"]["rrf_k"], 20);
    assert_eq!(dump["config_source"]["via"], "argument");
    assert_eq!(dump["test_settings"]["test_now"], 1_798_000_000.0);
}

#[test]
fn the_admin_token_is_asked_for_and_never_shown() {
    let server = start_with("admin_token = \"hush-hush\"", &ENV);
    for headers in [
        "",
        "Authorization: Bearer hush\r\n",
        "Authorization: hush-hush\r\n",
    ] {
        let reply = server.get("/admin/config-dump", headers);
        assert_eq!(reply.status, 401);
        assert_eq!(reply.body, r#"{"detail":"admin token required"}"#);
    }
    let reply = server.get("/admin/config-dump", "Authorization: Bearer hush-hush\r\n");
    assert_eq!(reply.status, 200);
    assert!(!reply.body.contains("hush-hush"));
    assert_eq!(
        reply.json()["config"]["server"]["admin_token"],
        "<redacted>"
    );
    // Questions do not need it, as in Python.
    assert_eq!(
        server.post("/context", br#"{"query": "cache"}"#).status,
        200
    );
}

#[test]
fn read_only_leaves_the_store_as_it_was() {
    let dir = scratch();
    let server = open_as(true, &dir, "127.0.0.1", "", &ENV).unwrap();
    let mut server = running(server, dir);
    let before = std::fs::read(&server.store).unwrap();
    for query in ["cache", "handbook travel policy", "zzzz"] {
        let body = json!({ "query": query }).to_string();
        assert_eq!(server.post("/context", body.as_bytes()).status, 200);
    }
    server.stop();
    assert!(before == std::fs::read(&server.store).unwrap());
    let mut files: Vec<_> = std::fs::read_dir(&server.dir)
        .unwrap()
        .map(|f| f.unwrap().file_name().into_string().unwrap())
        .collect();
    files.sort();
    assert_eq!(files, ["cymatix.toml", "store.db"]);
}

#[test]
fn many_questions_at_once_are_all_answered() {
    let server = start();
    std::thread::scope(|scope| {
        for _ in 0..24 {
            scope.spawn(|| {
                let reply = server.post("/context", br#"{"query": "cache eviction"}"#);
                assert_eq!(reply.status, 200);
            });
        }
    });
}
