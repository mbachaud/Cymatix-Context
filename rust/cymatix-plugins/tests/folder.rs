//! Which plugins are taken, and which are refused before anything of them
//! runs (`tests/test_plugins_directory.py`).

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use cymatix_core::config::Plugins;
use cymatix_plugins::{discover, verify, Found, Key, Rules};
use ed25519_dalek::{Signer, SigningKey};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("cymatix-plugins-{}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn signer() -> SigningKey {
    SigningKey::from_bytes(&[7; 32])
}

fn trusted() -> Vec<Key> {
    vec![Key(signer().verifying_key().to_bytes())]
}

fn hash(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

const PROGRAM: &[u8] = b"a program";

fn manifest() -> Value {
    json!({
        "protocol": 1,
        "name": "demo",
        "version": "1.2.3",
        "publisher": "tests",
        "requires_core": ">=0.0.1,<9",
        "programs": {
            "windows-x64": "bin/demo", "windows-arm64": "bin/demo",
            "linux-x64": "bin/demo", "linux-arm64": "bin/demo",
            "macos-x64": "bin/demo", "macos-arm64": "bin/demo",
        },
        "provides": ["status"],
        "files": {"bin/demo": hash(PROGRAM)},
    })
}

/// Writes a signed plugin, with these fields changed.
fn write(root: &Path, changes: Value) -> PathBuf {
    let mut manifest = manifest();
    for (name, value) in changes.as_object().unwrap() {
        manifest[name] = value.clone();
    }
    let dir = root.join("demo");
    std::fs::create_dir_all(dir.join("bin")).unwrap();
    std::fs::write(dir.join("bin/demo"), PROGRAM).unwrap();
    let text = manifest.to_string();
    std::fs::write(dir.join("plugin.json"), &text).unwrap();
    let signature = signer().sign(text.as_bytes()).to_bytes();
    std::fs::write(dir.join("plugin.sig"), signature).unwrap();
    dir
}

fn found(root: &Path, config: &Plugins, allows_unsigned: bool) -> Found {
    let keys = trusted();
    let rules = Rules {
        keys: &keys,
        allows_unsigned,
        core: "0.0.1",
    };
    let mut all = discover(config, root, &rules);
    assert_eq!(all.len(), 1);
    all.remove(0)
}

fn refusal(root: &Path) -> String {
    let found = found(root, &Plugins::default(), false);
    found.plugin.expect_err("it must be refused")
}

#[test]
fn a_signed_plugin_is_taken() {
    let root = Folder::new();
    write(&root.0, json!({}));
    let found = found(&root.0, &Plugins::default(), false);
    let plugin = found.plugin.unwrap();
    assert!(found.is_signed);
    assert_eq!(
        (found.name.as_str(), found.version.as_str()),
        ("demo", "1.2.3")
    );
    assert_eq!(plugin.program, root.0.join("demo").join("bin").join("demo"));
}

#[test]
fn what_is_not_as_it_was_signed_is_refused() {
    type Change = fn(&Path);
    let changes: [(&str, Change); 8] = [
        ("hash mismatch: bin/demo", |dir| {
            std::fs::write(dir.join("bin/demo"), "other").unwrap()
        }),
        ("missing file: bin/demo", |dir| {
            std::fs::remove_file(dir.join("bin/demo")).unwrap()
        }),
        ("unlisted file: bin/more", |dir| {
            std::fs::write(dir.join("bin/more"), "").unwrap()
        }),
        ("unlisted file: more", |dir| {
            std::fs::write(dir.join("more"), "").unwrap()
        }),
        ("does not verify", |dir| {
            let text = std::fs::read_to_string(dir.join("plugin.json")).unwrap();
            std::fs::write(dir.join("plugin.json"), text + " ").unwrap();
        }),
        ("not 64 bytes", |dir| {
            std::fs::write(dir.join("plugin.sig"), "short").unwrap()
        }),
        ("unsigned", |dir| {
            std::fs::remove_file(dir.join("plugin.sig")).unwrap()
        }),
        ("plugin.json", |dir| {
            std::fs::remove_file(dir.join("plugin.json")).unwrap()
        }),
    ];
    for (why, change) in changes {
        let root = Folder::new();
        change(&write(&root.0, json!({})));
        let said = refusal(&root.0);
        assert!(said.contains(why), "{why}: {said}");
    }
}

#[test]
fn nobody_is_trusted_without_their_key() {
    let root = Folder::new();
    let dir = write(&root.0, json!({}));
    assert!(verify(&dir, &trusted()).is_ok());
    assert!(verify(&dir, &[]).is_err());
    assert!(verify(&dir, &[Key([1; 32])]).is_err());
    assert!(verify(&dir, &[Key([1; 32]), trusted().remove(0)]).is_ok());
}

#[test]
fn a_path_must_stay_in_the_folder() {
    for path in [
        "../x",
        "/abs",
        "a/../../b",
        "C:evil",
        "a\\b",
        "a//b",
        "./a",
        "",
        "a\0b",
    ] {
        let root = Folder::new();
        write(&root.0, json!({"files": {path: "0".repeat(64)}}));
        let said = refusal(&root.0);
        assert!(said.contains("unsafe path"), "{path:?}: {said}");
    }
}

#[cfg(unix)]
#[test]
fn a_link_is_refused() {
    for (link, target) in [
        ("bin/demo", "/bin/sh"),
        ("more", "/tmp"),
        ("bin/more", "demo"),
    ] {
        let root = Folder::new();
        let dir = write(&root.0, json!({}));
        let _ = std::fs::remove_file(dir.join(link));
        std::os::unix::fs::symlink(target, dir.join(link)).unwrap();
        assert!(refusal(&root.0).contains("link"), "{link}");
    }
    // The folder of the plugin itself, too.
    let (root, other) = (Folder::new(), Folder::new());
    let dir = write(&other.0, json!({}));
    std::os::unix::fs::symlink(dir, root.0.join("demo")).unwrap();
    assert!(refusal(&root.0).contains("link"));
}

#[cfg(windows)]
#[test]
fn a_junction_is_refused() {
    let (root, other) = (Folder::new(), Folder::new());
    let dir = write(&root.0, json!({}));
    let made = std::process::Command::new("cmd")
        .args(["/C", "mklink", "/J"])
        .args([dir.join("more"), other.0.clone()])
        .stdout(std::process::Stdio::null())
        .status();
    assert!(made.unwrap().success());
    assert!(refusal(&root.0).contains("link"));
}

#[test]
fn a_manifest_must_make_sense() {
    for (change, why) in [
        (json!({"protocol": null}), "needs a new version"),
        (json!({"protocol": 2}), "needs a newer Cymatix"),
        (json!({"name": "other"}), "does not match"),
        (json!({"name": "De mo"}), "name"),
        (json!({"version": ""}), "version"),
        (json!({"publisher": 5}), "publisher"),
        (json!({"requires_core": ">=2"}), "requires_core"),
        (json!({"requires_core": "new"}), "requires_core"),
        (
            json!({"programs": {"other-x64": "bin/demo"}}),
            "no program for",
        ),
        (json!({"programs": []}), "programs"),
        (json!({"provides": ["status", "magic"]}), "magic"),
        (json!({"provides": "status"}), "provides"),
        (json!({"files": []}), "files"),
        (json!({"files": {"bin/demo": "ABC"}}), "sha256"),
    ] {
        let root = Folder::new();
        write(&root.0, change.clone());
        let said = refusal(&root.0);
        assert!(said.contains(why), "{change}: {said}");
    }
    // A program that was not signed.
    let root = Folder::new();
    let everywhere = |path: &str| {
        let mut programs = manifest()["programs"].clone();
        for (_, program) in programs.as_object_mut().unwrap() {
            *program = path.into();
        }
        programs
    };
    write(&root.0, json!({"programs": everywhere("bin/other")}));
    assert!(refusal(&root.0).contains("not in files"));
    write(&root.0, json!({"programs": everywhere("../../x")}));
    assert!(refusal(&root.0).contains("unsafe path"));
}

#[test]
fn the_user_decides_about_unsigned_ones_and_switches_off_any() {
    let root = Folder::new();
    let dir = write(&root.0, json!({"files": {}}));
    std::fs::remove_file(dir.join("plugin.sig")).unwrap();
    let taken = found(&root.0, &Plugins::default(), true);
    assert!(!taken.is_signed && taken.plugin.is_ok());
    // A signature that is there must be good all the same.
    std::fs::write(dir.join("plugin.sig"), [0; 64]).unwrap();
    assert!(found(&root.0, &Plugins::default(), true).plugin.is_err());

    let off = Plugins {
        disabled: vec!["demo".into()],
        ..Plugins::default()
    };
    let said = found(&root.0, &off, true).plugin.err().unwrap();
    assert!(said.contains("disabled in [plugins]"));
    let none = Plugins {
        enabled: false,
        ..Plugins::default()
    };
    let rules = Rules {
        keys: &[],
        allows_unsigned: true,
        core: "1",
    };
    assert!(discover(&none, &root.0, &rules).is_empty());
    assert!(discover(&Plugins::default(), &root.0.join("nowhere"), &rules).is_empty());
}
