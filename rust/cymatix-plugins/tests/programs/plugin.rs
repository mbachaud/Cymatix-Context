//! A plugin for the tests. The file `mode` in its data folder says how it behaves:
//! `ask 1234` hands every question on to a test that listens on that port.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;

fn main() {
    let set = |name: &str| std::env::var(name).unwrap_or_default();
    let data = std::path::PathBuf::from(set("CYMATIX_PLUGIN_DATA"));
    let mode = std::fs::read_to_string(data.join("mode")).unwrap_or_default();
    let mode = mode.trim();
    let mut starts = std::fs::OpenOptions::new();
    let starts = starts.create(true).append(true).open(data.join("starts"));
    writeln!(
        starts.unwrap(),
        "{} {}",
        std::process::id(),
        set("CYMATIX_PLUGIN_ROLE")
    )
    .unwrap();
    if set("CYMATIX_PLUGIN_ROLE") == "command" {
        let words: Vec<String> = std::env::args().skip(1).collect();
        println!("{}", words.join("|"));
        std::process::exit(3);
    }
    match mode {
        "silent" => std::thread::sleep(std::time::Duration::from_secs(60)),
        "crash" => std::process::exit(1),
        "nonsense" => println!("CYMATIX_PLUGIN_READY nonsense"),
        _ => {}
    }
    let asks: Option<u16> = mode.strip_prefix("ask ").and_then(|port| port.parse().ok());
    let keeps_on = mode == "stubborn";
    std::thread::spawn(move || {
        let _ = std::io::stdin().read_to_end(&mut Vec::new());
        if !keeps_on {
            std::process::exit(0);
        }
    });
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    println!("noise before");
    println!(
        "CYMATIX_PLUGIN_READY {{\"port\": {}}}",
        listener.local_addr().unwrap().port()
    );
    // More than a pipe holds: nobody may stop reading.
    println!("{}", "x".repeat(200_000));
    let bearer = format!("Bearer {}", set("CYMATIX_PLUGIN_TOKEN"));
    for stream in listener.incoming().flatten() {
        let bearer = bearer.clone();
        std::thread::spawn(move || {
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let (mut first, mut length, mut is_known) = (String::new(), 0, false);
            reader.read_line(&mut first).unwrap_or_default();
            loop {
                let mut line = String::new();
                if reader.read_line(&mut line).unwrap_or(0) <= 2 {
                    break;
                }
                let (name, value) = line.split_once(':').unwrap_or_default();
                match name.to_lowercase().as_str() {
                    "content-length" => length = value.trim().parse().unwrap_or(0),
                    "authorization" => is_known = value.trim() == bearer,
                    _ => {}
                }
            }
            let mut body = vec![0; length];
            reader.read_exact(&mut body).unwrap_or_default();
            let path = first.split(' ').nth(1).unwrap_or_default().to_string();
            let env = std::env::vars()
                .map(|(name, _)| name)
                .filter(|n| n.starts_with("CYMATIX_"));
            let (status, answer) = match path.as_str() {
                _ if !is_known => (401, "{}".into()),
                path if asks.is_some() => handed_on(asks.unwrap_or_default(), path, &body),
                "/v1/status" => (200, r#"{"level": "ok", "text": "fine"}"#.into()),
                "/v1/action" => (
                    200,
                    format!("{{\"got\": {}}}", String::from_utf8_lossy(&body)),
                ),
                "/v1/menu" => {
                    std::thread::sleep(std::time::Duration::from_secs(30));
                    (200, "{}".into())
                }
                "/v1/panels" => (200, format!("\"{}\"", "x".repeat(10_000_000))),
                "/v1/authenticate" => (200, "no JSON".into()),
                "/v1/authorize" => (500, "{}".into()),
                "/v1/audit" => (200, format!("{{\"names\": {:?}}}", env.collect::<Vec<_>>())),
                "/v1/ingest_policy" => std::process::exit(9),
                _ => (404, "{}".into()),
            };
            let mut stream = stream;
            let _ = write!(
                stream,
                "HTTP/1.1 {status} x\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{answer}",
                answer.len()
            );
        });
    }
}

/// The answer of the test. Status 599 means that this plugin dies.
fn handed_on(port: u16, path: &str, body: &[u8]) -> (u16, String) {
    let mut test = std::net::TcpStream::connect(("127.0.0.1", port)).unwrap();
    let length = body.len();
    let head = format!(
        "POST {path} HTTP/1.1\r\nHost: test\r\nContent-Length: {length}\r\nConnection: close\r\n\r\n"
    );
    test.write_all(head.as_bytes()).unwrap();
    test.write_all(body).unwrap();
    let mut answer = String::new();
    test.read_to_string(&mut answer).unwrap();
    let status = answer.split(' ').nth(1).and_then(|s| s.parse().ok());
    let status = status.unwrap_or(500);
    if status == 599 {
        std::process::exit(9);
    }
    let body = answer.split_once("\r\n\r\n").unwrap_or_default().1;
    (status, body.to_string())
}
