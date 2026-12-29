//! A plugin for `launcher_web.rs`, which says much that must not reach a page.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;

use serde_json::{json, Value};

fn main() {
    let set = |name: &str| std::env::var(name).unwrap_or_default();
    if set("CYMATIX_PLUGIN_ROLE") == "command" {
        let words: Vec<String> = std::env::args().skip(1).collect();
        println!("said {}", words.join("|"));
        std::process::exit(4);
    }
    std::thread::spawn(|| {
        let _ = std::io::stdin().read_to_end(&mut Vec::new());
        std::process::exit(0);
    });
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    println!("CYMATIX_PLUGIN_READY {}", json!({ "port": port }));
    let mut presses = 0;
    for mut stream in listener.incoming().flatten() {
        let mut reader = BufReader::new(stream.try_clone().unwrap());
        let (mut first, mut length) = (String::new(), 0);
        let _ = reader.read_line(&mut first);
        let mut line = String::new();
        while reader.read_line(&mut line).unwrap_or(0) > 2 {
            if let Some(n) = line.to_lowercase().strip_prefix("content-length:") {
                length = n.trim().parse().unwrap_or(0);
            }
            line.clear();
        }
        let mut body = vec![0; length];
        let _ = reader.read_exact(&mut body);
        let question: Value = serde_json::from_slice(&body).unwrap_or_default();
        let answer = match first.split(' ').nth(1).unwrap_or_default() {
            "/v1/status" => json!({"level": "warn", "text": format!("pressed {presses}")}),
            "/v1/menu" => json!({"items": [{"id": "press", "label": "Press"}, {"id": 5}]}),
            "/v1/action" if question["id"] == "press" => {
                presses += 1;
                json!({"message": "thanks", "open": "http://plain.example/", "show": "main"})
            }
            "/v1/panels" => json!({"panels": [
                {"id": "main", "title": "<b>bold</b>", "items": [
                    {"text": "<b>bold</b>", "tone": "warn"},
                    {"text": "x", "tone": "\" onerror=\"x"},
                    {"label": "Computer", "value": "desk"},
                    {"button": "Press", "action": "press", "confirm": "Sure?"},
                    {"image": "iVBORw0KGgo=", "alt": "a code"},
                    {"image": "PHN2Zz4=", "alt": "image/svg"},
                    {"link": "Good", "url": "https://example.org/"},
                    {"link": "Bad", "url": "javascript:alert(1)"},
                    {"link": "Bad", "url": "http://plain.example/"},
                    {"unknown": 1},
                ]},
                {"id": "\"><script>", "title": "bad id", "items": []},
            ]}),
            "/v1/pages" => json!({
                "status": 201, "content_type": "text/html; charset=utf-8",
                "body": question.to_string(),
            }),
            _ => Value::Null,
        };
        let status = if answer.is_null() { 404 } else { 200 };
        let answer = answer.to_string();
        let length = answer.len();
        let _ = write!(
            stream,
            "HTTP/1.1 {status} x\r\nContent-Length: {length}\r\nConnection: close\r\n\r\n{answer}"
        );
    }
}
