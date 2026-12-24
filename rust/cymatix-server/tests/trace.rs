//! The record of what was delivered. That it says what Python's says is
//! checked by `scripts/parity/trace_check.py`.

mod common;

use std::path::Path;

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use common::{open_as, running, scratch, start_with, Running, ENV};

const PARENT: &str = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01";

fn lines(folder: &Path) -> Vec<Value> {
    let text = std::fs::read_to_string(folder.join("packets.jsonl")).unwrap_or_default();
    text.lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

/// The records of a server, once it has stopped and written them.
fn records(server: &mut Running) -> Vec<Value> {
    server.stop();
    lines(&server.dir.join("traces"))
}

fn start(trace: &str) -> Running {
    start_with(&format!("[trace]\n{trace}"), &ENV)
}

fn ask(server: &Running, query: &str) -> String {
    let (status, body) = server.tell("/context", json!({"query": query, "session_id": "s1"}));
    assert_eq!(status, 200);
    body[0]["packet_id"].as_str().unwrap().to_string()
}

#[test]
fn metadata_has_no_text() {
    let mut server = start("");
    let query = "how does the cache eviction policy work";
    ask(&server, query);
    server.tell("/context/packet", json!({"query": query}));
    let args = json!({"path": "secret-folder/file"});
    server.tell(
        "/trace/action",
        json!({"tool_name": "Edit", "args": args, "session_id": "s1"}),
    );
    assert_eq!(records(&mut server).len(), 3);
    let folder = server.dir.join("traces");
    let text = std::fs::read_to_string(folder.join("packets.jsonl")).unwrap();
    let text = text.to_lowercase();
    // `policy` stands in the question and in documents, the others in one.
    for word in ["policy", "how does", "evict", "secret-folder"] {
        assert!(!text.contains(word), "{word}");
    }
    assert_eq!(std::fs::read(folder.join(".trace_key")).unwrap().len(), 32);
}

#[test]
fn off_writes_nothing() {
    let is_empty = |server: &mut Running| {
        assert!(!ask(server, "cache policy").is_empty());
        assert_eq!(server.read("/trace/recent"), (200, json!([])));
        let (status, _) = server.tell("/trace/action", json!({"tool_name": "Edit"}));
        assert_eq!(status, 404);
        server.stop();
        assert!(!server.dir.join("traces").exists());
    };
    is_empty(&mut start("enabled = false"));
    is_empty(&mut start("level = 'off'"));
    let env = [&ENV[..], &[("CYMATIX_TRACE_ENABLED", "0")]].concat();
    is_empty(&mut start_with("", &env));

    let dir = scratch();
    let server = open_as(true, &dir, "127.0.0.1", "", &ENV).unwrap();
    is_empty(&mut running(server, dir));
}

#[test]
fn a_packet_can_be_looked_up_and_acted_on() {
    let mut server = start("level = 'full'");
    let first = ask(&server, "cache policy");
    let second = ask(&server, "straße 🚀");
    let act = |body: Value| server.tell("/trace/action", body);
    let args = json!({"b": [1, {"z": 1, "a": "é"}], "a": null});
    let (status, body) = act(json!({"tool_name": "Edit", "session_id": "s1", "args": args}));
    assert_eq!(status, 200);
    assert_eq!(body, json!({"packet_id": second, "orphan": false}));
    let (_, body) = act(json!({"tool_name": "Edit", "session_id": "s1", "packet_id": first}));
    assert_eq!(body["packet_id"], first);
    let (_, body) = act(json!({"tool_name": "Edit", "session_id": "nobody"}));
    assert_eq!(body, json!({"packet_id": null, "orphan": true}));
    for wrong in [
        json!({}),
        json!({"tool_name": 3}),
        json!({"tool_name": "x", "session_id": 1}),
    ] {
        assert_eq!(act(wrong).0, 422);
    }

    let commit = server.read("/health").1["engine"]["commit"].clone();
    let records = records(&mut server);
    assert_eq!(records.len(), 5);
    assert_eq!(records[0]["replay"]["git_sha"], commit);
    assert_eq!(records[1]["query"], "straße 🚀");
    assert_eq!(records[2]["args_keys"], json!(["a", "b"]));

    // Another server on the same folder reads them.
    let folder = server.dir.join("traces");
    let folder = folder.display().to_string().replace('\\', "/");
    let reader = start(&format!("path = '{folder}'"));
    let (status, found) = reader.read(&format!("/trace/{second}"));
    // The newest record about it: the action.
    assert_eq!((status, &found["event"]), (200, &json!("action")));
    assert_eq!(reader.read("/trace/nothing").0, 404);
    let (_, found) = reader.read("/trace/recent?event=packet&session_id=s1&limit=1");
    assert_eq!(found[0]["packet_id"], second);
    assert_eq!(found.as_array().unwrap().len(), 1);
    let (_, all) = reader.read("/trace/recent?limit=0");
    assert_eq!(all.as_array().unwrap().len(), 1);
}

#[test]
fn records_need_the_admin_token() {
    let server = start_with("admin_token = 'hush'", &ENV);
    let id = ask(&server, "cache");
    for path in ["/trace/recent".to_string(), format!("/trace/{id}")] {
        assert_eq!(server.get(&path, "").status, 401);
        let reply = server.get(&path, "Authorization: Bearer hush\r\n");
        assert_ne!(reply.status, 401);
    }
    let (status, _) = server.tell("/trace/action", json!({"tool_name": "x"}));
    assert_eq!(status, 401);
}

#[test]
fn a_wider_trace_is_noted_if_it_is_valid() {
    let mut server = start("");
    let body = json!({"query": "cache"}).to_string();
    let ask = |parent: &str| {
        let header = format!("traceparent: {parent}\r\n");
        let reply = server.send("POST /context", &header, body.as_bytes());
        assert_eq!(reply.status, 200);
    };
    ask(PARENT);
    ask("00-0000-00-01");
    ask(&PARENT.replace("00-4b", "ff-4b"));
    let records = records(&mut server);
    assert_eq!(
        records[0]["trace"],
        json!({
            "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
            "parent_span_id": "00f067aa0ba902b7",
            "trace_flags": "01",
        })
    );
    assert!(records[1].get("trace").is_none() && records[2].get("trace").is_none());
}

#[test]
fn a_chain_goes_on_over_restarts_and_full_files() {
    let folder = scratch();
    let path = folder.display().to_string().replace('\\', "/");
    let settings = format!("path = '{path}'\nhash_chain = true\nrotate_bytes = 3000");
    for _ in 0..2 {
        let mut server = start(&settings);
        for _ in 0..4 {
            ask(&server, "cache policy");
        }
        server.stop();
    }
    let mut files: Vec<_> = std::fs::read_dir(&folder)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|e| e == "jsonl"))
        .collect();
    assert!(files.len() >= 3, "{files:?}");
    // `packets.jsonl` is the newest; the old ones sort by their time.
    let is_live = |p: &std::path::PathBuf| p.ends_with("packets.jsonl");
    files.sort_by_key(|p| (is_live(p), p.metadata().unwrap().modified().unwrap()));
    let text: String = files
        .iter()
        .map(|p| std::fs::read_to_string(p).unwrap())
        .collect();
    let lines: Vec<&str> = text.lines().collect();
    assert_eq!(lines.len(), 8);
    let mut before = Value::Null;
    for line in lines {
        let record: Value = serde_json::from_str(line).unwrap();
        assert_eq!(record["prev_hash"], before);
        let hash = Sha256::digest(line);
        before = hash
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>()
            .into();
    }
    std::fs::remove_dir_all(folder).unwrap();
}
