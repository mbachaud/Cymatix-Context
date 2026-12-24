//! Participants and human-in-the-loop events over HTTP.

mod common;

use serde_json::{json, Value};

use common::{open_as, running, scratch, start, Running, ENV};

fn register(server: &Running, handle: &str) -> String {
    let (status, body) = server.tell(
        "/sessions/register",
        json!({"party_id": "party", "handle": handle}),
    );
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["heartbeat_interval_s"], 30.0);
    assert_eq!(body["ttl_s"], 120.0);
    body["participant_id"].as_str().unwrap().to_string()
}

#[test]
fn a_participant_registers_and_is_listed() {
    let server = start();
    let id = register(&server, "ada");
    let (status, body) = server.tell(&format!("/sessions/{id}/heartbeat"), json!({}));
    let want = json!({"ok": true, "ttl_remaining_s": 120.0, "status": "active",
                      "presence_gene_id": null});
    assert_eq!((status, body), (200, want));
    // A heartbeat needs no body at all.
    let beat = server.post(&format!("/sessions/{id}/heartbeat"), b"");
    assert_eq!(beat.status, 200);
    let announce = format!("/sessions/{id}/announce");
    let (status, body) = server.tell(&announce, json!({"model_id": "m", "ide_override": "zed"}));
    assert_eq!((status, body), (200, json!({"ok": true})));
    let (_, all) = server.read("/sessions?party_id=party");
    assert_eq!(all["count"], 1);
    let ada = &all["participants"][0];
    assert_eq!(ada["model_id"], "m");
    assert_eq!(ada["ide_detection_via"], "agent_override");
    assert_eq!(server.read("/sessions?status=idle").1["count"], 0);
}

#[test]
fn each_mistake_is_explained() {
    let server = start();
    let id = register(&server, "ada");
    let announce = format!("/sessions/{id}/announce");
    let detail = |text: &str| json!({ "detail": text });
    let error = |text: &str| json!({ "error": text });
    let long = "party_id/handle contain NULL bytes (binary payload declared as text). \
                Base64-encode binary content before POSTing.";
    let nobody = "Event not written -- unknown participant_id and no party_id provided, or \
                  participant_id not registered.";
    let cases: Vec<(&str, Value, u16, Value)> = vec![
        (
            "/sessions/register",
            json!({"handle": "ada"}),
            400,
            detail("party_id and handle are required"),
        ),
        (
            "/sessions/register",
            json!({"party_id": 7, "handle": "ada"}),
            400,
            detail("party_id and handle must be strings"),
        ),
        (
            "/sessions/register",
            json!({"party_id": "a\u{0}bc", "handle": "ada"}),
            400,
            detail(long),
        ),
        (
            "/sessions/register",
            json!({"party_id": "  ", "handle": "ada"}),
            400,
            detail("party_id and handle must be non-empty"),
        ),
        (
            "/sessions/register",
            json!({"party_id": "éé", "handle": "ada"}),
            400,
            detail("party_id and handle must be at least 3 characters"),
        ),
        (
            &announce,
            json!({"model_id": 1}),
            400,
            detail("model_id must be a string"),
        ),
        (
            &announce,
            json!({"ide_override": []}),
            400,
            detail("ide_override must be a string"),
        ),
        (
            "/sessions/nobody/heartbeat",
            json!({}),
            404,
            error("Unknown participant_id -- please re-register"),
        ),
        (
            "/hitl/emit",
            json!({}),
            400,
            error("pause_type is required"),
        ),
        (
            "/hitl/emit",
            json!({"pause_type": "other"}),
            400,
            error(nobody),
        ),
        (
            "/hitl/emit",
            json!({"pause_type": "other", "participant_id": "x", "party_id": "p"}),
            400,
            error(nobody),
        ),
    ];
    for (path, body, status, want) in cases {
        assert_eq!(
            server.tell(path, body.clone()),
            (status, want),
            "{path} {body}"
        );
    }
    for path in ["/sessions/register", &announce, "/hitl/emit"] {
        let reply = server.post(path, b"{nonsense");
        assert_eq!(
            (reply.status, reply.json()),
            (400, error("Invalid JSON body")),
            "{path}"
        );
    }
    assert_eq!(server.get("/hitl/recent?limit=x", "").status, 422);
    assert_eq!(server.get("/hitl/recent?since=x", "").status, 422);
}

#[test]
fn events_are_listed_newest_first() {
    let server = start();
    let id = register(&server, "ada");
    for n in 0..3 {
        let event = json!({"participant_id": id, "pause_type": "rollback_confirm",
                           "task_context": format!("event {n}"), "metadata": {"n": n}});
        let (status, body) = server.tell("/hitl/emit", event);
        assert_eq!((status, &body["ok"]), (200, &json!(true)));
        assert_eq!(body["event_id"].as_str().unwrap().len(), 32);
    }
    let (_, all) = server.read("/hitl/recent?pause_type=rollback_confirm&limit=0");
    assert_eq!(all["count"], 1, "a limit is at least 1");
    let (_, all) = server.read("/hitl/recent?party_id=party");
    assert_eq!(all["count"], 3);
    assert_eq!(all["events"][0]["operator_risk_keywords"], json!([]));
    assert_eq!(server.read("/hitl/recent?until=5").1["count"], 0);
}

#[test]
fn a_presence_note_can_be_found() {
    let server = start();
    let id = register(&server, "ada");
    let beat = format!("/sessions/{id}/heartbeat");
    for focus in ["taming the quokka", "feeding the numbat"] {
        let note = json!({"handle": "ada", "current_focus": focus});
        let (status, body) = server.tell(&beat, note);
        assert_eq!(status, 200);
        assert_eq!(body["presence_gene_id"], format!("presence:{id}"));
    }
    let ask = |query: &str| {
        let (_, body) = server.tell("/context", json!({ "query": query }));
        body[0]["content"].to_string()
    };
    let found = ask("feeding numbat");
    assert!(
        found.contains("Last heartbeat: 2026-12-23 04:26:40 UTC"),
        "{found}"
    );
    assert!(
        !ask("taming quokka").contains("quokka"),
        "the old note is gone"
    );
}

#[test]
fn a_read_only_server_registers_nobody() {
    let dir = scratch();
    let server = open_as(true, &dir, "127.0.0.1", "", &ENV).unwrap();
    let server = running(server, dir);
    let request = json!({"party_id": "party", "handle": "ada"});
    let (status, body) = server.tell("/sessions/register", request);
    assert_eq!(
        (status, body),
        (403, json!({"error": "this server is read-only"}))
    );
    assert_eq!(server.read("/sessions").0, 200);
}
