//! Whether an answer can be trusted, and what to do when it cannot.

mod common;

use std::path::Path;
use std::time::{Duration, UNIX_EPOCH};

use cymatix_core::config::Know;
use cymatix_core::document::Document;
use cymatix_core::know::{
    calibration_age_days, decide, decide_for_window, is_code, revalidate, Freshness, KnowInput,
    MtimeCache, ScoreGap,
};
use cymatix_core::window::{build_window, WindowRequest};
use rusqlite::Connection;
use serde_json::Value;

use common::{config, config_for, first_difference, goldens, Stores, TempDir, NOW};

fn vectors() -> Value {
    serde_json::from_str(include_str!("data/know_vectors.json")).unwrap()
}

#[test]
fn every_recorded_context_answer_gets_its_verdict() {
    for variant in common::VARIANTS {
        let config = config_for(variant);
        let stores = Stores::for_variant(variant, &config);
        let cache = MtimeCache::default();
        for golden in goldens(variant).iter().filter(|g| g.is_context()) {
            let reader = stores.get(&golden.store).reader().unwrap();
            let field = |name: &str| golden.request.get(name).and_then(Value::as_str);
            let party = field("party_id")
                .unwrap_or("parity-caller")
                .trim()
                .to_lowercase();
            let request = WindowRequest {
                query: golden.query(),
                session_context: golden.request.get("session_context"),
                party: Some(&party),
                caller_class: field("caller_model_class").unwrap_or("generic"),
                decoder: field("decoder_mode"),
                model: field("model"),
                ..WindowRequest::default()
            };
            let window = build_window(&reader, &request, &config, NOW, None).unwrap();
            let verdict = decide_for_window(
                &reader,
                &window,
                golden.query(),
                Some(&party),
                &config,
                NOW,
                &cache,
            );
            let verdict = serde_json::to_value(verdict).unwrap();
            common::assert_stage(golden, "know", Some(&verdict));
        }
    }
}

#[test]
fn verdicts_match_python() {
    for row in vectors()["decisions"].as_array().unwrap() {
        let number = |v: &Value| v.as_f64().unwrap();
        let optional = |name: &str| row[name].as_f64();
        let cal = &row["cal"];
        let calibration = Know {
            betas: serde_json::from_value(cal["betas"].clone()).unwrap(),
            s_ref: number(&cal["s_ref"]),
            g_ref: number(&cal["g_ref"]),
            emit_floor: number(&cal["emit_floor"]),
            neutral: serde_json::from_value(cal["neutral"].clone()).unwrap(),
            fitted_inputs: serde_json::from_value(cal["fitted_inputs"].clone()).unwrap(),
            ..Know::default()
        };
        let verdict = decide(
            &KnowInput {
                query: row["query"].as_str().unwrap(),
                status: row["status"].as_str().unwrap(),
                delivered: row["count"].as_u64().unwrap() as usize,
                scores: ScoreGap {
                    top: number(&row["top_score"]),
                    gap: number(&row["score_gap"]),
                    ratio: number(&row["ratio"]),
                },
                coordinate: optional("coordinate_confidence"),
                freshness_min: optional("freshness_min"),
                top_source: row["source"].as_str(),
                freshness: match row["freshness_status"].as_str().unwrap() {
                    "fresh" => Freshness::Fresh,
                    "stale" => Freshness::Stale,
                    "missing" => Freshness::Missing,
                    _ => Freshness::Unknown,
                },
                successor: row["successor_source_id"].as_str().map(String::from),
            },
            &calibration,
        );
        let got = serde_json::to_value(verdict).unwrap();
        let found = first_difference(&row["want"], &got, "");
        assert!(found.is_none(), "{row}\n{found:?}");
    }
}

#[test]
fn code_and_calibration_ages_match_python() {
    let vectors = vectors();
    for row in vectors["code"].as_array().unwrap() {
        assert_eq!(is_code(row[0].as_str().unwrap()), row[1], "{row}");
    }
    for row in vectors["ages"].as_array().unwrap() {
        assert_eq!(
            calibration_age_days(row[0].as_str(), NOW),
            row[1].as_i64(),
            "{row}"
        );
    }
}

// -- Freshness ---------------------------------------------------------------

fn document(source: &Path, last_verified_at: Option<f64>) -> Document {
    Document {
        gene_id: "g".into(),
        source_id: Some(source.to_str().unwrap().into()),
        last_verified_at,
        ..Document::default()
    }
}

fn set_modified(path: &Path, at: u64) {
    let file = std::fs::File::options().write(true).open(path).unwrap();
    file.set_modified(UNIX_EPOCH + Duration::from_secs(at))
        .unwrap();
}

#[test]
fn a_source_is_compared_with_the_file_on_disk() {
    let dir = TempDir::new("freshness");
    let path = dir.path("source.md");
    std::fs::write(&path, "text").unwrap();
    set_modified(&path, 1_700_000_000);

    let check = |verified| revalidate(&document(&path, verified), NOW, &MtimeCache::default());
    assert_eq!(check(Some(1_700_000_000.0)), Freshness::Fresh);
    assert_eq!(check(Some(1_699_999_999.0)), Freshness::Stale);
    assert_eq!(check(None), Freshness::Unknown);

    std::fs::remove_file(&path).unwrap();
    assert_eq!(check(Some(NOW)), Freshness::Missing);
    // Without a verification date a missing file is still missing.
    assert_eq!(check(None), Freshness::Missing);
}

#[test]
fn what_is_not_a_file_is_unknown() {
    let cache = MtimeCache::default();
    for source in ["https://example.com/a", "git+ssh://host/x", "", "nul\0byte"] {
        let document = document(Path::new(source), Some(NOW));
        assert_eq!(
            revalidate(&document, NOW, &cache),
            Freshness::Unknown,
            "{source:?}"
        );
    }
    let nowhere = Document::default();
    assert_eq!(revalidate(&nowhere, NOW, &cache), Freshness::Unknown);
}

/// Windows would offer its login to a host named in a path.
#[cfg(windows)]
#[test]
fn a_network_source_is_never_contacted() {
    let cache = MtimeCache::default();
    for source in [
        r"\\127.0.0.1\no-such-share\a.md",
        "//127.0.0.1/no-such-share/a.md",
        r"\/127.0.0.1/no-such-share/a.md",
        r"\\?\UNC\127.0.0.1\no-such-share\a.md",
        r"\??\UNC\127.0.0.1\no-such-share\a.md",
    ] {
        let document = document(Path::new(source), Some(NOW));
        let found = revalidate(&document, NOW, &cache);
        assert_eq!(found, Freshness::Unknown, "{source}");
    }
}

#[test]
fn the_disk_is_asked_once_a_minute() {
    let dir = TempDir::new("mtime-cache");
    let path = dir.path("source.md");
    std::fs::write(&path, "text").unwrap();
    set_modified(&path, 1_700_000_000);
    let cache = MtimeCache::default();
    let document = document(&path, Some(1_700_000_000.0));
    let at = |now| revalidate(&document, now, &cache);

    assert_eq!(at(NOW), Freshness::Fresh);
    set_modified(&path, 1_700_000_100);
    assert_eq!(at(NOW + 59.0), Freshness::Fresh);
    assert_eq!(at(NOW + 60.0), Freshness::Stale);
    std::fs::remove_file(&path).unwrap();
    assert_eq!(at(NOW + 119.0), Freshness::Stale);
    assert_eq!(at(NOW + 120.0), Freshness::Missing);
}

/// One answer from a copy of the fixture store, after `change` ran on it.
fn verdict_after(basis: &str, change: impl FnOnce(&Connection, &Path)) -> Value {
    verdict_for(None, basis, change)
}

fn verdict_for(party: Option<&str>, basis: &str, change: impl FnOnce(&Connection, &Path)) -> Value {
    let dir = TempDir::new("know-window");
    let path = dir.copy_fixture("store");
    let source = dir.path("source.md");
    std::fs::write(&source, "text").unwrap();
    set_modified(&source, 1_700_000_000);
    change(&Connection::open(&path).unwrap(), &source);

    let mut config = config();
    config.context.freshness_basis = basis.into();
    let store = cymatix_core::store::Store::open(&path, &config).unwrap();
    let reader = store.reader().unwrap();
    let request = WindowRequest {
        query: "How long does the retention period for lifecycle logs last?",
        party,
        caller_class: "generic",
        ..WindowRequest::default()
    };
    let window = build_window(&reader, &request, &config, NOW, None).unwrap();
    assert!(!window.documents.is_empty());
    let cache = MtimeCache::default();
    let verdict = decide_for_window(&reader, &window, request.query, party, &config, NOW, &cache);
    serde_json::to_value(verdict).unwrap()
}

#[test]
fn a_changed_source_is_to_be_read_again() {
    let set = |verified: f64| {
        move |db: &Connection, source: &Path| {
            let source = source.to_str().unwrap();
            let sql = "UPDATE genes SET supersedes = NULL, source_id = ?1, last_verified_at = ?2";
            db.execute(sql, rusqlite::params![source, verified])
                .unwrap();
        }
    };
    let stale = verdict_after("clock", set(1_600_000_000.0));
    assert_eq!(stale["reason"], "stale");
    let target = stale["refresh_targets"][0].as_str().unwrap();
    assert!(target.ends_with("source.md"), "{target}");
    assert_ne!(verdict_after("clock", set(NOW))["reason"], "stale");
}

#[test]
fn a_source_from_another_machine_is_unverified_by_clock_and_unknown_by_source() {
    let clear = |db: &Connection, _: &Path| {
        db.execute("UPDATE genes SET supersedes = NULL", [])
            .unwrap();
    };
    assert_eq!(verdict_after("clock", clear)["reason"], "unverified");
    assert_ne!(verdict_after("source", clear)["reason"], "unverified");
}

/// The replacement of a document is named only to those who may find it.
#[test]
fn a_replacement_owned_by_another_party_is_not_named() {
    let ask = |party: Option<&str>, change: &str| {
        let verdict = verdict_for(party, "source", |db, _| {
            db.execute_batch(
                "UPDATE genes SET source_id = 'https://example.com/theirs' WHERE supersedes IS NOT NULL;
                 INSERT INTO parties (party_id, display_name, created_at)
                   VALUES ('alice', 'a', 0), ('bob', 'b', 0);
                 INSERT INTO gene_attribution (gene_id, party_id, authored_at)
                   SELECT gene_id, 'bob', 0 FROM genes WHERE supersedes IS NOT NULL;",
            )
            .unwrap();
            db.execute_batch(change).unwrap();
        });
        let named = verdict["reason"] == "superseded";
        named.then(|| verdict["refresh_targets"][0].as_str().unwrap().to_string())
    };
    let theirs = Some("https://example.com/theirs".to_string());
    assert_eq!(ask(Some("alice"), ""), None);
    assert_eq!(ask(Some("bob"), ""), theirs);
    assert_eq!(ask(None, ""), theirs);

    // One that may be found is named, though the hidden one comes first.
    let second = "INSERT INTO genes (gene_id, content, chromatin, source_id, supersedes)
                    SELECT 'second', 'walrus', 0, 'https://example.com/second', supersedes
                    FROM genes WHERE supersedes IS NOT NULL;";
    let owned = "INSERT INTO gene_attribution (gene_id, party_id, authored_at)
                   VALUES ('second', 'alice', 0);";
    let visible = Some("https://example.com/second".to_string());
    assert_eq!(ask(Some("alice"), second), visible);
    assert_eq!(ask(Some("alice"), &format!("{second}{owned}")), visible);
    assert_eq!(ask(None, second), theirs);

    // Without a table of owners nothing belongs to anyone.
    assert_eq!(ask(Some("alice"), "DROP TABLE gene_attribution;"), theirs);
}
