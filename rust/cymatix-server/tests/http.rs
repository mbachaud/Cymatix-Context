//! The running server, asked over a socket.

mod common;

use std::io::{Read, Write};

use cymatix_server::{Options, Server};
use serde_json::{json, Value};

use common::{open, open_as, running, scratch, start, start_with, Running, ENV};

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
fn rephrasings_are_searched_for_too() {
    let server = start();
    let ask = |path: &str, more: Value| {
        let mut body =
            json!({"query": "zebra", "clean": true, "read_only": true, "stage_dump": true});
        body.as_object_mut()
            .unwrap()
            .extend(more.as_object().unwrap().clone());
        let (status, mut reply) = server.tell(path, body);
        if let Some(first) = reply.get_mut(0) {
            reply = first.take();
        }
        (status, reply)
    };
    for path in ["/context", "/context/packet"] {
        let (status, reply) = ask(path, json!({"rephrasings": ["cache eviction policy"]}));
        assert_eq!(status, 200);
        let merged = &reply["stage_dump"]["stages"]["merged"];
        assert!(!merged.as_array().unwrap().is_empty(), "{path}");
        for nothing in [
            json!({}),
            json!({"rephrasings": null}),
            json!({"rephrasings": []}),
        ] {
            let (status, reply) = ask(path, nothing);
            assert_eq!(status, 200);
            assert!(
                reply["stage_dump"]["stages"].get("merged").is_none(),
                "{path}"
            );
        }
        let many = vec!["x"; 9];
        for bad in [json!("cache"), json!([1]), json!(many)] {
            let (status, reply) = ask(path, json!({"rephrasings": bad}));
            assert_eq!(status, 400, "{path} {bad}");
            assert!(reply["error"].as_str().unwrap().contains("rephrasings"));
        }
    }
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
fn other_computers_are_served_only_with_sign_in() {
    let dir = scratch();
    let refused = |host: &str, settings: &str| {
        let opened = open(&dir, host, settings, &[]);
        opened.err().unwrap_or_default()
    };
    let half = [
        "",
        "require_auth = true",
        "admin_token = 's3cret'",
        "trusted_hosts = ['a.example']",
    ];
    for host in ["0.0.0.0", "192.168.1.5", "::"] {
        for settings in half {
            let error = refused(host, settings);
            assert!(error.contains("require_auth"), "{host} {settings}: {error}");
        }
    }
    let error = refused("example.com", "");
    assert!(error.contains("example.com"), "{error}");
    // A wildcard that would match more than it says, or let any page sign in.
    let any_page = "require_auth = true\nadmin_token = 'x'\ncors_allowed_origins = ['*']";
    assert!(refused("127.0.0.1", any_page).contains("cors_allowed_origins"));
    for pattern in ["*example.com", "a.*.example", "*.*"] {
        let error = refused("127.0.0.1", &format!("trusted_hosts = ['{pattern}']"));
        assert!(error.contains("trusted_hosts"), "{pattern}: {error}");
    }

    // Windows asks whoever sits at it to let each newly built program through
    // the firewall, so there only CI really listens to other computers.
    if cfg!(windows) && std::env::var_os("CI").is_none() {
        return;
    }
    let settings = "require_auth = true\nadmin_token = 's3cret'";
    let server = open(&dir, "0.0.0.0", settings, &ENV).unwrap();
    let mut server = running(server, dir);
    server.address.set_ip([127, 0, 0, 1].into());
    assert_eq!(server.get("/stats", "Host: cymatix.lan\r\n").status, 401);
    let signed = "Host: cymatix.lan\r\nAuthorization: Bearer s3cret\r\n";
    assert_eq!(server.get("/stats", signed).status, 200);
    let page = format!("{signed}Origin: https://evil.example\r\n");
    assert_eq!(server.get("/stats", &page).status, 403);
}

/// Python runs plugins and this server does not, so one that decides who may
/// do what must not be passed over in silence.
#[test]
fn a_plugin_that_controls_access_stops_the_server() {
    let dir = scratch();
    let plugins = dir.join("data").join("plugins");
    let add = |name: &str, manifest: &str| {
        std::fs::create_dir_all(plugins.join(name)).unwrap();
        std::fs::write(plugins.join(name).join("plugin.json"), manifest).unwrap();
    };
    add("dashboard", r#"{"capabilities": ["panels", "status"]}"#);
    let settings = |more: &str| {
        let folder = plugins.display().to_string().replace('\\', "/");
        format!("[plugins]\ndir = '{folder}'\n{more}")
    };
    assert!(open(&dir, "127.0.0.1", &settings(""), &[]).is_ok());

    for capability in [
        "auth",
        "authz",
        "retrieval_scope",
        "audit",
        "ingest_policy",
        "classify_route",
    ] {
        let manifest = json!({"capabilities": ["panels", capability]});
        add("guard", &manifest.to_string());
        let error = open(&dir, "127.0.0.1", &settings(""), &[]).err().unwrap();
        assert!(error.contains("guard"), "{capability}: {error}");
    }
    for off in ["enabled = false", "disabled = ['guard']"] {
        assert!(open(&dir, "127.0.0.1", &settings(off), &[]).is_ok());
    }
    // Nobody can tell what this one was for.
    add("damaged", "{");
    let off = settings("disabled = ['guard']");
    let error = open(&dir, "127.0.0.1", &off, &[]).err().unwrap();
    assert!(error.contains("damaged"), "{error}");
    let off = settings("disabled = ['guard', 'damaged']");
    assert!(open(&dir, "127.0.0.1", &off, &[]).is_ok());
    // Not knowing is no reason to start either.
    std::fs::remove_dir_all(&plugins).unwrap();
    std::fs::write(&plugins, "no folder").unwrap();
    assert!(open(&dir, "127.0.0.1", &settings(""), &[]).is_err());
    std::fs::remove_dir_all(dir).unwrap();
}

/// Python takes a relative `[plugins] dir` from the working folder, this
/// version from beside the settings. A plugin in either place counts.
#[test]
fn a_guard_is_found_where_either_version_looks() {
    let guard = |folder: &std::path::Path| {
        std::fs::create_dir_all(folder.join("guard")).unwrap();
        let manifest = r#"{"protocol": 1, "provides": ["authorize"]}"#;
        std::fs::write(folder.join("guard/plugin.json"), manifest).unwrap();
    };
    // From the folder of this crate, where its tests run.
    let name = format!("../target/tmp/guards-{}", std::process::id());
    let settings = format!("[plugins]\ndir = '{name}'\n");
    let dir = scratch();
    assert!(open(&dir, "127.0.0.1", &settings, &[]).is_ok());
    let here = std::path::absolute(&name).unwrap();
    guard(&here);
    let error = open(&dir, "127.0.0.1", &settings, &[]).err();
    std::fs::remove_dir_all(&here).unwrap();
    assert!(error.expect("in the working folder").contains("guard"));

    guard(&dir.join("beside"));
    let error = open(&dir, "127.0.0.1", "[plugins]\ndir = 'beside'\n", &[]).err();
    assert!(error.expect("beside the settings").contains("guard"));
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_web_page_cannot_use_the_server() {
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
fn a_missing_config_is_an_error_and_so_is_a_store_that_is_only_read() {
    let dir = scratch();
    let options = |config: &str, store: &str| Options {
        config: Some(dir.join(config)),
        store: Some(dir.join(store)),
        host: "127.0.0.1".into(),
        port: Some(0),
        read_only: true,
        plugin_data: dir.join("plugin-data"),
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
    assert_eq!(dump["engine"]["name"], "cymatix");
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

/// A client may send the body a moment after the head. A server that answers
/// and closes before it has read the body makes the client's system throw the
/// answer away.
#[test]
fn an_answer_is_not_lost_when_the_body_comes_late() {
    let server = start();
    let ask = |path: &str, host: &str, length: usize| {
        let mut stream = std::net::TcpStream::connect(server.address).unwrap();
        let head = format!(
            "POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n\
             Content-Length: {length}\r\nConnection: close\r\n\r\n"
        );
        stream.write_all(head.as_bytes()).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(100));
        let body = format!("{{{}}}", " ".repeat(length - 2));
        let mut answer = String::new();
        let sent = stream.write_all(body.as_bytes());
        // Time for a refusal of the body to arrive.
        std::thread::sleep(std::time::Duration::from_millis(50));
        let read = sent.and_then(|()| stream.read_to_string(&mut answer));
        read.map_or_else(|e| e.to_string(), |_| answer[9..12].to_string())
    };
    assert_eq!(ask("/admin/refresh", "localhost", 2), "200");
    assert_eq!(ask("/admin/compact?dry_run=1", "localhost", 9_000), "200");
    assert_eq!(ask("/context", "elsewhere.example", 2), "400");
    assert_eq!(ask("/nowhere", "localhost", 2), "404");
}
