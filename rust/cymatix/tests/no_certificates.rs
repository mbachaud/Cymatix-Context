//! A system without root certificates, such as many a small container. Only an
//! `https` address needs them, so everything on this computer has to work.
#![cfg(target_os = "linux")]

mod place;

use std::io::{BufRead, BufReader, Write};
use std::process::Stdio;

use place::Place;
use serde_json::{json, Value};

/// Where the TLS library looks before it looks into the system.
const NONE: [(&str, &str); 2] = [
    ("SSL_CERT_FILE", "/dev/null"),
    ("SSL_CERT_DIR", "/nonexistent"),
];

#[test]
fn the_server_answers_and_a_command_reaches_it() {
    let place = Place::new("[server]\nupstream = \"https://localhost:1\"\n");
    let server = place.serve_with(&[], &NONE);
    assert_eq!(server.ask("/health", "", None).0, 200);
    let chat = json!({"model": "x", "messages": [{"role": "user", "content": "hello"}]});
    let (status, _) = server.ask("/v1/chat/completions", "", Some(chat));
    assert!(status >= 500, "{status}: there is no upstream");
    assert_eq!(server.ask("/health", "", None).0, 200);
}

#[test]
fn a_chat_gets_its_tools() {
    let place = Place::new("");
    for url in ["http://127.0.0.1:1", "https://example.invalid"] {
        let mut command = place.command(&["mcp", "serve"]);
        command.envs(NONE).env("CYMATIX_MCP_URL", url);
        let command = command.stdin(Stdio::piped()).stdout(Stdio::piped());
        let mut chat = command.spawn().unwrap();
        let hello = json!({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"}}});
        let _ = writeln!(chat.stdin.as_mut().unwrap(), "{hello}");
        let mut line = String::new();
        let mut said = BufReader::new(chat.stdout.take().unwrap());
        said.read_line(&mut line).unwrap();
        let _ = chat.kill();
        chat.wait().unwrap();
        let answer: Value = serde_json::from_str(&line).expect("an answer");
        assert!(answer["result"]["capabilities"]["tools"].is_object());
    }
}

#[test]
fn the_launcher_starts_and_its_plugins_page_says_what_is_wrong() {
    let place = Place::new("[plugins]\naccount_base = \"https://localhost:1\"\n");
    let args = ["launcher", "--headless", "--port", "0", "--no-autostart"];
    let mut command = place.command(&args);
    command.envs(NONE).env("CYMATIX_LAUNCHER_TOKEN", "secret");
    let command = command.stdout(Stdio::piped());
    let mut launcher = command.spawn().unwrap();
    let mut line = String::new();
    let mut said = BufReader::new(launcher.stdout.take().unwrap());
    said.read_line(&mut line).unwrap();
    let ready = line.strip_prefix("CYMATIX_LAUNCHER_READY ").map(|ready| {
        let ready: Value = serde_json::from_str(ready).unwrap();
        let client = reqwest::blocking::Client::builder().no_proxy().build();
        let path = "/api/plugin-manager/catalog";
        let url = format!("http://127.0.0.1:{}{path}", ready["port"]);
        let answer = client.unwrap().get(url).bearer_auth("secret").send();
        answer.and_then(|answer| answer.text())
    });
    let _ = launcher.kill();
    launcher.wait().unwrap();
    let answer = ready.expect("it starts").expect("it answers");
    let answer: Value = serde_json::from_str(&answer).expect(&answer);
    assert!(answer.is_object(), "{answer}");
}
