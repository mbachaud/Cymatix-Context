//! `POST /ingest`. The rows it leaves are compared with Python's by
//! `scripts/parity/write_check.py`.

mod common;

use std::time::{Duration, Instant};

use serde_json::{json, Value};

use common::{start, start_with, Running, ENV};

fn ingest(server: &Running, body: &Value) -> (u16, Value) {
    let reply = server.post("/ingest", body.to_string().as_bytes());
    (reply.status, reply.json())
}

fn finds(server: &Running, query: &str, party: &str) -> String {
    let body = json!({"query": query, "party_id": party, "ignore_delivered": true});
    server
        .post("/context/packet", body.to_string().as_bytes())
        .body
}

#[test]
fn refused_requests_say_why() {
    let server = start();
    for (body, want) in [
        ("{bad", "Request body must be valid JSON"),
        ("", "Request body must be valid JSON"),
        ("[1]", "Request body must be a JSON object"),
        ("{}", "No content provided"),
        (r#"{"content": " \n"}"#, "No content provided"),
        (r#"{"content": 5}"#, "content must be a string"),
        (r#"{"content": null}"#, "content must be a string"),
        (r#"{"content": "a\u0000b"}"#, "content contains NULL bytes"),
        (
            r#"{"content": "a", "participant_id": "nobody"}"#,
            "The caller's identity does not lead to a party",
        ),
    ] {
        let reply = server.post("/ingest", body.as_bytes());
        assert_eq!(reply.status, 400, "{body}");
        let error = reply.json()["error"].as_str().unwrap().to_string();
        assert!(error.starts_with(want), "{body}: {error}");
    }
    for metadata in [
        json!([1]),
        json!("x"),
        json!({"path": 5}),
        json!({"domains": 5}),
    ] {
        let (status, reply) = ingest(&server, &json!({"content": "a", "metadata": metadata}));
        assert_eq!(status, 422, "{metadata}");
        assert!(reply["error"]
            .as_str()
            .unwrap()
            .starts_with("Ingest failed: "));
        assert_eq!(
            (&reply["count"], &reply["gene_ids"]),
            (&json!(0), &json!([]))
        );
    }
    assert_eq!(server.get("/ingest", "").status, 405);
}

#[test]
fn an_ingest_belongs_to_its_party() {
    let server = start();
    let text = "The zanzibar quokka ledger lists seventeen ferry crossings of the Quokka Line.";
    let query = "zanzibar quokka ferry crossings";
    let (status, ann) = ingest(&server, &json!({"content": text, "party_id": " Ann "}));
    assert_eq!(
        (status, &ann["count"], &ann["attributed"]),
        (200, &json!(1), &json!(1))
    );
    let id = ann["gene_ids"][0].as_str().unwrap();
    assert!(finds(&server, query, "ann").contains(id));
    assert!(!finds(&server, query, "bob").contains(id));

    // Nobody named, and not filled in: everybody finds it.
    let shared = json!({"content": format!("{text} Shared."), "local_federation": false});
    let (_, shared) = ingest(&server, &shared);
    assert_eq!(shared.get("attributed"), None);
    let id = shared["gene_ids"][0].as_str().unwrap();
    for party in ["ann", "bob"] {
        assert!(finds(&server, query, party).contains(id), "{party}");
    }
}

#[test]
fn the_token_guards_it() {
    let server = start_with("admin_token = 'hush'", &ENV);
    let body = br#"{"content": "a note"}"#;
    assert_eq!(server.post("/ingest", body).status, 401);
}

#[test]
fn questions_are_answered_while_a_long_text_is_tagged() {
    let server = start();
    let line = "Ada Lovelace moved the redis cache to sqlite at port = 6379 on Tuesday. ";
    let long = json!({"content": format!("{line}\n\n").repeat(40_000), "metadata": {"path": "/x/long.md"}});
    std::thread::scope(|scope| {
        let ingesting = scope.spawn(|| {
            let started = Instant::now();
            assert_eq!(ingest(&server, &long).0, 200);
            started.elapsed()
        });
        let mut slowest = Duration::ZERO;
        let mut asked = 0;
        while !ingesting.is_finished() {
            let started = Instant::now();
            let body = json!({"query": format!("cache eviction {asked}")}).to_string();
            assert_eq!(server.post("/context", body.as_bytes()).status, 200);
            slowest = slowest.max(started.elapsed());
            asked += 1;
        }
        let took = ingesting.join().unwrap();
        assert!(
            asked > 3 && slowest < took / 2,
            "{asked} asked, {slowest:?} of {took:?}"
        );
    });
}

#[test]
fn a_read_only_server_says_so() {
    let server = common::start_read_only();
    let (status, reply) = ingest(&server, &json!({"content": "a note"}));
    assert_eq!(status, 409);
    assert!(reply["error"].as_str().unwrap().contains("read-only"));
}

fn delivered(server: &Running, query: &str, party: &str) -> Vec<String> {
    let mut body = json!({"query": query, "ignore_delivered": true});
    if !party.is_empty() {
        body["party_id"] = party.into();
    }
    let reply = server.post("/context/packet", body.to_string().as_bytes());
    let found = &reply.json()["delivery"]["delivered_gene_ids"];
    let ids = found.as_array().cloned().unwrap_or_default();
    ids.iter().map(|id| id.as_str().unwrap().into()).collect()
}

fn paper(salary: &str, source: &str) -> Value {
    let text = format!(
        "Personnel file of Oona Thistlewood. The monthly salary of Oona Thistlewood is {salary}."
    );
    json!({"content": text, "metadata": {"source_id": source}, "local_federation": false})
}

fn first(reply: &Value) -> String {
    reply["gene_ids"][0].as_str().unwrap().to_string()
}

const SALARY: &str = "monthly salary of Oona Thistlewood";

#[test]
fn a_text_sent_again_leaves_the_old_one_unless_it_supersedes() {
    let server = start();
    let (_, old) = ingest(&server, &paper("$4,000", "hr/oona.md"));
    let (_, new) = ingest(&server, &paper("$4,400", "hr/oona.md"));
    assert_eq!(new.get("superseded"), None);
    let found = delivered(&server, SALARY, "");
    assert!(found.contains(&first(&old)) && found.contains(&first(&new)));

    let mut third = paper("$4,900", "hr/oona.md");
    third["supersede"] = true.into();
    let (status, third) = ingest(&server, &third);
    assert_eq!(status, 200);
    let mut hidden: Vec<String> = serde_json::from_value(third["superseded"].clone()).unwrap();
    hidden.sort();
    let mut both = vec![first(&old), first(&new)];
    both.sort();
    assert_eq!(hidden, both);
    let found = delivered(&server, SALARY, "");
    assert!(found.contains(&first(&third)));
    assert!(!found.contains(&first(&old)) && !found.contains(&first(&new)));

    // The old text is kept and the new one says what it replaces.
    let (status, kept) = server.read(&format!("/documents/{}", first(&old)));
    assert_eq!(status, 200);
    assert!(kept.to_string().contains("$4,000"));
    let (_, current) = server.read(&format!("/documents/{}", first(&third)));
    let replaced = current["supersedes"].as_str().unwrap().to_string();
    assert!(both.contains(&replaced));
}

#[test]
fn superseding_needs_a_source_and_touches_no_other() {
    let server = start();
    let (status, reply) = ingest(&server, &json!({"content": "a note", "supersede": true}));
    assert_eq!(status, 422);
    assert!(reply["error"].as_str().unwrap().contains("supersede needs"));

    let (_, other) = ingest(&server, &paper("$3,000", "hr/other.md"));
    let mut new = paper("$3,300", "hr/oona.md");
    new["supersede"] = true.into();
    let (_, new) = ingest(&server, &new);
    assert_eq!(new["superseded"], json!([]));
    assert!(delivered(&server, SALARY, "").contains(&first(&other)));

    // The same text once more hides nothing, least of all itself.
    let mut again = paper("$3,300", "hr/oona.md");
    again["supersede"] = true.into();
    let (_, again) = ingest(&server, &again);
    assert_eq!(
        (first(&again), &again["superseded"]),
        (first(&new), &json!([]))
    );
    assert!(delivered(&server, SALARY, "").contains(&first(&new)));
}

#[test]
fn a_text_that_comes_back_is_current_again() {
    let server = start();
    let send = |salary: &str| {
        let mut body = paper(salary, "hr/oona.md");
        body["supersede"] = true.into();
        ingest(&server, &body).1
    };
    let a = send("$4,000");
    let b = send("$4,400");
    assert_eq!(b["superseded"], json!([first(&a)]));
    let back = send("$4,000");
    assert_eq!(
        (first(&back), &back["superseded"]),
        (first(&a), &json!([first(&b)]))
    );
    let found = delivered(&server, SALARY, "");
    assert!(found.contains(&first(&a)) && !found.contains(&first(&b)));
    let (_, hidden) = server.read(&format!("/documents/{}", first(&b)));
    assert_eq!(hidden["supersedes"], Value::Null);
    let (_, current) = server.read(&format!("/documents/{}", first(&a)));
    assert_eq!(current["supersedes"], json!(first(&b)));
    // The answer does not call the current text replaced.
    let body = json!({"query": SALARY, "ignore_delivered": true});
    let reply = server.post("/context/packet", body.to_string().as_bytes());
    assert_ne!(reply.json()["miss"]["reason"], json!("superseded"));
}

#[test]
fn a_party_supersedes_only_its_own() {
    let server = start();
    let of = |party: &str, salary: &str, supersede: bool| {
        let mut body = paper(salary, "hr/oona.md");
        body.as_object_mut().unwrap().remove("local_federation");
        body["party_id"] = party.into();
        body["supersede"] = supersede.into();
        ingest(&server, &body).1
    };
    let (_, nobodys) = ingest(&server, &paper("$1,000", "hr/oona.md"));
    let ann = of("ann", "$4,000", false);
    let bob = of("bob", "$4,000", false);
    let new = of("ann", "$4,400", true);
    assert_eq!(new["superseded"], json!([first(&ann)]));
    let anns = delivered(&server, SALARY, "ann");
    assert!(anns.contains(&first(&new)) && !anns.contains(&first(&ann)));
    assert!(delivered(&server, SALARY, "bob").contains(&first(&bob)));
    assert!(delivered(&server, SALARY, "").contains(&first(&nobodys)));

    // Without a party only what nobody owns is replaced.
    let mut shared = paper("$1,100", "hr/oona.md");
    shared["supersede"] = true.into();
    let (_, shared) = ingest(&server, &shared);
    assert_eq!(shared["superseded"], json!([first(&nobodys)]));
    assert!(delivered(&server, SALARY, "bob").contains(&first(&bob)));
    assert!(delivered(&server, SALARY, "ann").contains(&first(&new)));
}

#[test]
fn a_long_text_is_superseded_with_all_its_blocks() {
    let server = start();
    let long = |word: &str| {
        let block = |n: usize| {
            let lines: Vec<String> = (0..40)
                .map(|m| {
                    format!(
                        "On day {m} the {word} ledger of harbour {n} lists crane {} at berth {} \
                         with {} containers for vessel number {}.",
                        n * 40 + m,
                        m * 7 + n,
                        m * 13 + 5,
                        n * 100 + m
                    )
                })
                .collect();
            format!("## Part {n}\n\n{}", lines.join("\n"))
        };
        let text: Vec<String> = (0..6).map(block).collect();
        json!({"content": text.join("\n\n"), "metadata": {"source_id": "port/ledger.md"},
               "supersede": true, "local_federation": false})
    };
    let (_, old) = ingest(&server, &long("vermilion"));
    assert!(old["count"].as_u64().unwrap() >= 2, "{old}");
    let (_, new) = ingest(&server, &long("cerulean"));
    let hidden: Vec<String> = serde_json::from_value(new["superseded"].clone()).unwrap();
    let ids = |reply: &Value| -> Vec<String> {
        serde_json::from_value(reply["gene_ids"].clone()).unwrap()
    };
    let (old, new) = (ids(&old), ids(&new));
    assert!(!hidden.is_empty() && hidden.iter().all(|id| old.contains(id)));
    let found = delivered(&server, "vermilion ledger harbour crane", "");
    // A block both texts have stays; every other old one is out of reach.
    for id in old.iter().filter(|id| !new.contains(id)) {
        let (_, kept) = server.read(&format!("/documents/{id}"));
        assert_eq!(kept["chromatin"], json!(2), "{id}");
        assert!(!found.contains(id));
    }
    let found = delivered(&server, "cerulean ledger harbour crane", "");
    assert!(new.iter().any(|id| found.contains(id)));
}

fn filed(salary: &str, supersede: Option<bool>) -> Value {
    let mut body = paper(salary, "unused");
    body["metadata"] = json!({"path": "hr/oona.md"});
    if let Some(supersede) = supersede {
        body["supersede"] = supersede.into();
    }
    body
}

#[test]
fn a_text_with_a_path_supersedes_unasked_and_one_with_a_source_id_does_not() {
    let server = start();
    let (_, old) = ingest(&server, &filed("$4,000", None));
    assert_eq!(old.get("superseded"), None);
    let (_, new) = ingest(&server, &filed("$4,400", None));
    assert_eq!(new["superseded"], json!([first(&old)]));
    let found = delivered(&server, SALARY, "");
    assert!(found.contains(&first(&new)) && !found.contains(&first(&old)));

    // Said not to: both stay.
    let (_, third) = ingest(&server, &filed("$4,900", Some(false)));
    assert_eq!(third.get("superseded"), None);
    let found = delivered(&server, SALARY, "");
    assert!(found.contains(&first(&new)) && found.contains(&first(&third)));

    // A source_id may stand for many texts, notes for one: they stay side by side.
    let note = |text: &str| {
        let text = format!("Note on the quokka ferry: {text}.");
        json!({"content": text, "metadata": {"source_id": "notes"}, "local_federation": false})
    };
    let (_, one) = ingest(&server, &note("the pier opens at seven"));
    let (_, two) = ingest(&server, &note("the pier closes at nine"));
    assert_eq!((one.get("superseded"), two.get("superseded")), (None, None));
    let found = delivered(&server, "quokka ferry pier", "");
    assert!(found.contains(&first(&one)) && found.contains(&first(&two)));
}

#[test]
fn the_setting_turns_superseding_by_path_off() {
    let server = start_with("[ingestion]\nsupersede_same_path = false", &ENV);
    let (_, old) = ingest(&server, &filed("$4,000", None));
    let (_, new) = ingest(&server, &filed("$4,400", None));
    assert_eq!(new.get("superseded"), None);
    let found = delivered(&server, SALARY, "");
    assert!(found.contains(&first(&new)) && found.contains(&first(&old)));
    let (_, third) = ingest(&server, &filed("$4,900", Some(true)));
    assert_eq!(third["superseded"].as_array().unwrap().len(), 2);
}
