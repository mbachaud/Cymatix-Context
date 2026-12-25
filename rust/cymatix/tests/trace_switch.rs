//! `trace on`, `off`, `full` and `status`.

mod place;

use place::{text, Place};
use serde_json::{json, Value};

const SETTINGS: &str =
    "# about traces\n[trace]   # mine\nlevel = \"full\" # for now\n\n# the end\n";

fn settings(place: &Place) -> String {
    std::fs::read_to_string(&place.settings).unwrap()
}

fn backups(place: &Place) -> Vec<String> {
    let files = std::fs::read_dir(&place.project).unwrap();
    let names = files.map(|file| file.unwrap().file_name().into_string().unwrap());
    names.filter(|name| name.contains(".bak-")).collect()
}

fn status(place: &Place, more: &[&str]) -> Value {
    let args = [&["trace", "status", "--json"], more].concat();
    serde_json::from_str(&place.works(&args)).unwrap()
}

#[test]
fn the_switch_changes_only_its_own_lines() {
    let place = Place::new(SETTINGS);
    let before = settings(&place);
    let out = place.works(&["trace", "off", "--no-network"]);
    assert!(out.contains("off"), "{out}");
    let after = settings(&place);
    for line in before.lines() {
        assert!(after.contains(line), "{line} is gone from\n{after}");
    }
    assert!(after.contains("enabled = false"));
    let backups_now = backups(&place);
    assert_eq!(backups_now.len(), 1);
    let backup = std::fs::read_to_string(place.project.join(&backups_now[0])).unwrap();
    assert_eq!(backup, before);
    assert_eq!(status(&place, &["--no-network"])["recording"], false);

    // Again changes nothing, so there is nothing to keep.
    place.works(&["trace", "off", "--no-network"]);
    assert_eq!(backups(&place).len(), 1);

    // `on` is the level without texts, whatever it was before.
    place.works(&["trace", "on", "--no-network"]);
    let now = status(&place, &["--no-network"]);
    assert_eq!(
        (&now["recording"], &now["level"]),
        (&json!(true), &json!("metadata"))
    );
    assert!(settings(&place).contains("level = \"metadata\" # for now"));

    let done = place.run(&["trace", "full", "--no-network"]);
    assert!(done.status.success());
    let warned = text(&done.stderr);
    assert!(warned.contains("questions"), "{warned}");
    assert_eq!(status(&place, &["--no-network"])["level"], "full");
}

#[test]
fn a_section_that_is_not_there_is_added() {
    let place = Place::new("");
    let before = settings(&place);
    place.works(&["trace", "off", "--no-network"]);
    assert!(settings(&place).starts_with(before.trim_end()));
    assert_eq!(status(&place, &["--no-network"])["recording"], false);
}

#[test]
fn files_that_cannot_be_read_stay_as_they_are() {
    for broken in ["[trace\nenabled = 1", "trace = 5\n"] {
        let place = Place::new("");
        std::fs::write(&place.settings, broken).unwrap();
        let done = place.run(&["trace", "off", "--no-network"]);
        assert!(!done.status.success());
        assert_eq!(settings(&place), broken);
        assert!(backups(&place).is_empty());
    }
    let place = Place::new("");
    std::fs::remove_file(&place.settings).unwrap();
    let done = place.run(&["trace", "off", "--no-network"]);
    assert!(!done.status.success());
    assert!(text(&done.stderr).contains("--config"));
    assert!(!place.settings.exists());
    // Named, it is made.
    let path = place.settings.display().to_string();
    place.works(&["trace", "off", "--no-network", "--config", &path]);
    assert_eq!(status(&place, &["--no-network"])["recording"], false);
}

#[test]
fn a_variable_that_wins_is_named() {
    let place = Place::new("");
    let mut command = place.command(&["trace", "off", "--no-network"]);
    let done = command.env("CYMATIX_TRACE_ENABLED", "1").output().unwrap();
    assert!(done.status.success());
    assert!(text(&done.stderr).contains("CYMATIX_TRACE_ENABLED"));
}

#[test]
fn a_running_server_follows() {
    let token = "hush-hush";
    let place = Place::new(&format!("[server]\nadmin_token = \"{token}\"\n"));
    let server = place.serve(&[]);
    let ask = || {
        let body = json!({"query": "how does the cache eviction policy work"});
        assert_eq!(server.ask("/context", token, Some(body)).0, 200);
    };
    let count = || {
        let records = server.ask("/trace/recent?limit=100", token, None).1;
        records.as_array().unwrap().len()
    };
    let journal = place.project.join("traces").join("packets.jsonl");
    let lines = || {
        let text = std::fs::read_to_string(&journal).unwrap_or_default();
        text.lines().count()
    };
    ask();
    let out = place.works(&["trace", "off", "--url", &server.url]);
    assert!(out.contains("running server"), "{out}");
    // Closing the old one wrote what was waiting.
    assert_eq!((lines(), count()), (1, 0));
    ask();
    assert_eq!(
        status(&place, &["--url", &server.url])["server"]["recording"],
        false
    );

    place.works(&["trace", "full", "--url", &server.url]);
    ask();
    let now = status(&place, &["--url", &server.url]);
    assert_eq!(now["server"], json!({"recording": true, "level": "full"}));
    server.stop(token);
    assert_eq!(lines(), 2);
    let text = std::fs::read_to_string(&journal).unwrap();
    assert!(text.lines().last().unwrap().contains("eviction policy"));
}

#[test]
fn a_server_with_other_settings_is_left_alone() {
    let (ours, other) = (Place::new(""), Place::new(""));
    let server = other.serve(&[]);
    let done = ours.run(&["trace", "off", "--url", &server.url]);
    assert!(done.status.success());
    let out = text(&done.stdout);
    assert!(out.contains("other settings"), "{out}");
    let dump = server.ask("/admin/config-dump", "", None).1;
    assert_eq!(dump["trace"]["recording"], true);
}

#[test]
fn a_variable_of_the_server_wins_and_that_is_said() {
    let place = Place::new("");
    let server = place.serve_with(&[], &[("CYMATIX_TRACE_ENABLED", "1")]);
    let done = place.run(&["trace", "off", "--url", &server.url]);
    assert!(done.status.success());
    let out = text(&done.stdout) + &text(&done.stderr);
    assert!(out.contains("still records"), "{out}");
}
