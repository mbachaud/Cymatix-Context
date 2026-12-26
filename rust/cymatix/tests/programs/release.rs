//! Stands in for a release in the tests of `update`: says its version, and
//! serves `/health` with it. Built three times, see `Cargo.toml`.

use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;

pub fn run(version: &str, serves: bool) {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let after = |name: &str| {
        let at = args.iter().position(|arg| arg == name)?;
        args.get(at + 1).cloned()
    };
    match args.first().map(String::as_str) {
        Some("--version") => println!("cymatix {version}"),
        Some("serve") if !serves => std::process::exit(3),
        Some("serve") => {
            // Like the real one: else the port of the settings.
            let port = after("--port").unwrap_or_else(|| {
                let settings = std::fs::read_to_string("cymatix.toml").unwrap();
                settings.rsplit('=').next().unwrap().trim().into()
            });
            let port: u16 = port.parse().unwrap();
            let listener = TcpListener::bind(("127.0.0.1", port)).unwrap();
            let told = std::env::var("RELEASE_TEST").unwrap_or_default();
            let body = format!(
                r#"{{"status": "ok", "told": "{told}", "engine": {{"name": "cymatix", "version": "{version}"}}}}"#
            );
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut lines = BufReader::new(stream.try_clone().unwrap()).lines();
                while lines
                    .next()
                    .is_some_and(|line| line.is_ok_and(|l| !l.is_empty()))
                {}
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
            }
        }
        // A chat: runs until its input ends.
        Some("mcp") => _ = std::io::stdin().lines().count(),
        _ => std::process::exit(2),
    }
}
