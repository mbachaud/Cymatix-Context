//! The Plugins page of the dashboard, against a made-up account service and a
//! keyring in memory (`tests/test_plugin_manager.py`,
//! `tests/test_launcher_plugin_manager.py`).

use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, Cursor, Read, Write};
use std::net::TcpListener;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use cymatix::launcher::account::{base_url, Safe};
use cymatix::launcher::plugin_page::{PluginPage, Setup};
use cymatix_core::config::Plugins;
use cymatix_plugins::{discover, system, Key, Rules};
use ed25519_dalek::{Signer, SigningKey};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

// -- The account service -------------------------------------------------------

#[derive(Clone)]
struct Asked {
    path: String,
    query: String,
    token: Option<String>,
    body: Value,
}

/// A status and a body.
type Reply = (u16, Vec<u8>);

struct Service {
    url: String,
    asked: Arc<Mutex<Vec<Asked>>>,
    /// By path.
    answers: Arc<Mutex<BTreeMap<String, Reply>>>,
}

const START: &str = "/api/app/signin/start";
const POLL: &str = "/api/app/signin/poll";
const CATALOG: &str = "/api/plugins/catalog";
const BUNDLE: &str = "/api/plugins/pro/bundle";

impl Service {
    fn new() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let this = Self {
            url,
            asked: Arc::default(),
            answers: Arc::default(),
        };
        let (asked, answers) = (this.asked.clone(), this.answers.clone());
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut lines = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                lines.read_line(&mut first).unwrap();
                let whole = first.split(' ').nth(1).unwrap_or_default().to_string();
                let (path, query) = whole.split_once('?').unwrap_or((&whole, ""));
                let (mut token, mut length) = (None, 0);
                loop {
                    let mut line = String::new();
                    lines.read_line(&mut line).unwrap();
                    let Some((name, value)) = line.trim().split_once(": ") else {
                        break;
                    };
                    match name.to_lowercase().as_str() {
                        "authorization" => token = value.strip_prefix("Bearer ").map(String::from),
                        "content-length" => length = value.parse().unwrap(),
                        _ => {}
                    }
                }
                let mut body = vec![0; length];
                lines.read_exact(&mut body).unwrap();
                asked.lock().unwrap().push(Asked {
                    path: path.into(),
                    query: query.into(),
                    token,
                    body: serde_json::from_slice(&body).unwrap_or_default(),
                });
                let (status, body) = {
                    let answers = answers.lock().unwrap();
                    let known = answers.get(path).cloned();
                    known.unwrap_or((404, b"{}".to_vec()))
                };
                // `302` leads to a page that would be fine.
                let more = match status {
                    302 => "Location: /api/plugins/other\r\n",
                    _ => "X-Plugin-Version: 1.2.0\r\n",
                };
                let head = format!(
                    "HTTP/1.1 {status} X\r\n{more}Content-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(head.as_bytes());
                let _ = stream.write_all(&body);
            }
        });
        this.answer(START, 200, this.code());
        this.answer(POLL, 200, json!({"status": "pending"}));
        this.answer("/api/app/signout", 204, json!({}));
        this.answer(CATALOG, 200, catalog(json!([system()])));
        this
    }

    fn code(&self) -> Value {
        json!({"userCode": "ABCD-EFGH", "verifyUrl": format!("{}/app/verify?code=x", self.url),
               "pollToken": "poll-secret", "expiresIn": 600, "interval": 0})
    }

    fn answer(&self, path: &str, status: u16, body: Value) {
        self.answer_bytes(path, status, body.to_string().into_bytes());
    }

    fn answer_bytes(&self, path: &str, status: u16, body: Vec<u8>) {
        let mut answers = self.answers.lock().unwrap();
        answers.insert(path.into(), (status, body));
    }

    fn asked(&self) -> Vec<Asked> {
        self.asked.lock().unwrap().clone()
    }

    fn approve(&self, token: &str) {
        let account = json!({"email": "max@example.com"});
        let body = json!({"status": "approved", "token": token, "account": account});
        self.answer(POLL, 200, body);
    }
}

fn catalog(programs: Value) -> Value {
    json!({"plugins": [{"name": "pro", "title": "Cymatix Pro", "summary": "s", "requires": "pro",
                        "latest": {"version": "1.2.0", "minCore": "0.1", "programs": programs}}]})
}

// -- The rest of the world -----------------------------------------------------

#[derive(Clone, Default)]
struct Memory(
    Arc<Mutex<Option<BTreeMap<String, String>>>>,
    /// What it does not take.
    Arc<Mutex<Option<&'static str>>>,
);

impl Memory {
    fn new() -> Self {
        Self(Arc::new(Mutex::new(Some(BTreeMap::new()))), Arc::default())
    }

    fn held(&self) -> BTreeMap<String, String> {
        self.0.lock().unwrap().clone().unwrap_or_default()
    }
}

/// `None` is a computer without a keyring.
impl Safe for Memory {
    fn get(&self, key: &str) -> Result<Option<String>, String> {
        let held = self.0.lock().unwrap();
        let held = held.as_ref().ok_or("no keyring")?;
        Ok(held.get(key).cloned())
    }

    fn set(&self, key: &str, value: &str) -> Result<(), String> {
        let mut held = self.0.lock().unwrap();
        let held = held.as_mut().ok_or("no keyring")?;
        if *self.1.lock().unwrap() == Some(key) {
            return Err("it is full".into());
        }
        held.insert(key.into(), value.into());
        Ok(())
    }

    fn delete(&self, key: &str) -> Result<(), String> {
        let mut held = self.0.lock().unwrap();
        held.as_mut().ok_or("no keyring")?.remove(key);
        Ok(())
    }
}

fn signer() -> SigningKey {
    SigningKey::from_bytes(&[7; 32])
}

fn bundle(version: &str) -> Vec<u8> {
    let program = b"a program";
    let hash: String = Sha256::digest(program)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let manifest = json!({
        "protocol": 1, "name": "pro", "version": version, "publisher": "tests",
        "requires_core": ">=0", "programs": {system(): "pro"}, "provides": ["status"],
        "files": {"pro": hash},
    });
    let manifest = manifest.to_string();
    let signature = signer().sign(manifest.as_bytes()).to_bytes();
    let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
    for (name, bytes) in [
        ("plugin.json", manifest.as_bytes()),
        ("plugin.sig", &signature),
        ("pro", program),
    ] {
        zip.start_file(name, zip::write::SimpleFileOptions::default())
            .unwrap();
        zip.write_all(bytes).unwrap();
    }
    zip.finish().unwrap().into_inner()
}

struct World {
    dir: PathBuf,
    service: Service,
    safe: Memory,
    ended: Arc<Mutex<Vec<String>>>,
}

impl World {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("cymatix-page-{}-{n}", std::process::id());
        let dir = std::env::temp_dir().join(name);
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let text = "# mine\n[server]\nport = 11437  # keep\n";
        std::fs::write(dir.join("cymatix.toml"), text).unwrap();
        Self {
            dir,
            service: Service::new(),
            safe: Memory::new(),
            ended: Arc::default(),
        }
    }

    /// A launcher that was just started.
    fn page(&self) -> PluginPage {
        self.page_with(Plugins {
            account_base: self.service.url.clone(),
            ..Plugins::default()
        })
    }

    fn page_with(&self, plugins: Plugins) -> PluginPage {
        let root = self.dir.join("plugins");
        let keys = vec![Key(signer().verifying_key().to_bytes())];
        let rules = Rules {
            keys: &keys,
            allows_unsigned: false,
            core: "0.15.0",
        };
        let ended = self.ended.clone();
        PluginPage::new(Setup {
            found: discover(&plugins, &root, &rules),
            plugins,
            settings: self.dir.join("cymatix.toml"),
            root: Some(root),
            keys,
            core: "0.15.0".into(),
            safe: Box::new(self.safe.clone()),
            end: Box::new(move |name| ended.lock().unwrap().push(name.into())),
        })
    }

    fn sign_in(&self, page: &PluginPage, token: &str) {
        assert_eq!(page.start_sign_in().0, 200);
        self.service.approve(token);
        assert_eq!(page.poll_sign_in().1["status"], "approved");
    }

    fn settings(&self) -> String {
        std::fs::read_to_string(self.dir.join("cymatix.toml")).unwrap()
    }
}

impl Drop for World {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn state(page: &PluginPage) -> Value {
    page.state(&|_| Vec::new())
}

fn action(page: &PluginPage) -> Value {
    page.catalog(false)["plugins"][0]["action"].clone()
}

// -- Signing in ----------------------------------------------------------------

#[test]
fn signing_in_waiting_and_signing_out() {
    let world = World::new();
    let page = world.page();
    let before = state(&page);
    assert_eq!(before["account"]["signed_in"], false);
    assert_eq!(before["account"]["pending"], Value::Null);
    assert_eq!(
        before["pricing_url"],
        format!("{}/pricing", world.service.url)
    );
    assert!(world.service.asked().is_empty(), "looking asks nobody");
    assert_eq!(page.poll_sign_in().1, json!({"status": "none"}));

    let (status, code) = page.start_sign_in();
    assert_eq!((status, &code["userCode"]), (200, &json!("ABCD-EFGH")));
    assert!(!code.to_string().contains("poll-secret"));
    let waiting = state(&page)["account"]["pending"].clone();
    assert_eq!(waiting["userCode"], "ABCD-EFGH");
    assert_eq!(page.poll_sign_in().1, json!({"status": "pending"}));

    world.service.approve("tok");
    let done = json!({"status": "approved", "email": "max@example.com"});
    assert_eq!(page.poll_sign_in().1, done);
    let asked = world.service.asked();
    assert_eq!(
        asked.last().unwrap().body,
        json!({"pollToken": "poll-secret"})
    );
    assert_eq!(world.safe.held()["account-token"], "tok");
    let after = state(&page);
    assert_eq!(after["account"]["email"], "max@example.com");
    assert_eq!(after["account"]["pending"], Value::Null);
    assert!(!after.to_string().contains("\"tok\""));

    let done = page.sign_out();
    assert_eq!(done, (200, json!({"ok": true, "remote": "ok"})));
    let asked = world.service.asked();
    assert_eq!(asked.last().unwrap().token.as_deref(), Some("tok"));
    assert!(world.safe.held().is_empty());
}

#[test]
fn a_sign_in_can_fail_in_many_ways() {
    let world = World::new();
    let page = world.page();
    for said in ["expired", "denied"] {
        page.start_sign_in();
        world.service.answer(POLL, 200, json!({ "status": said }));
        assert_eq!(page.poll_sign_in().1, json!({ "status": said }));
        assert_eq!(state(&page)["account"]["pending"], Value::Null);
    }
    page.start_sign_in();
    world.service.answer(POLL, 410, json!({}));
    assert_eq!(page.poll_sign_in().1["status"], "expired");
    page.start_sign_in();
    world.service.answer(POLL, 503, json!({}));
    assert_eq!(page.poll_sign_in().1["status"], "pending", "it may recover");
    for wrong in [
        json!({"status": "approved"}),
        json!([]),
        json!({"status": "maybe"}),
    ] {
        page.start_sign_in();
        world.service.answer(POLL, 200, wrong.clone());
        assert_eq!(page.poll_sign_in().1["status"], "error", "{wrong}");
    }
    page.start_sign_in();
    page.cancel_sign_in();
    assert_eq!(page.poll_sign_in().1["status"], "none");

    let mut code = world.service.code();
    code["expiresIn"] = 1.into();
    world.service.answer(START, 200, code);
    page.start_sign_in();
    std::thread::sleep(std::time::Duration::from_millis(1100));
    assert_eq!(page.poll_sign_in().1["status"], "none");
    assert!(world.safe.held().is_empty());

    // It opens in the browser, so it must be a page of the service.
    let own = world.service.url.clone();
    for url in [
        "https://evil.example/verify".to_string(),
        format!("{own}@evil.example/"),
        format!("{own}\\@evil.example/"),
        format!("{own}/a b"),
        "javascript:alert(1)".into(),
        own.replace("http:", "https:"),
    ] {
        let mut code = world.service.code();
        code["verifyUrl"] = url.clone().into();
        world.service.answer(START, 200, code);
        let (status, said) = page.start_sign_in();
        assert_eq!(
            (status, &said["error"]),
            (502, &json!("account_error")),
            "{url}"
        );
        assert_eq!(state(&page)["account"]["pending"], Value::Null);
    }
}

#[test]
fn without_a_keyring_nothing_is_stored_and_nobody_is_asked() {
    let world = World::new();
    *world.safe.0.lock().unwrap() = None;
    let page = world.page();
    let account = &state(&page)["account"];
    assert_eq!(
        (&account["keyring"], &account["signed_in"]),
        (&json!(false), &json!(false))
    );
    assert_eq!(account["keyring_error"], "no keyring");
    let (status, said) = page.start_sign_in();
    assert_eq!(
        (status, &said["error"]),
        (503, &json!("keyring_unavailable"))
    );
    assert!(world.service.asked().is_empty());
}

#[test]
fn a_token_goes_only_to_who_gave_it() {
    let world = World::new();
    world.sign_in(&world.page(), "tok");
    // The settings of some project name another service.
    let other = Service::new();
    let page = world.page_with(Plugins {
        account_base: other.url.clone(),
        ..Plugins::default()
    });
    assert_eq!(state(&page)["account"]["signed_in"], false);
    assert_eq!(action(&page), "sign_in");
    assert_eq!(page.install("pro").0, 401);
    page.sign_out();
    assert!(other.asked().iter().all(|asked| asked.token.is_none()));
}

#[test]
fn the_address_of_the_service_must_be_a_safe_one() {
    for good in [
        "https://cymatix.tech",
        "https://cymatix.tech/",
        "http://127.0.0.1:87",
        "http://localhost:3000",
        "http://[::1]:5",
    ] {
        assert_eq!(base_url(good).unwrap(), good.trim_end_matches('/'));
    }
    for bad in [
        "http://cymatix.tech",
        "ftp://a.b",
        "",
        "https://",
        "https://me@a.b",
        "https://a.b/path",
        "https://a.b/?x=1",
        "https://a.b/#x",
        "no url",
    ] {
        assert!(base_url(bad).is_err(), "{bad}");
    }
    let world = World::new();
    let page = world.page_with(Plugins {
        account_base: "http://not-local.example".into(),
        ..Plugins::default()
    });
    assert!(state(&page)["account"]["error"].is_string());
    assert_eq!(page.start_sign_in().0, 400);
    assert!(page.catalog(false)["error"].is_string());
}

// -- The catalog and installing ------------------------------------------------

#[test]
fn the_catalog_is_kept_for_a_while() {
    let world = World::new();
    let page = world.page();
    assert_eq!(action(&page), "sign_in");
    page.catalog(false);
    assert_eq!(world.service.asked().len(), 1);
    assert_eq!(world.service.asked()[0].token, None);
    world.service.answer(CATALOG, 500, json!({}));
    let failed = page.catalog(true);
    assert_eq!(failed["plugins"], json!([]));
    assert!(failed["error"].as_str().unwrap().contains("500"));
    world.service.answer(CATALOG, 200, json!({"plugins": []}));
    let empty = page.catalog(true);
    assert_eq!(
        (&empty["plugins"], &empty["error"]),
        (&json!([]), &Value::Null)
    );
}

#[test]
fn installing_updating_and_removing() {
    let world = World::new();
    let page = world.page();
    world.sign_in(&page, "tok");
    assert_eq!(action(&page), "install");
    world.service.answer_bytes(BUNDLE, 200, bundle("1.2.0"));
    let (status, done) = page.install("pro");
    assert_eq!(status, 200, "{done}");
    assert_eq!(
        (&done["version"], &done["restart_required"]),
        (&json!("1.2.0"), &json!(true))
    );
    let asked = world.service.asked().pop().unwrap();
    assert_eq!(asked.token.as_deref(), Some("tok"));
    assert_eq!(asked.query, format!("system={}", system()));
    let after = state(&page);
    assert_eq!(after["installed"][0]["pending"], "install");
    assert_eq!(after["restart_required"], true);
    assert_eq!(action(&page), "installed");

    // After a restart, with a newer one in the catalog.
    let mut newer = catalog(json!([system()]));
    newer["plugins"][0]["latest"]["version"] = "1.3.0".into();
    world.service.answer(CATALOG, 200, newer);
    let page = world.page();
    let row = state(&page)["installed"][0].clone();
    assert_eq!(
        (&row["status"], &row["pending"], &row["signed"]),
        (&json!("loaded"), &Value::Null, &json!(true))
    );
    assert_eq!(action(&page), "update");
    // The service says 1.2.0 and sends another one.
    world.service.answer_bytes(BUNDLE, 200, bundle("1.3.0"));
    let (status, said) = page.install("pro");
    assert_eq!((status, &said["error"]), (422, &json!("verify_failed")));
    assert!(said["message"].as_str().unwrap().contains("1.3.0"));
    assert!(world.ended.lock().unwrap().is_empty());
    assert_eq!(state(&page)["restart_required"], false);
    world.service.answer_bytes(BUNDLE, 200, bundle("1.2.0"));
    assert_eq!(page.install("pro").0, 200);
    assert_eq!(state(&page)["installed"][0]["pending"], "update");
    assert_eq!(
        *world.ended.lock().unwrap(),
        ["pro"],
        "or its file is in use"
    );

    assert_eq!(page.uninstall("pro").0, 200);
    let row = state(&page)["installed"][0].clone();
    assert_eq!(
        (&row["pending"], &row["uninstallable"]),
        (&json!("uninstall"), &json!(false))
    );
    assert!(!world.dir.join("plugins/pro").exists());
    assert_eq!(page.uninstall("ghost").0, 404);
    assert_eq!(page.uninstall("../plugins").0, 404);
}

#[test]
fn what_the_service_refuses_is_said() {
    let world = World::new();
    let page = world.page();
    assert_eq!(page.install("pro").0, 401, "nobody is signed in");
    assert_eq!(page.install("nope").0, 404);
    assert_eq!(page.install("../x").0, 400);
    world.sign_in(&page, "tok");
    world
        .service
        .answer(BUNDLE, 403, json!({"error": "no_entitlement"}));
    let (status, said) = page.install("pro");
    assert_eq!((status, &said["error"]), (403, &json!("no_entitlement")));
    assert!(said["pricing_url"].is_string());
    assert_eq!(action(&page), "get_pro");
    for (status, code) in [
        (403, "forbidden"),
        (404, "not_found"),
        (500, "http_error"),
        (302, "http_error"),
    ] {
        world.service.answer(BUNDLE, status, json!({}));
        assert_eq!(page.install("pro").1["error"], code);
    }
    world.service.answer_bytes(BUNDLE, 200, b"no zip".to_vec());
    assert_eq!(page.install("pro").0, 422);
    world
        .service
        .answer_bytes(BUNDLE, 200, vec![0; 64 * 1024 * 1024 + 1]);
    assert_eq!(page.install("pro").1["error"], "too_large");
    assert!(!world.dir.join("plugins").exists());

    // It does not know the token any more.
    world.service.answer(BUNDLE, 401, json!({}));
    assert_eq!(page.install("pro").0, 401);
    assert!(world.safe.held().is_empty());
}

#[test]
fn one_for_other_computers_is_shown_and_cannot_be_installed() {
    let world = World::new();
    world
        .service
        .answer(CATALOG, 200, catalog(json!(["amiga-68k"])));
    let page = world.page();
    world.sign_in(&page, "tok");
    assert_eq!(action(&page), "no_program");
    let (status, said) = page.install("pro");
    assert_eq!((status, &said["error"]), (409, &json!("no_program")));
    let asked = world.service.asked();
    assert!(asked.iter().all(|asked| asked.path != BUNDLE));
}

// -- On and off ----------------------------------------------------------------

#[test]
fn switching_one_off_changes_only_that_line() {
    let world = World::new();
    let page = world.page();
    world.sign_in(&page, "tok");
    world.service.answer_bytes(BUNDLE, 200, bundle("1.2.0"));
    page.install("pro");
    let page = world.page();
    let (status, done) = page.set_enabled("pro", false);
    assert_eq!(
        (status, &done["enabled"], &done["restart_required"]),
        (200, &json!(false), &json!(true))
    );
    let text = world.settings();
    assert!(
        text.starts_with("# mine\n[server]\nport = 11437  # keep\n"),
        "{text}"
    );
    assert!(text.contains("disabled = [\"pro\"]"), "{text}");
    let row = state(&page)["installed"][0].clone();
    assert_eq!(
        (&row["enabled"], &row["pending"]),
        (&json!(false), &json!("disable"))
    );
    page.set_enabled("pro", true);
    assert_eq!(state(&page)["restart_required"], false);
    assert_eq!(page.set_enabled("ghost", false).0, 404);

    let broken = "[server\nport = ";
    std::fs::write(world.dir.join("cymatix.toml"), broken).unwrap();
    assert_eq!(page.set_enabled("pro", false).0, 400);
    assert_eq!(world.settings(), broken);
}

#[test]
fn one_the_settings_require_stays() {
    let world = World::new();
    let page = world.page();
    world.sign_in(&page, "tok");
    world.service.answer_bytes(BUNDLE, 200, bundle("1.2.0"));
    page.install("pro");
    let page = world.page_with(Plugins {
        account_base: world.service.url.clone(),
        required: vec!["pro".into()],
        ..Plugins::default()
    });
    for (status, said) in [page.set_enabled("pro", false), page.uninstall("pro")] {
        assert_eq!((status, &said["error"]), (409, &json!("required")));
    }
    assert!(world.dir.join("plugins/pro").is_dir());
}

#[test]
fn a_sign_in_that_breaks_off_does_not_hand_over_the_old_token() {
    for refused in ["account-origin", "account-email", "account-token"] {
        let world = World::new();
        world.sign_in(&world.page(), "old");
        let other = Service::new();
        let page = world.page_with(Plugins {
            account_base: other.url.clone(),
            ..Plugins::default()
        });
        *world.safe.1.lock().unwrap() = Some(refused);
        page.start_sign_in();
        other.approve("new");
        assert_eq!(page.poll_sign_in().1["status"], "error", "{refused}");
        assert_eq!(state(&page)["account"]["signed_in"], false, "{refused}");
        page.install("pro");
        page.sign_out();
        let asked = other.asked();
        assert!(asked.iter().all(|asked| asked.token.is_none()), "{refused}");
    }
}

#[test]
fn a_token_that_makes_no_sense_is_not_kept() {
    let world = World::new();
    let page = world.page();
    for token in ["x".repeat(5000), "a\nb".into(), "a b".into()] {
        page.start_sign_in();
        world.service.approve(&token);
        assert_eq!(page.poll_sign_in().1["status"], "error");
    }
    assert!(world.safe.held().is_empty());
}
