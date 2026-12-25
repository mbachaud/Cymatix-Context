//! `report`: what is in the file somebody attaches to a bug report, and above
//! all what is not.

mod place;

use std::path::{Path, PathBuf};

use place::{text, Place, HOST, USER};
use serde_json::{json, Value};

const TOKEN: &str = "tok-Quagga-7781-admin";
const QUESTION: &str = "What is the zebrafish launch code of Wolpertinger Industries?";

/// Things that give access. No report may hold one.
const SECRETS: [&str; 9] = [
    TOKEN,
    "upstreampw99",
    "urlkey77",
    "hunter2hunter2",
    "ghp_0123456789abcdefghijklmnopqrstuvwxyzAB",
    "sk-planted-0123456789abcdefghij",
    "env-secret-value-5521",
    "bearer-in-log-9917",
    "AKIAABCDEFGHIJKLMNOP",
];

/// Things that tell who somebody is or what they work on. Only a full report
/// may hold them.
const PRIVATE: [&str; 20] = [
    "zebrafish",
    "wolpertinger",
    "heliotrope",
    USER,
    HOST,
    "jane.doe@example.test",
    "models.example.test",
    "clientproject",
    "launchplan",
    "acme-legal-party",
    "session-of-jane",
    "agent-of-jane",
    "mcp__quokka__open",
    "quokka_argument",
    "synonymsecret",
    "profilesecret",
    "lanesecret",
    "unknownknob",
    "10.77.88.99",
    "contenttypesecret",
];

/// A place where secrets and personal data are everywhere they can be.
fn planted(trace: &str) -> Place {
    let place = Place::new(&format!(
        r#"
[server]
admin_token = "{TOKEN}"
upstream = "http://jane:upstreampw99@models.example.test:9999/v1?key=urlkey77"
trusted_hosts = ["127.0.0.1", "localhost", "models.example.test"]

[session]
default_party_id = "acme-legal-party"

[retrieval]
rrf_k = 21
unknownknob = "zebrafish"

[retrieval_profiles.profilesecret]
rrf_k = 30

[synonyms]
synonymsecret = ["wolpertinger"]

[[lanes]]
name = "lanesecret"
port = 11555
genome_path = "lanesecret.db"

[trace]
{trace}
"#
    ));
    let file = place.project.join("launchplan.md");
    let document = "# Zebrafish launch\n\nThe zebrafish launch code of Wolpertinger Industries is \
                    heliotrope-42.\npassword = hunter2hunter2\nWrite to jane.doe@example.test or \
                    log in with ghp_0123456789abcdefghijklmnopqrstuvwxyzAB, \
                    sk-planted-0123456789abcdefghij or AKIAABCDEFGHIJKLMNOP.\n";
    std::fs::write(&file, document).unwrap();
    place.works(&["ingest", &file.display().to_string()]);

    let logs = place.home.join(".cymatix").join("launcher");
    std::fs::create_dir_all(&logs).unwrap();
    let log = format!(
        "[2026-12-24T10:00:00Z WARN  cymatix_core::sync] could not ingest {USER}/launchplan.md; the \
         next pass tries again: database is locked\n\
         [2026-12-24T10:00:01Z ERROR zebrafish::wolpertinger] Authorization: Bearer \
         bearer-in-log-9917\n\
         [2026-12-24 10:00:02,120] cymatix.server ERROR: {QUESTION} from 10.77.88.99\n\
         Traceback (most recent call last):\n  File \"C:\\Users\\{USER}\\launchplan.py\", line 3\n\
         sqlite3.OperationalError: database is locked\n"
    );
    std::fs::write(logs.join("cymatix.log"), log).unwrap();
    place
}

/// Asks a server of this place, and ends it. Returns the packet's id.
fn asked(place: &Place) -> String {
    let server = place.serve(&[]);
    let body = json!({"query": QUESTION, "session_id": "session-of-jane",
                      "agent": "agent-of-jane", "party_id": "acme-legal-party"});
    let (status, answer) = server.ask("/context", TOKEN, Some(body.clone()));
    assert_eq!(status, 200, "{answer}");
    let id = answer[0]["packet_id"].as_str().unwrap().to_string();
    assert_eq!(server.ask("/context/packet", TOKEN, Some(body)).0, 200);
    let note = json!({"content": "Wolpertinger pays Jane.", "content_type": "contenttypesecret",
                      "metadata": {"source_id": "launchplan-2"}});
    assert_eq!(server.ask("/ingest", TOKEN, Some(note)).0, 200);
    let more = json!({"query": "who does Wolpertinger pay"});
    assert_eq!(server.ask("/context", TOKEN, Some(more)).0, 200);
    let action = json!({"tool_name": "mcp__quokka__open", "session_id": "session-of-jane",
                        "args": {"quokka_argument": "launchplan.md"}});
    assert_eq!(server.ask("/trace/action", TOKEN, Some(action)).0, 200);
    server.stop(TOKEN);
    id
}

const ENV: [(&str, &str); 4] = [
    ("TYPESAFE_API_KEY", "env-secret-value-5521"),
    ("CYMATIX_AGENT", "agent-of-jane"),
    ("CYMATIX_PARTY", "acme-legal-party"),
    ("CYMATIX_STATUS_URL", "http://jane:upstreampw99@127.0.0.1:9"),
];

struct Made {
    path: PathBuf,
    text: String,
    report: Value,
    out: String,
    err: String,
}

fn make(place: &Place, args: &[&str]) -> Made {
    let path = place.dir.join("report.json");
    let _ = std::fs::remove_file(&path);
    let shown = path.display().to_string();
    let args = [&["report"], args, &["--out", &shown]].concat();
    let done = place.command(&args).envs(ENV).output().unwrap();
    let (out, err) = (text(&done.stdout), text(&done.stderr));
    assert!(done.status.success(), "{out}\n{err}");
    let text = std::fs::read_to_string(&path).unwrap();
    Made {
        report: serde_json::from_str(&text).unwrap(),
        path,
        text,
        out,
        err,
    }
}

fn holds_none(text: &str, planted: &[&str]) {
    let text = text.to_lowercase();
    for word in planted {
        assert!(!text.contains(&word.to_lowercase()), "{word} is in\n{text}");
    }
}

#[test]
fn the_usual_report_holds_nothing_private() {
    // At level `full` the trace file itself is full of private texts.
    for trace in ["level = \"full\"", "level = \"metadata\""] {
        let place = planted(trace);
        let id = asked(&place);
        let server = place.serve(&[]);
        for args in [
            &["--no-network"][..],
            &[&id, "--no-network"],
            &["--url", &server.url],
        ] {
            let made = make(&place, args);
            holds_none(&made.text, &SECRETS);
            holds_none(&made.text, &PRIVATE);
            // Nor the real computer this runs on.
            if let Some(host) = cymatix_core::party::host() {
                holds_none(&made.text, &[&host]);
            }
            assert!(!made.text.contains(&place.dir.display().to_string()));
        }
    }
}

#[test]
fn the_usual_report_still_says_enough() {
    let place = planted("level = \"metadata\"");
    let id = asked(&place);
    let server = place.serve(&[]);
    let made = make(&place, &["--url", &server.url]);
    let report = &made.report;
    assert_eq!(report["report"]["private"], false);
    assert_eq!(report["program"]["name"], "cymatix-rs");
    assert_eq!(report["program"]["version"], env!("CARGO_PKG_VERSION"));
    assert_eq!(report["system"]["os"], std::env::consts::OS);

    let settings = &report["settings"];
    assert_eq!(settings["values"]["retrieval"]["rrf_k"], 21);
    assert_eq!(settings["values"]["retrieval"]["fusion_mode"], "rrf");
    assert_eq!(settings["values"]["server"]["admin_token"], "(changed)");
    assert_eq!(settings["values"]["synonym_map"], "1 entry");
    assert_eq!(settings["warnings"], 1);
    let variables = settings["variables_set"].as_array().unwrap();
    assert!(variables.contains(&json!("TYPESAFE_API_KEY")));

    let store = &report["store"];
    assert!(store["documents"].as_i64().unwrap() > 10);
    assert_eq!(store["missing_tables"], json!([]));
    assert!(store["bytes"].as_u64().unwrap() > 0);

    assert_eq!(report["server"]["answers"], true);
    assert_eq!(report["server"]["status"], "ok");
    assert_eq!(report["server"]["trace"]["recording"], true);
    assert_eq!(report["server"]["differs_from_the_file"], json!([]));

    let log = &report["logs"][0];
    let locked = log["known"]
        .as_array()
        .unwrap()
        .iter()
        .find(|e| e["what"] == "database is locked");
    assert_eq!(locked.unwrap()["times"], 2);
    assert_eq!(locked.unwrap()["last"], "2026-12-24 10:00:02");
    assert_eq!(log["levels"], json!({"error": 2, "warning": 1}));

    let traces = &report["traces"];
    let records = traces["records"].as_array().unwrap();
    assert_eq!(records.len(), 4);
    // The newest first; the same document and session have the same name.
    let first = &records[3];
    assert_eq!(first["packet_id"], id.as_str());
    assert_eq!(first["question"], "question-1");
    assert_eq!(records[2]["question"], "question-1");
    assert_eq!(first["session"], records[0]["session"]);
    assert_eq!(records[0]["tool"], "tool-1");
    assert_eq!(records[0]["packet_id"], records[2]["packet_id"]);
    let document = &first["documents"][0];
    assert_eq!(document["document"], "document-1");
    assert!(document["tiers"]["fts5"].is_number());
    assert!(["know", "miss"].contains(&first["verdict"]["kind"].as_str().unwrap()));
    assert_eq!(traces["packets"]["count"], 3);
    assert!(traces["packets"]["total_ms"]["median"].is_number());

    // The person is told what is in it and where it lies.
    assert!(made.out.contains(&made.path.display().to_string()));
    assert!(made.out.contains("4 trace records"), "{}", made.out);
    assert!(made.out.contains("safe to share"), "{}", made.out);
}

#[test]
fn a_full_report_explains_the_answer_and_holds_no_secret() {
    let place = planted("level = \"full\"");
    let id = asked(&place);
    let answer = place.dir.join("answer.txt");
    std::fs::write(&answer, "It is periwinkle. My password: hunter2hunter2").unwrap();
    let answer = answer.display().to_string();
    let args = [
        &id,
        "--full",
        "--no-network",
        "--answer",
        &answer,
        "--expected",
        "Heliotrope-42",
    ];
    let made = make(&place, &args);
    holds_none(&made.text, &SECRETS);
    let warned = made.err.to_lowercase();
    assert!(
        warned.contains("private") && warned.contains("do not post"),
        "{warned}"
    );
    let report = &made.report;
    assert_eq!(report["report"]["private"], true);
    assert!(report["report"]["notice"]
        .as_str()
        .unwrap()
        .contains("PRIVATE"));

    let full = &report["full"];
    assert_eq!(full["question"], QUESTION);
    assert_eq!(full["recorded"][0]["packet_id"], id.as_str());
    assert!(full["answer"].as_str().unwrap().contains("periwinkle"));
    assert_eq!(full["expected"], "Heliotrope-42");
    let again = &full["asked_again"];
    assert!(again["verdict"]["know"].is_object() || again["verdict"]["miss"].is_object());
    assert!(again["text"].as_str().unwrap().contains("heliotrope-42"));
    assert_eq!(again["expected_is_in_what_was_delivered"], true);
    let candidates = again["candidates"].as_array().unwrap();
    let best = &candidates[0];
    assert_eq!(best["delivered_as"], 1);
    assert_eq!(best["holds_expected"], true);
    assert!(best["source"].as_str().unwrap().contains("launchplan"));
    assert!(best["tiers"]["fts5"].is_number());
    assert!(best["text"].as_str().unwrap().contains("heliotrope-42"));
    for left_out in candidates.iter().filter(|c| c["delivered_as"].is_null()) {
        assert!(left_out["why_left_out"].is_string(), "{left_out}");
    }
    assert!(made.out.contains("PRIVATE"), "{}", made.out);
}

#[test]
fn a_key_of_many_lines_in_a_log_is_taken_out_whole() {
    let place = planted("level = \"full\"");
    let logs = place.home.join(".cymatix").join("launcher");
    let mut log = String::from("c3RhcnRpc2N1dG9mZg==\n-----END RSA PRIVATE KEY-----\nafter one\n");
    log += "the key is\n-----BEGIN PRIVATE KEY-----\nbWlkZGxlb2ZrZXk=\nbGFzdGxpbmU=\n";
    log +=
        "-----END PRIVATE KEY-----\nafter two\npassword:\n  nextline-4411\nfound nextline-4411\n";
    std::fs::write(logs.join("cymatix-other.log"), &log).unwrap();
    // The beginning of this one is further up than the lines that are told.
    let mut long = String::from("-----BEGIN PRIVATE KEY-----\n");
    (0..300).for_each(|_| long += "bG9uZ2tleWxpbmU=\n");
    long += "-----END PRIVATE KEY-----\nafter three\n";
    (0..250).for_each(|n| long += &format!("line {n}\n"));
    std::fs::write(logs.join("cymatix-long.log"), &long).unwrap();

    let made = make(&place, &["--full", "--no-network"]);
    let secrets = [
        "c3RhcnRpc2N1dG9mZg",
        "bWlkZGxlb2ZrZXk",
        "bGFzdGxpbmU",
        "bG9uZ2tleWxpbmU",
        "nextline-4411",
    ];
    holds_none(&made.text, &secrets);
    let ends = made.report["full"]["ends_of_the_logs"].as_array().unwrap();
    let lines = |at: usize| ends[at]["lines"].as_array().unwrap();
    assert_eq!(ends.len(), 3);
    assert_eq!((lines(0).len(), &lines(0)[199]), (200, &json!("line 249")));
    for line in ["after one", "after two"] {
        assert!(lines(1).contains(&json!(line)), "{:?}", lines(1));
    }
}

#[test]
fn a_server_elsewhere_is_only_asked_when_it_is_named() {
    let place = Place::new("");
    let far = "http://elsewhere.invalid:11437";
    let path = place.dir.join("far.json");
    let run = |args: &[&str]| {
        let done = place
            .command(args)
            .env("CYMATIX_STATUS_URL", far)
            .output()
            .unwrap();
        assert!(done.status.success(), "{}", text(&done.stderr));
        text(&done.stdout)
    };
    let report = |more: &[&str]| -> Value {
        let _ = std::fs::remove_file(&path);
        let shown = path.display().to_string();
        run(&[&["report", "--out", &shown], more].concat());
        serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap()
    };
    let problem = "it is on another computer, so it is only asked when --url names it";
    assert_eq!(
        report(&[])["server"],
        json!({"asked": false, "problem": problem})
    );
    let named = report(&["--url", far]);
    assert_eq!(named["server"], json!({"asked": true, "answers": false}));

    let status: Value = serde_json::from_str(&run(&["trace", "status", "--json"])).unwrap();
    assert_eq!(status["server"], json!({"is_on_another_computer": true}));
    for args in [["trace", "status"], ["trace", "off"]] {
        let out = run(&args);
        assert!(out.contains("on another computer"), "{out}");
    }
}

#[test]
fn a_metadata_trace_needs_the_question_for_a_full_report() {
    let place = planted("level = \"metadata\"");
    let server = place.serve(&[]);
    let answer = server
        .ask("/context", TOKEN, Some(json!({"query": QUESTION})))
        .1;
    let id = answer[0]["packet_id"].as_str().unwrap().to_string();
    server.stop(TOKEN);
    let made = make(&place, &[&id, "--full", "--no-network"]);
    assert_eq!(made.report["full"]["question"], Value::Null);
    assert_eq!(made.report["full"]["asked_again"], Value::Null);
    assert!(made.err.contains("--question"), "{}", made.err);
    for (question, is_it) in [(QUESTION, true), ("something else", false)] {
        let args = [&id, "--full", "--no-network", "--question", question];
        let made = make(&place, &args);
        let full = &made.report["full"];
        assert_eq!(full["question_is_the_recorded_one"], is_it);
        assert_eq!(full["same_documents_as_recorded"], is_it);
    }
}

fn files(folder: &Path) -> Vec<(PathBuf, u64)> {
    let mut found = Vec::new();
    for entry in std::fs::read_dir(folder).into_iter().flatten().flatten() {
        match entry.path() {
            path if path.is_dir() => found.extend(files(&path)),
            path => found.push((path, entry.metadata().unwrap().len())),
        }
    }
    found.sort();
    found
}

#[test]
fn a_report_changes_nothing_and_works_where_nothing_is() {
    let place = Place::new("");
    std::fs::remove_file(&place.store).unwrap();
    std::fs::write(&place.settings, "[server\nadmin_token = 'planted-xyz'").unwrap();
    let before = files(&place.dir);
    let made = make(&place, &["01ARZ3NDEKTSV4RRFFQ69G5FAV", "--no-network"]);
    assert_eq!(made.report["settings"]["problem"], "not valid TOML");
    let unknown = "unknown, as the settings cannot be used";
    assert_eq!(made.report["store"]["problem"], unknown);
    assert!(!made.text.contains("planted-xyz"));
    assert!(made.err.contains("no trace was read"));
    std::fs::remove_file(&made.path).unwrap();
    assert_eq!(files(&place.dir), before);
    std::fs::write(&place.settings, "").unwrap();
    let made = make(&place, &["01ARZ3NDEKTSV4RRFFQ69G5FAV", "--no-network"]);
    assert_eq!(made.report["store"]["problem"], "there is no store");
    assert!(made.err.contains("no record of this packet"));
    assert_eq!(files(&place.dir).len(), before.len() + 1);

    // What is there is not written over.
    let taken = place.dir.join("taken.json");
    std::fs::write(&taken, "mine").unwrap();
    let shown = taken.display().to_string();
    let done = place.run(&["report", "--no-network", "--out", &shown]);
    assert!(!done.status.success());
    assert_eq!(std::fs::read_to_string(&taken).unwrap(), "mine");
    // Private things are only for a full report.
    for args in [["--expected", "x"], ["--answer", "x"], ["--question", "x"]] {
        let done = place.run(&["report", "--no-network", args[0], args[1]]);
        assert_eq!(done.status.code(), Some(2), "{args:?}");
    }
}

#[test]
fn a_full_report_leaves_the_store_alone() {
    let place = planted("level = \"full\"");
    let id = asked(&place);
    // SQLite's own notes come and go with every reader.
    let there = || {
        let mut there = files(&place.project);
        there.retain(|(path, _)| {
            let name = path.to_string_lossy();
            !name.ends_with("-shm") && !name.ends_with("-wal")
        });
        there
    };
    let store = || std::fs::read(&place.store).unwrap();
    let before = (there(), store());
    make(&place, &[&id, "--full", "--no-network"]);
    assert!((there(), store()) == before);
}
