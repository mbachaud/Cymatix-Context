//! Who is working with the store. Whole tables against Python's:
//! `scripts/parity/write_check.py`.

mod common;

use cymatix_core::registry::{
    attribute, emit, ensure_party, heartbeat, participants, register, status, sweep, Attribution,
    Filter, NewEvent, NewParticipant,
};
use rusqlite::Connection;
use serde_json::{json, Value};

use common::{TempDir, NOW};

fn store(dir: &TempDir) -> Connection {
    let db = Connection::open(dir.copy_fixture("store")).unwrap();
    db.pragma_update(None, "foreign_keys", "OFF").unwrap();
    db
}

fn person(handle: &str) -> NewParticipant {
    NewParticipant {
        party: "party".into(),
        handle: handle.into(),
        ..NewParticipant::default()
    }
}

fn belongs(participant: Option<&str>) -> Attribution<'_> {
    Attribution {
        party: "party",
        participant,
        ..Attribution::default()
    }
}

fn one(db: &Connection, sql: &str) -> Option<String> {
    db.query_row(sql, [], |r| r.get(0)).unwrap()
}

const DAY: f64 = 86400.0;

#[test]
fn status_ages_from_active_to_gone() {
    for (age, want) in [
        (-5.0, "active"),
        (120.0, "active"),
        (120.5, "idle"),
        (240.0, "idle"),
        (241.0, "stale"),
        (DAY, "stale"),
        (DAY + 1.0, "gone"),
    ] {
        assert_eq!(status(NOW - age, NOW), want, "{age}");
    }
}

#[test]
fn ids_are_random_and_look_like_pythons() {
    let dir = TempDir::new("registry");
    let mut db = store(&dir);
    let tx = db.transaction().unwrap();
    let a = register(&tx, &person("ada"), NOW).unwrap();
    let b = register(&tx, &person("ada"), NOW).unwrap();
    assert_ne!(a, b);
    for id in [a, b] {
        assert!(id.len() == 32 && id.bytes().all(|c| c.is_ascii_hexdigit()));
        assert_eq!(id.as_bytes()[12], b'4', "a uuid4: {id}");
    }
}

#[test]
fn sweep_keeps_the_party_of_a_deleted_participant() {
    let dir = TempDir::new("registry");
    let mut db = store(&dir);
    let tx = db.transaction().unwrap();
    let old = register(&tx, &person("old"), NOW - 9.0 * DAY).unwrap();
    let away = register(&tx, &person("away"), NOW - 2.0 * DAY).unwrap();
    let here = register(&tx, &person("here"), NOW - 10.0).unwrap();
    attribute(&tx, "doc", &belongs(Some(&old)), NOW - 9.0 * DAY).unwrap();
    let event = NewEvent {
        participant: Some(old.clone()),
        pause_type: "other".into(),
        ..NewEvent::default()
    };
    assert!(emit(&tx, &event, NOW - 9.0 * DAY).unwrap().is_some());

    sweep(&tx, NOW).unwrap();
    tx.commit().unwrap();
    let left = participants(
        &db,
        &Filter {
            status: "all",
            ..Filter::default()
        },
        NOW,
    )
    .unwrap();
    let ids: Vec<&str> = left
        .iter()
        .map(|p| p["participant_id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, [&here, &away]);
    let stored = format!("SELECT status FROM participants WHERE participant_id = '{away}'");
    assert_eq!(one(&db, &stored).unwrap(), "gone");
    for table in ["gene_attribution", "hitl_events"] {
        let participant = format!("SELECT participant_id FROM {table}");
        assert_eq!(one(&db, &participant), None, "{table}");
        let party = format!("SELECT party_id FROM {table}");
        assert_eq!(one(&db, &party).unwrap(), "party", "{table}");
    }
}

#[test]
fn a_document_gets_the_org_of_its_party() {
    let dir = TempDir::new("registry");
    let mut db = store(&dir);
    let tx = db.transaction().unwrap();
    ensure_party(&tx, "party", NOW).unwrap();
    ensure_party(&tx, "party", NOW + 5.0).unwrap();
    attribute(&tx, "a", &belongs(None), NOW).unwrap();
    tx.execute("UPDATE parties SET org_id = 'acme'", [])
        .unwrap();
    attribute(&tx, "b", &belongs(None), NOW).unwrap();
    let org = |id: &str| {
        one(
            &tx,
            &format!("SELECT org_id FROM gene_attribution WHERE gene_id = '{id}'"),
        )
    };
    assert_eq!(org("a").unwrap(), "local");
    assert_eq!(org("b").unwrap(), "acme");
    assert_eq!(one(&tx, "SELECT COUNT(*) || '' FROM parties").unwrap(), "1");
}

#[test]
fn activity_counts_as_a_heartbeat() {
    let dir = TempDir::new("registry");
    let mut db = store(&dir);
    let tx = db.transaction().unwrap();
    let id = register(&tx, &person("ada"), NOW).unwrap();
    let seen = |at: f64| {
        let list = participants(
            &tx,
            &Filter {
                status: "all",
                ..Filter::default()
            },
            at,
        )
        .unwrap();
        list[0]["last_seen_s_ago"].as_f64().unwrap()
    };
    assert_eq!(seen(NOW + 30.04), 30.0);
    attribute(&tx, "doc", &belongs(Some(&id)), NOW + 40.0).unwrap();
    assert_eq!(seen(NOW + 50.0), 10.0);
    assert!(heartbeat(&tx, &id, NOW + 60.0).unwrap());
    assert_eq!(seen(NOW + 60.0), 0.0);
    assert!(!heartbeat(&tx, "nobody", NOW).unwrap());
}

#[test]
fn an_event_needs_somebody() {
    let dir = TempDir::new("registry");
    let mut db = store(&dir);
    let tx = db.transaction().unwrap();
    let mut event = NewEvent {
        pause_type: "a new kind".into(),
        ..NewEvent::default()
    };
    assert_eq!(emit(&tx, &event, NOW).unwrap(), None);
    event.participant = Some("nobody".into());
    event.party = Some("party".into());
    assert_eq!(emit(&tx, &event, NOW).unwrap(), None);
    event.participant = None;
    event.chat_signals = json!({"risk_keywords": []});
    event.metadata = Value::Null;
    assert!(emit(&tx, &event, NOW).unwrap().is_some());
    assert_eq!(
        one(&tx, "SELECT pause_type FROM hitl_events").unwrap(),
        "other"
    );
    assert_eq!(
        one(&tx, "SELECT operator_risk_keywords FROM hitl_events").unwrap(),
        "[]"
    );
}
