//! Running plugins: good ones, and every kind of bad one.

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use cymatix_core::config::Plugins;
use cymatix_plugins::{discover, Belongs, Host, Part, Problem, Rules};
use serde_json::{json, Value};

/// A plugin in a folder of its own, and its host.
struct World {
    root: PathBuf,
    host: Host,
}

fn world(mode: &str) -> World {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let n = NEXT.fetch_add(1, Ordering::Relaxed);
    let root = std::env::temp_dir().join(format!("cymatix-host-{}-{n}", std::process::id()));
    let _ = std::fs::remove_dir_all(&root);
    let dir = root.join("plugins/demo");
    std::fs::create_dir_all(&dir).unwrap();
    let program = if cfg!(windows) { "demo.exe" } else { "demo" };
    std::fs::copy(env!("CARGO_BIN_EXE_test-plugin"), dir.join(program)).unwrap();
    let data = root.join("data/demo");
    std::fs::create_dir_all(&data).unwrap();
    std::fs::write(data.join("mode"), mode).unwrap();
    let systems = ["windows", "linux", "macos"].iter();
    let systems = systems.flat_map(|os| ["x64", "arm64"].map(|cpu| format!("{os}-{cpu}")));
    let manifest = json!({
        "protocol": 1, "name": "demo", "version": "1", "publisher": "tests", "requires_core": ">=0",
        "programs": systems.map(|system| (system, program)).collect::<std::collections::BTreeMap<_, _>>(),
        "provides": ["status", "menu", "action", "panels", "command", "authenticate", "authorize",
                     "audit", "ingest_policy"],
        "files": {},
    });
    std::fs::write(dir.join("plugin.json"), manifest.to_string()).unwrap();
    let rules = Rules {
        keys: &[],
        allows_unsigned: true,
        core: "1",
    };
    let found = discover(&Plugins::default(), &root.join("plugins"), &rules);
    let host = Host::start(
        found,
        Belongs {
            role: "launcher",
            url: "http://127.0.0.1:9".into(),
            data: root.join("data"),
            more: vec![("CYMATIX_LANE", "stable".into())],
        },
    );
    World { root, host }
}

impl World {
    fn starts(&self) -> Vec<String> {
        let text = std::fs::read_to_string(self.root.join("data/demo/starts"));
        text.unwrap_or_default().lines().map(String::from).collect()
    }

    fn until_it_runs(&self) {
        let until = Instant::now() + Duration::from_secs(20);
        while self.host.status()[0]["running"] != true {
            assert!(Instant::now() < until, "{:?}", self.host.status());
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    fn ask(&self, part: Part) -> Result<Value, Problem> {
        self.host.call("demo", part, &json!({"id": 5}))
    }
}

impl Drop for World {
    fn drop(&mut self) {
        self.host.stop();
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

#[test]
fn a_plugin_answers() {
    let it = world("");
    it.until_it_runs();
    assert_eq!(it.ask(Part::Status).unwrap()["text"], "fine");
    assert_eq!(it.ask(Part::Action).unwrap()["got"], json!({"id": 5}));
    assert_eq!(it.starts().len(), 1);
    assert!(it.starts()[0].ends_with("launcher"));
    // Asked for something it does not offer, or for one that is not there.
    assert_eq!(it.ask(Part::RetrievalScope), Err(Problem::NotOffered));
    let other = it.host.call("other", Part::Status, &json!({}));
    assert_eq!(other, Err(Problem::Unknown));
}

#[test]
fn a_bad_answer_is_none() {
    let it = world("");
    it.until_it_runs();
    let is_bad = |answer: Result<Value, Problem>| matches!(answer, Err(Problem::BadAnswer(_)));
    assert!(is_bad(it.ask(Part::Authenticate)), "no JSON");
    assert!(is_bad(it.ask(Part::Authorize)), "status 500");
    let began = Instant::now();
    assert!(is_bad(it.ask(Part::Panels)), "10 MB");
    assert!(began.elapsed() < Duration::from_secs(5));
    let began = Instant::now();
    assert!(is_bad(it.ask(Part::Menu)), "too late");
    assert!(
        began.elapsed() < Duration::from_secs(8),
        "{:?}",
        began.elapsed()
    );
    assert_eq!(it.ask(Part::Status).unwrap()["level"], "ok", "it goes on");
}

#[test]
fn one_that_dies_is_started_again() {
    let it = world("");
    it.until_it_runs();
    assert!(it.ask(Part::IngestPolicy).is_err());
    let until = Instant::now() + Duration::from_secs(20);
    while it.starts().len() < 2 {
        assert!(Instant::now() < until);
        std::thread::sleep(Duration::from_millis(20));
    }
    it.until_it_runs();
    // Its new token is used.
    assert_eq!(it.ask(Part::Status).unwrap()["text"], "fine");
    assert_eq!(it.host.status()[0]["restarts"], 1);
}

#[test]
fn one_that_never_works_is_tried_ever_less_often() {
    let it = world("crash");
    std::thread::sleep(Duration::from_millis(5_500));
    // At once, after 1 s and after 2 s more; then not for 4 s.
    assert_eq!(it.starts().len(), 3, "{:?}", it.host.status());
    assert_eq!(it.ask(Part::Status), Err(Problem::NotRunning));
    let nonsense = world("nonsense");
    std::thread::sleep(Duration::from_millis(700));
    assert_eq!(nonsense.ask(Part::Status), Err(Problem::NotRunning));
    assert_eq!(nonsense.starts().len(), 1);
}

#[test]
fn one_that_says_nothing_is_given_up_after_ten_seconds() {
    let it = world("silent");
    let until = Instant::now() + Duration::from_secs(20);
    while it.starts().len() < 2 {
        assert!(Instant::now() < until, "it waits for ever");
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn the_end_is_the_end() {
    let is_there = |pid: &str| {
        let list = if cfg!(windows) {
            std::process::Command::new("tasklist")
                .args(["/FI", &format!("PID eq {pid}")])
                .output()
        } else {
            std::process::Command::new("ps").args(["-p", pid]).output()
        };
        String::from_utf8_lossy(&list.unwrap().stdout).contains("demo")
    };
    for (mode, at_most) in [("", 3), ("stubborn", 9), ("silent", 9)] {
        let it = world(mode);
        if mode != "silent" {
            it.until_it_runs();
        }
        let until = Instant::now() + Duration::from_secs(10);
        while it.starts().is_empty() && Instant::now() < until {
            std::thread::sleep(Duration::from_millis(20));
        }
        let pid = it.starts()[0].split(' ').next().unwrap().to_string();
        assert!(is_there(&pid), "{mode}");
        let began = Instant::now();
        it.host.stop();
        assert!(
            began.elapsed() < Duration::from_secs(at_most),
            "{mode} {:?}",
            began.elapsed()
        );
        assert!(!is_there(&pid), "{mode}");
        assert_eq!(it.ask(Part::Status), Err(Problem::NotRunning));
    }
}

#[test]
fn a_command_runs_in_the_terminal() {
    let it = world("");
    it.until_it_runs();
    let words = ["a b".to_string(), "--c".to_string()];
    let mut command = it.host.command("demo", &words).unwrap();
    let done = command.output().unwrap();
    assert_eq!(String::from_utf8_lossy(&done.stdout).trim(), "a b|--c");
    assert_eq!(done.status.code(), Some(3));
    assert!(it.host.command("other", &words).is_none());
}

#[test]
fn it_gets_no_password_of_ours() {
    // Set for this process only; no other test reads it.
    std::env::set_var("CYMATIX_ADMIN_TOKEN", "s3cret");
    let it = world("");
    it.until_it_runs();
    let names = it.ask(Part::Audit).unwrap();
    assert!(
        names.to_string().contains("CYMATIX_PLUGIN_TOKEN"),
        "{names}"
    );
    assert!(
        !names.to_string().contains("CYMATIX_ADMIN_TOKEN"),
        "{names}"
    );
}
