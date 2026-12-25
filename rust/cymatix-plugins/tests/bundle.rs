//! Bundles from the account service: nothing reaches the plugin folder that
//! was not checked, and one that is refused changes nothing.

use std::cell::Cell;
use std::io::{Cursor, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use cymatix_core::config::Plugins;
use cymatix_plugins::{discover, install, remove, system, Entry, Install, Key, Rules, Shown};
use ed25519_dalek::{Signer, SigningKey};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use zip::write::SimpleFileOptions;
use zip::ZipWriter;

struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("cymatix-bundle-{}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }

    fn root(&self) -> PathBuf {
        self.0.join("plugins")
    }

    /// Everything in it, besides the folder itself.
    fn holds(&self) -> Vec<String> {
        fn look(dir: &Path, base: &Path, out: &mut Vec<String>) {
            for entry in std::fs::read_dir(dir).into_iter().flatten().flatten() {
                let path = entry.path();
                let name = path.strip_prefix(base).unwrap().display().to_string();
                out.push(name.replace('\\', "/"));
                if path.is_dir() {
                    look(&path, base, out);
                }
            }
        }
        let mut all = Vec::new();
        look(&self.0, &self.0, &mut all);
        all.sort();
        all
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

type Files = Vec<(String, Vec<u8>)>;

/// The files of a signed plugin, with these fields of the manifest changed.
fn files(changes: Value) -> Files {
    let program = b"a program".to_vec();
    let hash: String = Sha256::digest(&program)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let mut manifest = json!({
        "protocol": 1, "name": "demo", "version": "1.0.0", "publisher": "tests",
        "requires_core": ">=0", "programs": {system(): "bin/demo"},
        "provides": ["status"], "files": {"bin/demo": hash},
    });
    for (name, value) in changes.as_object().unwrap() {
        manifest[name] = value.clone();
    }
    let manifest = manifest.to_string().into_bytes();
    let signature = signer().sign(&manifest).to_bytes().to_vec();
    vec![
        ("plugin.json".into(), manifest),
        ("plugin.sig".into(), signature),
        ("bin/demo".into(), program),
    ]
}

fn zipped(files: &Files) -> Vec<u8> {
    let mut zip = ZipWriter::new(Cursor::new(Vec::new()));
    for (name, bytes) in files {
        zip.start_file(name, SimpleFileOptions::default()).unwrap();
        zip.write_all(bytes).unwrap();
    }
    zip.finish().unwrap().into_inner()
}

fn put(zip: &[u8], root: &Path, version: Option<&str>) -> Result<(String, bool), (String, String)> {
    let keys = [Key(signer().verifying_key().to_bytes())];
    let done = install(&Install {
        zip,
        name: "demo",
        root,
        keys: &keys,
        core: "0.15.0",
        version,
        before_replace: &|| {},
    });
    done.map(|done| (done.version, done.replaced))
        .map_err(|e| (e.code.into(), e.text))
}

#[test]
fn a_good_bundle_is_installed_and_runs() {
    let folder = Folder::new();
    let whole = zipped(&files(json!({})));
    assert_eq!(
        put(&whole, &folder.root(), Some("1.0.0")),
        Ok(("1.0.0".into(), false))
    );
    let expected = [
        "plugins",
        "plugins/demo",
        "plugins/demo/bin",
        "plugins/demo/bin/demo",
        "plugins/demo/plugin.json",
        "plugins/demo/plugin.sig",
    ];
    assert_eq!(folder.holds(), expected);
    let keys = [Key(signer().verifying_key().to_bytes())];
    let rules = Rules {
        keys: &keys,
        allows_unsigned: false,
        core: "0.15.0",
    };
    let found = discover(&Plugins::default(), &folder.root(), &rules);
    let plugin = found[0].plugin.as_ref().unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&plugin.program)
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o111, 0o111, "a program can be started");
    }
    assert!(plugin.program.is_file());

    // All in one folder of its name is fine, too.
    let folder = Folder::new();
    let mut inside = files(json!({}));
    for (name, _) in &mut inside {
        *name = format!("demo/{name}");
    }
    put(&zipped(&inside), &folder.root(), None).unwrap();
    assert_eq!(folder.holds(), expected);
}

#[test]
fn a_newer_one_takes_the_place_and_a_bad_one_does_not() {
    let folder = Folder::new();
    let root = folder.root();
    put(&zipped(&files(json!({}))), &root, None).unwrap();
    let version = || {
        let text = std::fs::read(root.join("demo/plugin.json")).unwrap();
        serde_json::from_slice::<Value>(&text).unwrap()["version"].clone()
    };
    let mut bad = files(json!({"version": "1.1.0"}));
    bad[2].1.push(b'!');
    let asked = Cell::new(0);
    let keys = [Key(signer().verifying_key().to_bytes())];
    let replace = |zip: &[u8]| {
        install(&Install {
            zip,
            name: "demo",
            root: &root,
            keys: &keys,
            core: "0.15.0",
            version: None,
            before_replace: &|| asked.set(asked.get() + 1),
        })
    };
    assert!(replace(&zipped(&bad)).is_err());
    assert_eq!((version(), asked.get()), (json!("1.0.0"), 0));
    let done = replace(&zipped(&files(json!({"version": "1.1.0"})))).unwrap();
    assert!(done.replaced);
    assert_eq!((version(), asked.get()), (json!("1.1.0"), 1));
    assert_eq!(folder.holds().len(), 6, "nothing else is left");
}

#[test]
fn what_is_not_as_it_was_signed_is_refused() {
    let change = |at: usize, bytes: &[u8]| {
        let mut all = files(json!({}));
        all[at].1 = bytes.to_vec();
        all
    };
    let add = |name: &str| {
        let mut all = files(json!({}));
        all.push((name.into(), b"x".to_vec()));
        all
    };
    let mut unsigned = files(json!({}));
    unsigned.remove(1);
    let cases = [
        (change(2, b"other"), "hash mismatch"),
        (change(1, &[0; 64]), "signature"),
        (add("extra"), "unlisted file"),
        (unsigned, "unsigned"),
        (files(json!({"name": "other"})), "name"),
        (files(json!({"version": "2.0"})), "2.0"),
        (files(json!({"requires_core": ">=99"})), "requires_core"),
        (
            files(json!({"programs": {"amiga-68k": "bin/demo"}})),
            "no program",
        ),
        (files(json!({"protocol": 2})), "newer"),
        (files(json!({"protocol": null})), "new version"),
    ];
    for (all, word) in cases {
        let folder = Folder::new();
        let (code, text) = put(&zipped(&all), &folder.root(), Some("1.0.0")).unwrap_err();
        assert_eq!(code, "verify_failed", "{text}");
        assert!(text.contains(word), "{word}: {text}");
        assert_eq!(folder.holds(), Vec::<String>::new(), "{word}");
    }
    let folder = Folder::new();
    let nobody = install(&Install {
        zip: &zipped(&files(json!({}))),
        name: "demo",
        root: &folder.root(),
        keys: &[],
        core: "0.15.0",
        version: None,
        before_replace: &|| {},
    });
    assert_eq!(nobody.unwrap_err().code, "verify_failed");
}

#[test]
fn a_path_that_leads_elsewhere_is_refused() {
    for evil in [
        "../evil",
        "/abs",
        "bin/../../x",
        "C:/x",
        "bin\\x",
        "bin//x",
        "aux.txt",
        "bin/x.",
        "bin/x ",
        "BIN/DEMO",
    ] {
        let folder = Folder::new();
        let mut all = files(json!({}));
        all.push((evil.into(), b"x".to_vec()));
        let (code, text) = put(&zipped(&all), &folder.root(), None).unwrap_err();
        assert_eq!(code, "bad_bundle", "{evil}: {text}");
        assert_eq!(folder.holds(), Vec::<String>::new(), "{evil}");
    }
    let mut zip = ZipWriter::new(Cursor::new(Vec::new()));
    for (name, bytes) in files(json!({})) {
        zip.start_file(name, SimpleFileOptions::default()).unwrap();
        zip.write_all(&bytes).unwrap();
    }
    zip.add_symlink("bin/link", "/etc/passwd", SimpleFileOptions::default())
        .unwrap();
    let folder = Folder::new();
    let whole = zip.finish().unwrap().into_inner();
    assert_eq!(
        put(&whole, &folder.root(), None).unwrap_err().0,
        "bad_bundle"
    );
    assert_eq!(
        put(b"no zip", &folder.root(), None).unwrap_err().0,
        "bad_bundle"
    );
    assert_eq!(folder.holds(), Vec::<String>::new());
}

#[test]
fn a_plugin_is_removed_and_nothing_else() {
    let folder = Folder::new();
    let root = folder.root();
    put(&zipped(&files(json!({}))), &root, None).unwrap();
    for name in ["..", "../plugins", "a/b", "", ".", "a\\b"] {
        assert_eq!(remove(name, &root).unwrap_err().code, "bad_name", "{name}");
    }
    assert_eq!(remove("ghost", &root).unwrap_err().code, "not_installed");
    remove("demo", &root).unwrap();
    assert_eq!(folder.holds(), ["plugins"]);
}

#[cfg(unix)]
#[test]
fn a_link_in_the_place_is_left_alone() {
    let folder = Folder::new();
    let root = folder.root();
    std::fs::create_dir_all(folder.0.join("mine")).unwrap();
    std::fs::create_dir_all(&root).unwrap();
    std::os::unix::fs::symlink(folder.0.join("mine"), root.join("demo")).unwrap();
    let done = put(&zipped(&files(json!({}))), &root, None);
    assert_eq!(done.unwrap_err().0, "unsafe_target");
    assert_eq!(remove("demo", &root).unwrap_err().code, "unsafe_target");
    assert!(folder.0.join("mine").is_dir());
}

#[test]
fn an_older_one_does_not_take_the_place_of_a_newer_one() {
    let folder = Folder::new();
    let root = folder.root();
    let one = |version: &str| zipped(&files(json!({ "version": version })));
    put(&one("1.10.0"), &root, None).unwrap();
    for older in ["1.9.9", "0.1", "odd"] {
        let (code, text) = put(&one(older), &root, None).unwrap_err();
        assert_eq!(code, "verify_failed");
        assert!(text.contains("1.10.0"), "{text}");
    }
    // The same one repairs it.
    put(&one("1.10.0"), &root, None).unwrap();
    // What is damaged says nothing one could believe.
    std::fs::write(root.join("demo/bin/demo"), "damaged").unwrap();
    put(&one("1.9.9"), &root, None).unwrap();
}

// -- The catalog ---------------------------------------------------------------

fn entry(changes: Value) -> Entry {
    let mut one = json!({
        "name": "pro", "title": "Cymatix Pro", "summary": "Phone access", "requires": "pro",
        "latest": {"version": "1.2.0", "minCore": "0.1", "programs": [system()]},
    });
    for (name, value) in changes.as_object().unwrap() {
        one[name] = value.clone();
    }
    let mut all = Entry::read_all(&json!({ "plugins": [one] })).unwrap();
    all.remove(0)
}

#[test]
fn only_what_makes_sense_is_in_the_catalog() {
    let latest = json!({"version": "1", "programs": []});
    let all = Entry::read_all(&json!({"plugins": [
        {"name": "pro", "title": "T".repeat(500), "requires": "pro", "latest": latest},
        {"name": "pro", "title": "a second one", "latest": latest},
        {"name": "../evil", "latest": latest}, {"name": "con", "latest": latest},
        {"name": "Upper", "latest": latest}, {"name": "no-latest"}, "junk",
        {"name": "odd", "requires": 7, "latest": latest},
    ]}));
    let all = all.unwrap();
    assert_eq!(all.len(), 1);
    assert_eq!((all[0].name.as_str(), all[0].title.len()), ("pro", 120));
    for wrong in [json!(["x"]), json!({}), json!({"plugins": {}})] {
        assert!(Entry::read_all(&wrong).is_err());
    }
}

#[test]
fn the_page_offers_what_can_be_done() {
    let shown = Shown {
        installed: None,
        is_signed_in: true,
        lacks_right: false,
        core: "0.15.0",
    };
    let action = |entry: &Entry, shown: Shown| entry.view(&shown)["action"].clone();
    let pro = entry(json!({}));
    let out = Shown {
        is_signed_in: false,
        ..shown
    };
    let has = |version| Shown {
        installed: Some(version),
        ..shown
    };
    assert_eq!(action(&pro, shown), "install");
    assert_eq!(action(&pro, out), "sign_in");
    let lacks = Shown {
        lacks_right: true,
        ..shown
    };
    assert_eq!(action(&pro, lacks), "get_pro");
    assert_eq!(action(&pro, has("1.1.9")), "update");
    assert_eq!(action(&pro, has("1.2.0")), "installed");
    assert_eq!(
        action(&pro, has("?")),
        "installed",
        "nobody knows what it is"
    );
    assert_eq!(action(&entry(json!({"requires": null})), out), "install");

    let latest = |more: Value| json!({ "latest": more });
    let new = latest(json!({"version": "2", "minCore": "99", "programs": [system()]}));
    assert_eq!(action(&entry(new), shown), "needs_core");
    // One for other computers, and one for the Python version.
    for programs in [json!(["amiga-68k"]), Value::Null] {
        let other = latest(json!({"version": "2", "programs": programs}));
        assert_eq!(action(&entry(other.clone()), out), "no_program");
        assert_eq!(action(&entry(other), has("1.0")), "no_program");
    }
}
