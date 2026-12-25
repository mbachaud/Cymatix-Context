//! What an engine tells somebody who may not see everything, and what it lets
//! them store and erase. The rules themselves are tested in `scope.rs`.

mod common;

use std::collections::BTreeSet;
use std::sync::Arc;

use cymatix_core::clock;
use cymatix_core::engine::{Access, Engine, Heard, NotIngested};
use cymatix_core::erase::Selection;
use cymatix_core::policy::{Changes, Incoming, Policy, Verdict};
use cymatix_core::principal::{Principal, Viewer};
use cymatix_core::registry::{register_for, NewParticipant};
use cymatix_core::scope::Scope;
use rusqlite::Connection;
use serde_json::{json, Map, Value};

use common::{config, TempDir};

fn fields(value: Value) -> Map<String, Value> {
    value.as_object().unwrap().clone()
}

fn engine(dir: &TempDir) -> Engine {
    let env = |name: &str| (name == "CYMATIX_TEST_NOW").then(|| "1798000000".to_string());
    let path = dir.copy_fixture("store-parties");
    let mut config = config();
    config.trace.enabled = false;
    Engine::open(
        &path,
        config,
        Access::ReadWrite,
        clock::from_env(&env),
        &env,
    )
    .unwrap()
}

fn somebody(principal: Value, scope: Value) -> Viewer {
    Viewer {
        principal: Some(Arc::new(Principal::read(&principal).unwrap())),
        scope: Some(Arc::new(Scope::read(&scope).unwrap())),
        has_scopes: true,
    }
}

fn party(name: &str) -> Viewer {
    somebody(
        json!({"subject": name, "org_id": "local", "party_id": name, "roles": ["member"]}),
        json!({"party_id": name, "allow_unattributed": false}),
    )
}

/// Every document id in an answer, wherever it stands.
fn ids_in(value: &Value, known: &BTreeSet<String>) -> BTreeSet<String> {
    let text = value.to_string();
    known
        .iter()
        .filter(|id| text.contains(*id))
        .cloned()
        .collect()
}

fn owners(engine: &Engine) -> Vec<(String, Option<String>)> {
    engine
        .read(|conn, _| {
            let sql = "SELECT g.gene_id, a.party_id FROM genes g LEFT JOIN gene_attribution a \
                       ON a.gene_id = g.gene_id ORDER BY 1";
            let mut find = conn.prepare(sql)?;
            let rows = find.query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?;
            Ok(rows.collect::<Result<_, _>>()?)
        })
        .unwrap()
}

const QUERY: &str = "handbook travel policy";

/// All that a caller can ask for documents.
fn answers(engine: &Engine, ids: &BTreeSet<String>) -> Vec<(String, Value)> {
    let body = |more: Value| {
        let mut body =
            fields(json!({"query": QUERY, "verbose": true, "read_only": true, "max_genes": 32}));
        body.extend(fields(more));
        body
    };
    let mut all = vec![
        (
            "context".to_string(),
            engine.context(&body(json!({})), false).unwrap().body,
        ),
        (
            "packet".into(),
            engine.packet(&body(json!({})), false).unwrap().body,
        ),
        (
            "mode".into(),
            engine
                .context(&body(json!({"response_mode": "packet"})), false)
                .unwrap()
                .body,
        ),
        (
            "plan".into(),
            engine.refresh_plan(&body(json!({}))).unwrap().body,
        ),
        (
            "fingerprint".into(),
            engine
                .fingerprint(&body(json!({"profile": "quality"})))
                .unwrap()
                .body,
        ),
        (
            "preview".into(),
            engine.preview(QUERY, "quality", 50, 0.0, None).unwrap(),
        ),
        (
            "chat".into(),
            engine
                .context_window(QUERY, "m", None, None)
                .unwrap()
                .text
                .into(),
        ),
    ];
    for id in ids {
        for direction in ["forward", "backward", "sideways"] {
            let mut found = engine.expand(id, direction, 50, None, None).unwrap();
            found["gene_id"] = Value::Null;
            all.push((format!("{direction} {id}"), found));
        }
    }
    all
}

#[test]
fn nothing_outside_the_scope_is_in_any_answer() {
    let dir = TempDir::new("viewer");
    let engine = engine(&dir);
    let owners = owners(&engine);
    let all: BTreeSet<String> = owners.iter().map(|(id, _)| id.clone()).collect();
    let own: BTreeSet<String> = owners
        .iter()
        .filter(|(_, owner)| owner.as_deref() == Some("party-b"))
        .map(|(id, _)| id.clone())
        .collect();
    let unlimited = answers(&engine, &all);
    assert!(
        !ids_in(&unlimited[4].1, &all).is_subset(&own),
        "else this proves nothing"
    );

    let limited = engine.seen_by(party("party-b"));
    let mut seen = BTreeSet::new();
    for (what, answer) in answers(&limited, &all) {
        let found = ids_in(&answer, &all);
        assert!(found.is_subset(&own), "{what}: {answer}");
        seen.extend(found);
    }
    assert!(!seen.is_empty());
    for (id, _) in &owners {
        let found = limited.document(id, None).unwrap();
        assert_eq!(found.is_some(), own.contains(id), "{id}");
        // Naming another party does not help.
        let found = limited.document(id, Some("party-c")).unwrap();
        assert_eq!(found.is_some(), own.contains(id), "{id}");
    }
    // One that is hidden and one that is not there get the same answer.
    let hidden = owners.iter().find(|(id, _)| !own.contains(id)).unwrap();
    let ask = |id: &str| {
        let mut found = limited.expand(id, "sideways", 5, None, None).unwrap();
        found["gene_id"] = Value::Null;
        found
    };
    assert_eq!(ask(&hidden.0), ask("no-such-id"));

    let nothing = engine.seen_by(somebody(json!({"subject": "x"}), json!({"deny_all": true})));
    for (what, answer) in answers(&nothing, &all) {
        assert_eq!(ids_in(&answer, &all), BTreeSet::new(), "{what}");
    }
}

fn owner_of(engine: &Engine, id: &str) -> (String, Option<String>) {
    engine
        .read(|conn, _| {
            let sql = "SELECT party_id, org_id FROM gene_attribution WHERE gene_id = ?";
            Ok(conn.query_row(sql, [id], |row| Ok((row.get(0)?, row.get(1)?)))?)
        })
        .unwrap()
}

fn store(engine: &Engine, text: &str, more: Value) -> Result<String, String> {
    let mut body = fields(json!({ "content": text }));
    body.extend(fields(more));
    match engine.ingest(&body) {
        Ok(done) => Ok(done["gene_ids"][0].as_str().unwrap().to_string()),
        Err(NotIngested::Refused(why)) => Err(why.into()),
        Err(NotIngested::Denied(why)) => Err(why),
        Err(other) => panic!("{other:?}"),
    }
}

#[test]
fn who_signed_in_stores_under_their_own_name() {
    let dir = TempDir::new("viewer-ingest");
    let engine = engine(&dir);
    let is = |id: Result<String, String>, party: &str, org: &str| {
        assert_eq!(
            owner_of(&engine, &id.unwrap()),
            (party.into(), Some(org.into()))
        );
    };
    let scope = json!({"org_id": "acme"});
    let member = engine.seen_by(somebody(
        json!({"subject": "Ann", "org_id": "acme", "party_id": "ann", "roles": ["member"]}),
        scope.clone(),
    ));
    is(
        store(
            &member,
            "The kiln fires at dawn.",
            json!({"party_id": "party-b", "org_id": "local"}),
        ),
        "ann",
        "acme",
    );
    let admin = engine.seen_by(somebody(
        json!({"subject": "Boss", "org_id": "acme", "roles": ["org_admin"]}),
        scope.clone(),
    ));
    is(
        store(
            &admin,
            "The boss counts the pots.",
            json!({"party_id": "ann"}),
        ),
        "ann",
        "acme",
    );
    is(
        store(&admin, "The boss counts the lids.", json!({})),
        "org:acme",
        "acme",
    );
    for (more, why) in [
        (
            json!({"party_id": "party-b"}),
            "party_id is not a party of the caller's org",
        ),
        (
            json!({"party_id": "new-party"}),
            "party_id is not a party of the caller's org",
        ),
        (
            json!({"org_id": "local"}),
            "org_admin may only ingest into its own org",
        ),
    ] {
        assert_eq!(store(&admin, "Not for me.", more), Err(why.into()));
    }
    let nobody = engine.seen_by(somebody(
        json!({"subject": "Eve", "party_id": "ann"}),
        scope,
    ));
    let why = "Authenticated principal lacks org_id for scoped ingest";
    assert_eq!(store(&nobody, "Whose is this?", json!({})), Err(why.into()));
    let global = Viewer {
        principal: Some(Arc::new(Principal::operator())),
        ..Viewer::default()
    };
    let global = engine.seen_by(global);
    is(
        store(
            &global,
            "The operator may.",
            json!({"party_id": "party-b", "org_id": "local"}),
        ),
        "party-b",
        "local",
    );
}

struct NoSecrets;

impl Policy for NoSecrets {
    fn decide(&self, incoming: &Incoming<'_>) -> Verdict {
        match incoming.content {
            text if text.contains("forbidden") => Verdict::Denied("not that".into()),
            text if text.contains("unclear") => Verdict::Unknown,
            text => Verdict::Allowed(Changes {
                content: text
                    .contains("4711")
                    .then(|| text.replace("4711", "[number]")),
                metadata: fields(json!({"looked_at": true})),
            }),
        }
    }
}

#[test]
fn a_policy_changes_or_refuses_what_is_stored() {
    let dir = TempDir::new("viewer-policy");
    let engine = engine(&dir).with_policy(Arc::new(NoSecrets));
    let id = store(
        &engine,
        "The safe opens with 4711.",
        json!({"metadata": {"path": "a.md"}}),
    )
    .unwrap();
    let document = engine.any_document(&id).unwrap().unwrap();
    assert_eq!(document["content"], "The safe opens with [number].");
    assert_eq!(document["promoter"]["metadata"]["looked_at"], true);
    assert_eq!(document["promoter"]["metadata"]["path"], "a.md");
    assert_eq!(
        store(&engine, "A forbidden text.", json!({})),
        Err("not that".into())
    );
    assert_eq!(
        store(&engine, "An unclear text.", json!({})),
        Err("Ingest policy check failed".into())
    );
    // Also for the copy that a caller gets.
    let somebody = engine.seen_by(party("party-b"));
    assert_eq!(
        store(&somebody, "A forbidden text.", json!({})),
        Err("not that".into())
    );
}

#[test]
fn erasing_leaves_nothing_in_the_store() {
    let dir = TempDir::new("viewer-erase");
    let engine = engine(&dir);
    let path = engine.store().path().to_path_buf();
    let long = "The heliotrope ledger names every quokka keeper. ".repeat(400);
    let mine = json!({"party_id": "party-b", "org_id": "local", "metadata": {"path": "ledger.md"}});
    let first = store(&engine, &long, mine).unwrap();
    let source = engine.any_document(&first).unwrap().unwrap()["source_id"].clone();
    let selection = Selection {
        source: Some(source.as_str().unwrap().into()),
        ..Selection::default()
    };
    let count = || engine.corpus_size().unwrap();
    let before = count();

    // Somebody else cannot, and is not told that there is something.
    let other = engine.seen_by(party("party-c"));
    assert_eq!(other.erase(&selection, false).unwrap().unwrap().matched, 0);
    let foreign = Selection {
        org: Some("acme".into()),
        ..selection.clone()
    };
    assert!(engine
        .seen_by(party("party-b"))
        .erase(&foreign, true)
        .unwrap()
        .is_err());
    let nothing = Selection::default();
    assert_eq!(engine.erase(&nothing, false).unwrap().unwrap().matched, 0);

    let tried = engine.erase(&selection, true).unwrap().unwrap();
    assert!(tried.matched > 1 && tried.deleted == 0 && tried.gene_ids.contains(&first));
    assert_eq!(count(), before);
    let done = engine
        .seen_by(party("party-b"))
        .erase(&selection, false)
        .unwrap()
        .unwrap();
    assert_eq!(done.gene_ids, tried.gene_ids);
    assert_eq!(done.deleted, done.matched + done.file_gene_ids.len());
    assert_eq!(count(), before - done.deleted as i64);
    engine.close();
    drop(engine);

    let db = Connection::open(&path).unwrap();
    db.execute_batch("INSERT INTO genes_fts(genes_fts, rank) VALUES ('integrity-check', 1)")
        .unwrap();
    let hits: i64 = db
        .query_row(
            "SELECT COUNT(*) FROM genes_fts WHERE genes_fts MATCH 'heliotrope'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(hits, 0);
    let tables: Vec<String> = db
        .prepare(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'genes_fts%'",
        )
        .unwrap()
        .query_map([], |r| r.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    for table in tables.iter().filter(|table| *table != "sidecar_delta") {
        let mut all = db.prepare(&format!("SELECT * FROM \"{table}\"")).unwrap();
        let width = all.column_count();
        let mut rows = all.query([]).unwrap();
        while let Some(row) = rows.next().unwrap() {
            for at in 0..width {
                let cell = format!("{:?}", row.get_ref(at).unwrap().as_str());
                assert!(
                    !cell.contains("heliotrope") && !cell.contains(&first),
                    "{table}: {cell}"
                );
            }
        }
    }
    drop(db);
    let bytes = std::fs::read(&path).unwrap();
    let text = String::from_utf8_lossy(&bytes);
    let text = text.to_lowercase();
    for words in ["quokka keeper", "heliotrope"] {
        assert!(!text.contains(words), "{words} is still in the file");
    }
}

/// Somebody of an organisation, whom no scope limits.
fn of_org(org: &str, party: Option<&str>) -> Viewer {
    let who = json!({"subject": "s", "org_id": org, "party_id": party, "roles": ["member"]});
    Viewer {
        principal: Some(Arc::new(Principal::read(&who).unwrap())),
        ..Viewer::default()
    }
}

#[test]
fn nobody_acts_for_another_organisation() {
    let dir = TempDir::new("viewer-org");
    let engine = engine(&dir);
    // Fuller than one line, or no search finds it.
    let text = "# Ultramarine kiln\n\nThe Acme kiln in Building 7 is painted ultramarine. Ann Keller \
                fires it at 1280 degrees every Tuesday; KILN_TIMEOUT = 45 and KILN_ZONE = \"north\". \
                The ultramarine glaze needs cobalt aluminate from the Rhine depot.";
    let handle = json!({"party_id": "acme-lab", "org_id": "acme", "participant_handle": "ann"});
    let id = store(&engine, text, handle).unwrap();
    let (acme, other) = (
        engine.seen_by(of_org("acme", None)),
        engine.seen_by(of_org("other", None)),
    );

    for named in [None, Some("acme-lab")] {
        assert_eq!(
            acme.recently_added("ann", named, None, 10).unwrap().len(),
            1
        );
        assert_eq!(
            other.recently_added("ann", named, None, 10).unwrap().len(),
            0,
            "{named:?}"
        );
    }
    // Naming a party is no way into it.
    assert!(acme.document(&id, Some("acme-lab")).unwrap().is_some());
    assert!(other.document(&id, Some("acme-lab")).unwrap().is_none());
    let ask =
        fields(json!({"query": "ultramarine kiln", "party_id": "acme-lab", "read_only": true}));
    let found = engine.fingerprint(&ask).unwrap().body;
    assert!(found.to_string().contains(&id), "unlimited: {found}");
    assert!(acme
        .fingerprint(&ask)
        .unwrap()
        .body
        .to_string()
        .contains(&id));
    assert!(!other
        .fingerprint(&ask)
        .unwrap()
        .body
        .to_string()
        .contains(&id));

    let sql = "SELECT participant_id FROM participants WHERE handle = 'ann'";
    let ann: String = engine
        .read(|conn, _| Ok(conn.query_row(sql, [], |r| r.get(0))?))
        .unwrap();
    let before = engine.corpus_size().unwrap();
    let note = fields(json!({"current_focus": "the ultramarine glaze"}));
    assert_eq!(other.heartbeat(&ann, &note).unwrap(), Heard::NotTheirs);
    assert_eq!(engine.corpus_size().unwrap(), before);
    assert!(matches!(
        acme.heartbeat(&ann, &note).unwrap(),
        Heard::Noted(Some(_))
    ));
    assert_eq!(other.heartbeat("nobody", &note).unwrap(), Heard::Unknown);
}

#[test]
fn saved_chats_and_notes_keep_to_the_policy() {
    let dir = TempDir::new("viewer-chats");
    let engine = engine(&dir).with_policy(Arc::new(NoSecrets));
    let register = fields(json!({"party_id": "party-b", "participant_handle": "bea"}));
    store(&engine, "Bea is here.", register.into()).unwrap();
    let count = |word: &str| -> i64 {
        let sql = "SELECT COUNT(*) FROM genes WHERE content LIKE ?";
        let word = format!("%{word}%");
        engine
            .read(|conn, _| Ok(conn.query_row(sql, [&word], |r| r.get(0))?))
            .unwrap()
    };
    engine.learn(
        "What is the forbidden word?".into(),
        "It is wolpertinger.".into(),
        None,
    );
    engine.learn(
        "Which word is it?".into(),
        "An unclear wolpertinger.".into(),
        None,
    );
    engine.learn(
        "How does the narwhal safe open?".into(),
        "The narwhal safe opens with 4711.".into(),
        None,
    );
    let until = std::time::Instant::now() + std::time::Duration::from_secs(10);
    while count("narwhal") == 0 {
        assert!(std::time::Instant::now() < until);
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    assert_eq!((count("wolpertinger"), count("4711")), (0, 0));

    let sql = "SELECT participant_id FROM participants WHERE handle = 'bea'";
    let bea: String = engine
        .read(|conn, _| Ok(conn.query_row(sql, [], |r| r.get(0))?))
        .unwrap();
    let say = |text: &str| {
        engine
            .heartbeat(&bea, &fields(json!({ "notes": text })))
            .unwrap()
    };
    assert_eq!(say("a forbidden note"), Heard::Denied("not that".into()));
    assert_eq!(
        say("code 4711"),
        Heard::Denied("Presence blocked by policy".into())
    );
    assert!(matches!(say("all is well"), Heard::Noted(Some(_))));
}

#[test]
fn what_belongs_to_nobody_in_particular_tells_other_organisations_nothing() {
    let dir = TempDir::new("viewer-shared");
    let engine = engine(&dir);
    let ann = json!({"party_id": "acme-lab", "org_id": "acme", "participant_handle": "ann",
                     "metadata": {"path": "shared.md"}});
    let id = store(&engine, "The acme kiln is ultramarine.", ann).unwrap();
    let (acme, other) = (
        engine.seen_by(of_org("acme", None)),
        engine.seen_by(of_org("other", None)),
    );
    let nobody = Viewer {
        principal: Some(Arc::new(
            Principal::read(&json!({"subject": "eve"})).unwrap(),
        )),
        ..Viewer::default()
    };

    // The note of somebody of an organisation is their party's.
    let sql = "SELECT participant_id FROM participants WHERE handle = 'ann'";
    let who: String = engine
        .read(|conn, _| Ok(conn.query_row(sql, [], |r| r.get(0))?))
        .unwrap();
    let note = fields(json!({"current_focus": "the glaze"}));
    let Heard::Noted(Some(note)) = acme.heartbeat(&who, &note).unwrap() else {
        panic!("no note");
    };
    assert_eq!(
        owner_of(&engine, &note),
        ("acme-lab".into(), Some("acme".into()))
    );
    assert!(other.document(&note, None).unwrap().is_none());

    // The log of questions does not say who asked.
    engine
        .context(&fields(json!({"query": QUERY})), false)
        .unwrap();
    let asked = |engine: &Engine| engine.health_history(5).unwrap()[0]["query"].clone();
    assert_eq!(asked(&engine), QUERY);
    assert_eq!(
        (asked(&acme), asked(&engine.seen_by(party("party-b")))),
        (Value::Null, Value::Null)
    );

    // Nor can anybody hide what is not theirs.
    let source = engine.any_document(&id).unwrap().unwrap()["source_id"]
        .as_str()
        .unwrap()
        .to_string();
    for stranger in [
        other,
        engine.seen_by(nobody),
        engine.seen_by(party("party-b")),
    ] {
        assert!(stranger.hide_source(source.clone()).unwrap().is_empty());
    }
    assert_eq!(acme.hide_source(source).unwrap(), [id]);
}

/// Signed in by a plugin that says nothing about a party, and no scopes.
fn member(org: Option<&str>) -> Viewer {
    let who = json!({"subject": "m", "org_id": org, "roles": ["member"]});
    Viewer {
        principal: Some(Arc::new(Principal::read(&who).unwrap())),
        ..Viewer::default()
    }
}

#[test]
fn organisations_share_no_party() {
    let dir = TempDir::new("viewer-parties");
    let engine = engine(&dir);
    let (a, b) = (
        engine.seen_by(member(Some("A-Corp"))),
        engine.seen_by(member(Some("b-corp"))),
    );
    let own = store(&a, "The secret of A is cobalt.", json!({})).unwrap();
    let secret = store(&b, "The secret of B is nickel.", json!({})).unwrap();
    // Names are folded in one place, so that they are the same everywhere.
    assert_eq!(
        owner_of(&engine, &own),
        ("org:a-corp".into(), Some("a-corp".into()))
    );
    assert_eq!(
        owner_of(&engine, &secret),
        ("org:b-corp".into(), Some("b-corp".into()))
    );
    assert!(a.document(&own, None).unwrap().is_some());
    let host = cymatix_core::party::host();
    for named in [
        None,
        Some("org:b-corp"),
        Some("b-corp"),
        Some("default"),
        host.as_deref(),
    ] {
        assert!(a.document(&secret, named).unwrap().is_none(), "{named:?}");
        assert!(b.document(&own, named).unwrap().is_none(), "{named:?}");
    }
    let of_a = Selection {
        org: Some("a-corp".into()),
        ..Selection::default()
    };
    assert_eq!(a.erase(&of_a, true).unwrap().unwrap().gene_ids, [own]);

    // Nor can one take the name of another, or one that others act as.
    let taken = |name: &str| {
        let new = NewParticipant {
            party: name.into(),
            handle: "mole".into(),
            ..NewParticipant::default()
        };
        let (bound, reserved) = (a.viewer().bound(), a.reserved_parties());
        engine
            .write(move |tx, now| register_for(tx, &new, (&bound, reserved.as_slice()), now))
            .unwrap()
            .is_err()
    };
    for name in [
        "org:b-corp",
        "org:c-corp",
        "ORG:C-Corp",
        "default",
        "parity-caller",
        "party-b",
    ] {
        assert!(taken(name), "{name}");
    }
    assert!(taken(&host.unwrap()));
    assert!(!taken("org:a-corp") && !taken("a-lab"));
}

#[test]
fn who_belongs_to_no_organisation_reads_and_stores_nothing() {
    let dir = TempDir::new("viewer-none");
    let engine = engine(&dir);
    let owners = owners(&engine);
    let all: BTreeSet<String> = owners.iter().map(|(id, _)| id.clone()).collect();
    let mut eve = member(None);
    for party in [None, Some("party-b")] {
        let who = json!({"subject": "eve", "party_id": party});
        eve.principal = Some(Arc::new(Principal::read(&who).unwrap()));
        let eve = engine.seen_by(eve.clone());
        for (what, answer) in answers(&eve, &all) {
            assert_eq!(ids_in(&answer, &all), BTreeSet::new(), "{party:?} {what}");
        }
        let why = "Authenticated principal lacks org_id";
        assert_eq!(store(&eve, "A text of nobody.", json!({})), Err(why.into()));
        eve.learn(
            "What does eve ask?".into(),
            "Nothing that is kept.".into(),
            None,
        );
    }
    std::thread::sleep(std::time::Duration::from_millis(200));
    let sql = "SELECT COUNT(*) FROM genes WHERE content LIKE '%does eve ask%'";
    let kept: i64 = engine
        .read(|conn, _| Ok(conn.query_row(sql, [], |r| r.get(0))?))
        .unwrap();
    assert_eq!(kept, 0);
}

#[test]
fn a_document_does_not_name_hidden_ones() {
    let dir = TempDir::new("viewer-links");
    let engine = engine(&dir);
    let owners = owners(&engine);
    let of = |party: Option<&str>| {
        owners
            .iter()
            .find(|(_, o)| o.as_deref() == party)
            .unwrap()
            .0
            .clone()
    };
    let (shared, own, foreign) = (of(None), of(Some("party-b")), of(Some("party-c")));
    let links = json!({"co_activated_with": [own, foreign], "recent_accesses": [1.0, 2.0],
                       "typed_co_activated": [{"gene_id": foreign, "relation": 1, "confidence": 1.0}]});
    let (id, links, other) = (shared.clone(), links.to_string(), foreign.clone());
    engine
        .write(move |tx, _| {
            Ok(tx.execute(
                "UPDATE genes SET epigenetics = ?, supersedes = ? WHERE gene_id = ?",
                (links, other, id),
            )?)
        })
        .unwrap();
    let whole = engine.any_document(&shared).unwrap().unwrap();
    assert!(
        whole.to_string().contains(&foreign),
        "else this proves nothing"
    );
    let limited = engine.seen_by(somebody(
        json!({"subject": "b", "org_id": "local", "party_id": "party-b"}),
        json!({"party_id": "party-b"}),
    ));
    let shown = limited.document(&shared, None).unwrap().unwrap();
    assert!(!shown.to_string().contains(&foreign), "{shown}");
    assert_eq!(shown["epigenetics"]["co_activated_with"], json!([own]));
    assert_eq!(shown["epigenetics"]["recent_accesses"], json!([]));
}

/// The same, which looks at source files to tell how fresh a document is.
fn by_source(engine: &Engine) -> Engine {
    let mut config = engine.config().clone();
    config.context.freshness_basis = "source".into();
    engine.with_config(config, &|_| None).unwrap()
}

/// The time a file was changed would tell a remote caller that it is there.
#[test]
fn a_remote_caller_cannot_look_for_files() {
    let dir = TempDir::new("viewer-files");
    let engine = by_source(&engine(&dir));
    let there = dir.path("private.txt");
    std::fs::write(&there, "x").unwrap();
    let (a, text) = (
        engine.seen_by(member(Some("acme"))),
        "The Zanzibar ledger, volume",
    );
    let reason = |path: &std::path::Path, n: u32| {
        let text = format!("# Zanzibar {n}\n\n{text} {n}: ZANZIBAR_{n} = 45. Ann Keller keeps it in Building 7 of the Rhine depot.");
        let path = path.display().to_string();
        store(
            &a,
            &text,
            json!({"metadata": {"path": path, "last_verified_at": 9e9}}),
        )
        .unwrap();
        let ask = fields(json!({"query": format!("zanzibar {n} ledger ZANZIBAR_{n}")}));
        let packet = a.packet(&ask, false).unwrap().body;
        let name = format!("ZANZIBAR_{n} =");
        let items = |name: &str| packet[name].as_array().unwrap().clone();
        let all = [items("verified"), items("stale_risk")];
        let item = all
            .iter()
            .flatten()
            .find(|item| item.to_string().contains(&name));
        let item = item.unwrap_or_else(|| panic!("{packet}"));
        (all[0].len(), item["live_truth_score"].clone())
    };
    let (found, missing) = (reason(&there, 1), reason(&dir.path("not-there.txt"), 2));
    assert!(found.1.is_number(), "{found:?}");
    assert_eq!(found, missing);
}

#[test]
fn a_saved_chat_belongs_to_the_organisation_and_can_be_erased_with_its_question() {
    let dir = TempDir::new("viewer-chat-org");
    let engine = engine(&dir);
    let acme = engine.seen_by(member(Some("acme")));
    let question = "Which xylophone opens the vault?";
    let ask = fields(json!({"query": question}));
    acme.context(&ask, false).unwrap();
    engine
        .write(move |tx, _| {
            Ok(tx.execute(
                "INSERT INTO health_log (timestamp, query) VALUES (1, ?)",
                [question],
            )?)
        })
        .unwrap();
    acme.learn(question.into(), "The glockenspiel does.".into(), None);
    let find = "SELECT gene_id FROM genes WHERE content LIKE '%glockenspiel%'";
    let until = std::time::Instant::now() + std::time::Duration::from_secs(10);
    let id: String = loop {
        let found = engine
            .read(|conn, _| Ok(conn.query_row(find, [], |r| r.get(0)).ok()))
            .unwrap();
        match found {
            Some(id) => break id,
            None => assert!(std::time::Instant::now() < until),
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    assert_eq!(
        owner_of(&engine, &id),
        ("org:acme".into(), Some("acme".into()))
    );
    let done = acme
        .erase(
            &Selection {
                ids: Some(vec![id]),
                ..Selection::default()
            },
            false,
        )
        .unwrap()
        .unwrap();
    assert_eq!(done.deleted, 1);
    let path = engine.store().path().to_path_buf();
    engine.close();
    drop((acme, engine));
    let text = String::from_utf8_lossy(&std::fs::read(path).unwrap()).to_lowercase();
    for word in ["xylophone", "glockenspiel"] {
        assert!(!text.contains(word), "{word} is still in the file");
    }
}

#[test]
fn erasing_touches_only_the_log_of_ones_own_chats() {
    let dir = TempDir::new("viewer-log");
    let engine = engine(&dir);
    let acme = engine.seen_by(member(Some("acme")));
    let rows = [
        "INSERT INTO health_log (timestamp, query) VALUES (1, 'Who asks?')",
        "INSERT INTO cwola_log (ts, party_id, query) VALUES (1, 'org:other', 'Who asks?')",
        "INSERT INTO cwola_log (ts, party_id, query) VALUES (1, 'org:acme', 'Who asks?')",
    ];
    engine
        .write(move |tx, _| Ok(tx.execute_batch(&rows.join(";"))?))
        .unwrap();
    let left = |table: &str| -> i64 {
        let sql = format!("SELECT COUNT(*) FROM {table} WHERE query = 'Who asks?'");
        engine
            .read(|conn, _| Ok(conn.query_row(&sql, [], |r| r.get(0))?))
            .unwrap()
    };
    let erase = |id: String| {
        let one = Selection {
            ids: Some(vec![id]),
            ..Selection::default()
        };
        assert_eq!(acme.erase(&one, false).unwrap().unwrap().deleted, 1);
    };
    // Looks like a saved chat. It can be one that Python saved, or a text that
    // somebody stored, so only the log of their own party counts.
    let forged = "User query: Who asks?\n\nAssistant response: Nobody at all.";
    erase(store(&acme, forged, json!({})).unwrap());
    assert_eq!((left("health_log"), left("cwola_log")), (1, 1));

    acme.learn("Who asks?".into(), "Nobody at all.".into(), None);
    let find = "SELECT gene_id FROM genes WHERE content LIKE 'User query: Who asks?%'";
    let until = std::time::Instant::now() + std::time::Duration::from_secs(10);
    let id: String = loop {
        let found = engine.read(|conn, _| Ok(conn.query_row(find, [], |r| r.get(0)).ok()));
        if let Some(id) = found.unwrap() {
            break id;
        }
        assert!(std::time::Instant::now() < until);
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    erase(id);
    assert_eq!((left("health_log"), left("cwola_log")), (0, 1));
}
