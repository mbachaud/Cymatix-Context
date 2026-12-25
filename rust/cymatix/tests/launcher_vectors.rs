//! What Python's launcher made of the same files and answers
//! (`scripts/parity/launcher_vectors.py`).

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::LazyLock;
use std::time::Duration;

use cymatix::chats::hosts::config_path;
use cymatix::launcher::host_status::{report, Asked};
use cymatix::launcher::{pages, panels};
use cymatix::roots::Roots;
use serde_json::{json, Value};

static VECTORS: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("data/launcher_vectors.json")).expect("the file is JSON")
});

fn cases(part: &str) -> &'static Vec<Value> {
    VECTORS[part].as_array().expect("a list of cases")
}

/// Answers each path as the case says; says where it listens.
fn server(answers: &'static Value) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = format!("http://{}", listener.local_addr().unwrap());
    let reply = move |mut stream: TcpStream| -> std::io::Result<()> {
        let mut reader = BufReader::new(stream.try_clone()?);
        let mut first = String::new();
        reader.read_line(&mut first)?;
        let mut line = String::new();
        while reader.read_line(&mut line)? > 2 {
            line.clear();
        }
        let path = first.split(' ').nth(1).unwrap_or_default();
        let (status, body) = match answers.get(path) {
            Some(answer) => (answer[0].as_u64().unwrap_or(500), &answer[1]),
            None => (404, &json!({"detail": "Not Found"})),
        };
        let body = body.as_str().map_or(body.to_string(), String::from);
        let body = body.replace("LONG", &"x".repeat(70_000));
        write!(
            stream,
            "HTTP/1.1 {status} x\r\nLocation: /health2\r\nContent-Length: {}\r\n\
             Connection: close\r\n\r\n{body}",
            body.len()
        )?;
        // Else what the other side still sends could end this too early.
        stream.shutdown(std::net::Shutdown::Write)?;
        stream.read_to_end(&mut Vec::new()).map(drop)
    };
    std::thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            std::thread::spawn(move || reply(stream));
        }
    });
    address
}

/// Says where two values differ.
fn differences(at: &str, python: &Value, rust: &Value, out: &mut Vec<String>) {
    match (python, rust) {
        (Value::Object(a), Value::Object(b)) => {
            let names: std::collections::BTreeSet<&String> = a.keys().chain(b.keys()).collect();
            for name in names {
                let none = Value::from("(missing)");
                let (a, b) = (a.get(name).unwrap_or(&none), b.get(name).unwrap_or(&none));
                differences(&format!("{at}.{name}"), a, b, out);
            }
        }
        (Value::Array(a), Value::Array(b)) if a.len() == b.len() => {
            for (i, (a, b)) in a.iter().zip(b).enumerate() {
                differences(&format!("{at}[{i}]"), a, b, out);
            }
        }
        (Value::Number(a), Value::Number(b)) if a.as_f64() == b.as_f64() => {}
        (a, b) if a == b => {}
        (a, b) => out.push(format!("{at}: Python {a}, Rust {b}")),
    }
}

#[test]
fn chat_programs_are_seen_as_python_sees_them() {
    let base = std::env::temp_dir().join(format!("cymatix-hosts-{}", std::process::id()));
    let mut wrong = Vec::new();
    for (i, case) in cases("hosts").iter().enumerate() {
        let (home, project) = (
            base.join(format!("{i}/home")),
            base.join(format!("{i}/project")),
        );
        std::fs::create_dir_all(&home).unwrap();
        std::fs::create_dir_all(&project).unwrap();
        let roots = Roots {
            state: home.join(".cymatix"),
            home,
            cwd: project,
            platform: match std::env::consts::OS {
                "windows" => "win32",
                "macos" => "darwin",
                _ => "linux",
            },
            appdata: None,
            program: PathBuf::new(),
        };
        let url = server(&case["answers"]);
        let own = "http://127.0.0.1:9";
        let plain = |path: &Path| path.to_string_lossy().replace('\\', "/");
        let desktop = config_path("claude-desktop", "user", &roots).unwrap();
        let real = |text: &str| {
            text.replace("CLAUDE_DESKTOP", &plain(&desktop))
                .replace("LAUNCHER", own)
                .replace("PROJECT", &plain(&roots.cwd))
                .replace("SERVER", &url)
                .replace("HOME", &plain(&roots.home))
        };
        for (path, text) in case["files"].as_object().unwrap() {
            let path = PathBuf::from(real(path));
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, real(text.as_str().unwrap())).unwrap();
        }
        let asked = Asked {
            usual: url.clone(),
            own: own.into(),
            patience: Duration::from_secs(5),
            roots: roots.clone(),
        };
        let at = format!("{i} {}", case["files"]);
        differences(&at, &case["shown"], &report(&asked), &mut wrong);
    }
    let _ = std::fs::remove_dir_all(base);
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

#[test]
fn answers_of_the_server_make_the_same_state() {
    let mut wrong = Vec::new();
    for (i, case) in cases("states").iter().enumerate() {
        let url = server(&case["answers"]);
        let mut state = json!({"cymatix": {"running": true}, "database": {}});
        let fields = state.as_object_mut().unwrap();
        panels::add_answers(fields, &url);
        fields.extend(panels::models(&url).map(|models| ("models".into(), models)));
        differences(&i.to_string(), &case["state"], &state, &mut wrong);
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

#[test]
fn a_state_gives_the_same_page() {
    let mut wrong = Vec::new();
    for (i, case) in cases("pages").iter().enumerate() {
        let template = case["template"].as_str().unwrap();
        let python = case["html"].as_str().unwrap();
        match pages::render(template, &case["context"]) {
            Ok(rust) if rust == python => {}
            Ok(rust) => {
                let same = python.bytes().zip(rust.bytes()).take_while(|(a, b)| a == b);
                let at = same.count();
                let near = |html: &str| {
                    let bytes = html.as_bytes();
                    let around = &bytes[at.saturating_sub(60)..bytes.len().min(at + 60)];
                    String::from_utf8_lossy(around).into_owned()
                };
                wrong.push(format!(
                    "{i} {template}: {at}\n  {:?}\n  {:?}",
                    near(python),
                    near(&rust)
                ));
            }
            Err(e) => wrong.push(format!("{i} {template}: {e}")),
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

#[test]
fn an_entry_that_starts_this_program_is_a_good_one() {
    let base = std::env::temp_dir().join(format!("cymatix-own-entry-{}", std::process::id()));
    std::fs::create_dir_all(&base).unwrap();
    let entry = json!({"mcpServers": {"cymatix-context": {
        "command": "C:\\x\\cymatix-rs.exe",
        "args": ["mcp", "serve"],
        "env": {"CYMATIX_MCP_URL": "http://127.0.0.1:9"},
    }}});
    std::fs::write(base.join(".mcp.json"), entry.to_string()).unwrap();
    let roots = Roots {
        home: base.join("home"),
        state: base.join("state"),
        cwd: base.clone(),
        platform: "linux",
        appdata: None,
        program: PathBuf::new(),
    };
    let asked = Asked {
        usual: String::new(),
        own: "http://127.0.0.1:1".into(),
        patience: Duration::from_secs(1),
        roots,
    };
    let report = report(&asked);
    std::fs::remove_dir_all(base).unwrap();
    assert_eq!(report["mcp"]["configuration"], "canonical", "{report}");
}
