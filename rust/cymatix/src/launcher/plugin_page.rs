//! What the Plugins page of the dashboard shows and does
//! (`plugins/manager.py`, `launcher/routes_plugins.py`).
//!
//! Plugins are looked for when the launcher starts. What is changed here
//! therefore counts from the next start, and the page says so.

use std::collections::{BTreeMap, HashSet};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use cymatix_core::config::Plugins;
use cymatix_plugins::{
    install, is_good_name, remove, system, Entry, Found, Install, Key, NotDone, Shown,
};
use reqwest::blocking::Client;
use serde_json::{json, Map, Value};

use super::account::{base_url, client, json_of, way, Account, Safe, Trouble};
use crate::chats::{entries, toml};

const CATALOG_KEPT: Duration = Duration::from_secs(600);
const LARGEST_BUNDLE: usize = 64 * 1024 * 1024;
/// For a whole bundle.
const DOWNLOAD_WITHIN: Duration = Duration::from_secs(600);

/// The status and the body.
pub type Answer = (u16, Value);

pub struct Setup {
    /// Everything in the plugin folder.
    pub found: Vec<Found>,
    /// The settings this launcher started with.
    pub plugins: Plugins,
    pub settings: PathBuf,
    /// The plugin folder.
    pub root: Option<PathBuf>,
    pub keys: Vec<Key>,
    /// The version of this program.
    pub core: String,
    pub safe: Box<dyn Safe>,
    /// Ends a plugin that the launcher runs, so that its files are free.
    pub end: Box<dyn Fn(&str) + Send + Sync>,
}

/// With a service that can be asked.
struct Service {
    base: String,
    http: Client,
    account: Account,
}

pub struct PluginPage {
    found: Vec<Found>,
    plugins: Plugins,
    settings: PathBuf,
    root: Option<PathBuf>,
    keys: Vec<Key>,
    core: String,
    end: Box<dyn Fn(&str) + Send + Sync>,
    service: Result<Service, String>,
    now: Mutex<Now>,
    /// One change of the folder or of the settings after another.
    changing: Mutex<()>,
}

/// What happened since the start.
#[derive(Default)]
struct Now {
    /// `install`, `update` or `uninstall`, with the new version
    changes: BTreeMap<String, (&'static str, String)>,
    /// Those this account may not have.
    refused: HashSet<String>,
    catalog: Option<(Instant, Vec<Entry>)>,
}

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(PoisonError::into_inner)
}

fn not_done(code: &'static str, text: impl Into<String>) -> NotDone {
    NotDone::new(code, text)
}

fn status_of(code: &str) -> u16 {
    match code {
        "unavailable" | "bad_name" | "config_error" => 400,
        "unauthorized" | "sign_in_required" => 401,
        "no_entitlement" | "forbidden" => 403,
        "not_found" | "not_installed" => 404,
        "in_use" | "unsafe_target" | "no_program" | "required" => 409,
        "verify_failed" | "bad_bundle" | "too_large" => 422,
        "io_error" => 500,
        "keyring_unavailable" => 503,
        _ => 502,
    }
}

impl PluginPage {
    pub fn new(setup: Setup) -> Self {
        let base = base_url(&setup.plugins.account_base);
        let service = base.map(|base| Service {
            http: client(&base),
            account: Account::new(base.clone(), setup.safe),
            base,
        });
        Self {
            found: setup.found,
            plugins: setup.plugins,
            settings: setup.settings,
            root: setup.root,
            keys: setup.keys,
            core: setup.core,
            end: setup.end,
            service: service.map_err(|why| format!("[plugins] {why}")),
            now: Mutex::default(),
            changing: Mutex::default(),
        }
    }

    fn service(&self) -> Result<&Service, NotDone> {
        let service = self.service.as_ref();
        service.map_err(|why| not_done("unavailable", why.clone()))
    }

    fn pricing(&self) -> Option<String> {
        let service = self.service.as_ref().ok();
        service.map(|service| format!("{}/pricing", service.base))
    }

    fn answer(&self, done: Result<Value, NotDone>) -> Answer {
        match done {
            Ok(body) => (200, body),
            Err(NotDone { code, text }) => {
                let mut body = json!({"error": code, "message": text});
                if code == "no_entitlement" {
                    body["pricing_url"] = self.pricing().into();
                }
                (status_of(code), body)
            }
        }
    }

    // -- What there is ---------------------------------------------------------

    /// `[plugins] disabled` as the file says it now.
    fn disabled(&self) -> Vec<String> {
        let text = std::fs::read_to_string(&self.settings);
        let read = text.ok().and_then(|text| toml::read(&text).ok());
        let Some(settings) = read else {
            return self.plugins.disabled.clone();
        };
        let names = settings.get("plugins").map(|section| &section["disabled"]);
        let names = names.and_then(Value::as_array).into_iter().flatten();
        names.filter_map(Value::as_str).map(String::from).collect()
    }

    /// One for each plugin; `panels` finds what it shows on the dashboard.
    fn rows(&self, panels: &dyn Fn(&str) -> Vec<Value>) -> Vec<Value> {
        let disabled = self.disabled();
        let is_on = |name: &String| !disabled.contains(name);
        let changes = held(&self.now).changes.clone();
        let mut rows = Vec::new();
        for one in &self.found {
            let name = &one.name;
            let change = changes.get(name);
            let was_on = !self.plugins.disabled.contains(name);
            let pending = match change {
                Some((change, _)) => Some(*change),
                None if is_on(name) == was_on => None,
                None if was_on => Some("disable"),
                None => Some("enable"),
            };
            let version = change.filter(|(change, _)| *change != "uninstall");
            let runs = one.plugin.is_ok();
            rows.push(json!({
                "name": name,
                "version": version.map_or(&one.version, |(_, version)| version),
                "source": "directory",
                "signed": one.is_signed,
                "status": if runs { "loaded" } else { "skipped" },
                "reason": one.plugin.as_ref().err(),
                "enabled": is_on(name),
                "uninstallable": pending != Some("uninstall"),
                "pending": pending,
                "panels": if runs { panels(name) } else { Vec::new() },
            }));
        }
        let is_new = |name: &String| self.found.iter().all(|one| one.name != *name);
        for (name, (_, version)) in changes.iter().filter(|(name, _)| is_new(name)) {
            rows.push(json!({
                "name": name,
                "version": version,
                "source": "directory",
                "signed": true,
                "status": "pending",
                "reason": "installed; restart to load",
                "enabled": is_on(name),
                "uninstallable": true,
                "pending": "install",
                "panels": [],
            }));
        }
        rows
    }

    fn known(&self, name: &str) -> Option<Value> {
        let mut rows = self.rows(&|_| Vec::new()).into_iter();
        rows.find(|row| row["name"] == name)
    }

    fn needs_restart(&self) -> bool {
        let rows = self.rows(&|_| Vec::new());
        rows.iter().any(|row| !row["pending"].is_null())
    }

    /// `GET /state`
    pub fn state(&self, panels: &dyn Fn(&str) -> Vec<Value>) -> Value {
        let rows = self.rows(panels);
        let mut account = match &self.service {
            Ok(service) => service.account.status(),
            Err(_) => json!({"signed_in": false, "email": null, "keyring": true,
                             "keyring_error": null, "pending": null}),
        };
        account["error"] = self.service.as_ref().err().cloned().into();
        let shown = |path: &Path| path.to_string_lossy().into_owned();
        json!({
            "restart_required": rows.iter().any(|row| !row["pending"].is_null()),
            "installed": rows,
            "account": account,
            "plugin_dir": self.root.as_deref().map(shown),
            "config_path": shown(&self.settings),
            "account_base": self.service.as_ref().ok().map(|service| &service.base),
            "pricing_url": self.pricing(),
            "trusted_publishers": self.keys.len(),
            "plugins_enabled": self.plugins.enabled,
        })
    }

    // -- The catalog -----------------------------------------------------------

    fn entries(&self, is_anew: bool) -> Result<Vec<Entry>, NotDone> {
        let service = self.service()?;
        if let Some((at, entries)) = held(&self.now).catalog.as_ref().filter(|_| !is_anew) {
            if at.elapsed() < CATALOG_KEPT {
                return Ok(entries.clone());
            }
        }
        let failed = |why: String| not_done("catalog_unavailable", why);
        let asked = service
            .http
            .get(format!("{}/api/plugins/catalog", service.base));
        let answer = asked.send().map_err(|e| {
            let why = way(&e);
            failed(format!("could not reach the plugin catalog ({why})"))
        })?;
        let status = answer.status().as_u16();
        if status != 200 {
            return Err(failed(format!("the plugin catalog answered HTTP {status}")));
        }
        let entries = Entry::read_all(&json_of(answer))
            .map_err(|why| failed(format!("the plugin catalog is malformed: {why}")))?;
        held(&self.now).catalog = Some((Instant::now(), entries.clone()));
        Ok(entries)
    }

    /// `GET /catalog`
    pub fn catalog(&self, is_anew: bool) -> Value {
        let (service, entries) = match (self.service(), self.entries(is_anew)) {
            (Ok(service), Ok(entries)) => (service, entries),
            (Err(e), _) | (_, Err(e)) => return json!({"plugins": [], "error": e.text}),
        };
        let mut rows = self.rows(&|_| Vec::new());
        rows.retain(|row| row["pending"] != "uninstall");
        let is_signed_in = service.account.token().is_some();
        let refused = held(&self.now).refused.clone();
        let views = entries.iter().map(|entry| {
            let row = rows.iter().find(|row| row["name"] == *entry.name);
            entry.view(&Shown {
                installed: row.and_then(|row| row["version"].as_str()),
                is_signed_in,
                lacks_right: refused.contains(&entry.name),
                core: &self.core,
            })
        });
        let views: Vec<Value> = views.collect();
        json!({"plugins": views, "error": null, "pricing_url": self.pricing()})
    }

    // -- The account -----------------------------------------------------------

    fn troubled(trouble: Trouble) -> NotDone {
        match trouble {
            Trouble::NoKeyring(why) => not_done("keyring_unavailable", why),
            Trouble::Service(why) => not_done("account_error", why),
        }
    }

    pub fn start_sign_in(&self) -> Answer {
        let started = self
            .service()
            .and_then(|service| service.account.start().map_err(Self::troubled));
        self.answer(started)
    }

    pub fn poll_sign_in(&self) -> Answer {
        let done = self.service().map(|service| service.account.poll());
        if done.as_ref().is_ok_and(|done| done["status"] == "approved") {
            // Another account may have other rights.
            held(&self.now).refused.clear();
        }
        self.answer(done)
    }

    pub fn cancel_sign_in(&self) -> Answer {
        if let Ok(service) = &self.service {
            service.account.cancel();
        }
        (200, json!({"ok": true}))
    }

    pub fn sign_out(&self) -> Answer {
        let done = self
            .service()
            .and_then(|service| service.account.sign_out().map_err(Self::troubled));
        held(&self.now).refused.clear();
        self.answer(done)
    }

    // -- Changes ---------------------------------------------------------------

    /// Without one of these the server would not start any more.
    fn refuse_required(&self, name: &str) -> Result<(), NotDone> {
        match self.plugins.required.iter().any(|one| one == name) {
            false => Ok(()),
            true => Err(not_done(
                "required",
                format!(
                    "The settings require {name} ([plugins] required). Take it out there first."
                ),
            )),
        }
    }

    pub fn set_enabled(&self, name: &str, is_on: bool) -> Answer {
        self.answer(self.switched(name, is_on))
    }

    fn switched(&self, name: &str, is_on: bool) -> Result<Value, NotDone> {
        let _one = held(&self.changing);
        if self.known(name).is_none() {
            let text = format!("No installed plugin named '{name}'.");
            return Err(not_done("not_found", text));
        }
        if !is_on {
            self.refuse_required(name)?;
        }
        let path = self.settings.display();
        let failed = |why: String| {
            let text = format!("Could not update {path}: {why}");
            not_done("config_error", text)
        };
        let text = match std::fs::read_to_string(&self.settings) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => String::new(),
            read => read.map_err(|e| failed(e.to_string()))?,
        };
        let old = match toml::read(&text).map_err(failed)?.get("plugins") {
            None => Map::new(),
            Some(Value::Object(fields)) => fields.clone(),
            Some(_) => return Err(failed("plugins is not a [plugins] section".into())),
        };
        let names = old.get("disabled").and_then(Value::as_array).cloned();
        let mut names = names.unwrap_or_default();
        let is_off = names.iter().any(|one| one == name);
        if is_off == is_on {
            names.retain(|one| one != name);
            if !is_on {
                names.push(name.into());
            }
            let mut new = old.clone();
            new.insert("disabled".into(), names.into());
            let changed = toml::update(&text, &["plugins"], &old, &new).map_err(failed)?;
            entries::write_file(&self.settings, &changed).map_err(|e| failed(e.to_string()))?;
        }
        Ok(json!({"ok": true, "enabled": is_on, "restart_required": self.needs_restart()}))
    }

    pub fn install(&self, name: &str) -> Answer {
        self.answer(self.installed(name))
    }

    fn installed(&self, name: &str) -> Result<Value, NotDone> {
        let service = self.service()?;
        let Some(root) = &self.root else {
            let text = "There is no plugin folder: set [plugins] dir.";
            return Err(not_done("unavailable", text));
        };
        if !is_good_name(name) {
            return Err(not_done("bad_name", format!("{name:?} is no plugin name.")));
        }
        let find = |is_anew| {
            let entries = self.entries(is_anew)?.into_iter();
            Ok::<_, NotDone>({ entries }.find(|entry| entry.name == name))
        };
        let entry = match find(false)? {
            Some(entry) => entry,
            None => find(true)?.ok_or_else(|| {
                not_done("not_found", format!("{name} is not in the plugin catalog."))
            })?,
        };
        if !entry.fits_this_computer() {
            let text = format!("{} has no program for {}.", entry.title, system());
            return Err(not_done("no_program", text));
        }
        let token = service.account.token();
        if entry.requires.is_some() && token.is_none() {
            let text = "Sign in to Cymatix to install this plugin.";
            return Err(not_done("sign_in_required", text));
        }
        let _one = held(&self.changing);
        let done = service
            .download(name, token.as_deref())
            .and_then(|(zip, version)| {
                install(&Install {
                    zip: &zip,
                    name,
                    root,
                    keys: &self.keys,
                    core: &self.core,
                    version: version.as_deref(),
                    before_replace: &|| (self.end)(name),
                })
            });
        let done = done.inspect_err(|e| match e.code {
            "unauthorized" => {
                if let Err(why) = service.account.forget() {
                    log::warn!("the token that was refused is still in the keyring: {why}");
                }
            }
            "no_entitlement" => _ = held(&self.now).refused.insert(name.into()),
            _ => {}
        })?;
        let mut now = held(&self.now);
        now.refused.remove(name);
        let was_there = done.replaced || self.found.iter().any(|one| one.name == name);
        let change = if was_there { "update" } else { "install" };
        now.changes
            .insert(name.into(), (change, done.version.clone()));
        Ok(
            json!({"name": name, "version": done.version, "replaced": done.replaced,
                  "restart_required": true}),
        )
    }

    pub fn uninstall(&self, name: &str) -> Answer {
        self.answer(self.uninstalled(name))
    }

    fn uninstalled(&self, name: &str) -> Result<Value, NotDone> {
        let _one = held(&self.changing);
        let known = self.known(name);
        let (Some(_), Some(root)) = (known, &self.root) else {
            let text = format!("No installed plugin named '{name}'.");
            return Err(not_done("not_found", text));
        };
        self.refuse_required(name)?;
        (self.end)(name);
        remove(name, root)?;
        let was_there = self.found.iter().any(|one| one.name == name);
        let mut now = held(&self.now);
        now.changes.remove(name);
        // One that came and went since the start changes nothing.
        if was_there {
            let gone = ("uninstall", String::new());
            now.changes.insert(name.into(), gone);
        }
        drop(now);
        Ok(json!({"ok": true, "restart_required": self.needs_restart()}))
    }
}

impl Service {
    /// The bundle, and the version the service says it is. It is told the
    /// system, so that it can send one that is only for that.
    fn download(
        &self,
        name: &str,
        token: Option<&str>,
    ) -> Result<(Vec<u8>, Option<String>), NotDone> {
        let url = format!(
            "{}/api/plugins/{name}/bundle?system={}",
            self.base,
            system()
        );
        let mut asked = self.http.get(url).timeout(DOWNLOAD_WITHIN);
        if let Some(token) = token {
            asked = asked.bearer_auth(token);
        }
        let broken = |why: &str| {
            let text = format!("Could not download the plugin ({why}).");
            not_done("network", text)
        };
        let answer = asked.send().map_err(|e| broken(way(&e)))?;
        match answer.status().as_u16() {
            200 => {}
            401 => {
                let text = "Your Cymatix sign-in is no longer valid. Sign in again.";
                return Err(not_done("unauthorized", text));
            }
            403 if json_of(answer)["error"] == "no_entitlement" => {
                let text = "Your account does not include this plugin.";
                return Err(not_done("no_entitlement", text));
            }
            403 => {
                let text = "The account service refused the download.";
                return Err(not_done("forbidden", text));
            }
            404 => {
                let text = format!("{name} is not available for download.");
                return Err(not_done("not_found", text));
            }
            other => {
                let text = format!("The download failed (HTTP {other}).");
                return Err(not_done("http_error", text));
            }
        }
        let version = answer.headers().get("x-plugin-version");
        let version = version.and_then(|version| version.to_str().ok());
        let version = version.filter(|version| (1..=64).contains(&version.len()));
        let version = version.map(String::from);
        let mut zip = Vec::new();
        let read = answer.take(LARGEST_BUNDLE as u64 + 1).read_to_end(&mut zip);
        read.map_err(|_| broken("the connection broke off"))?;
        if zip.len() > LARGEST_BUNDLE {
            let text = "The plugin bundle is larger than allowed.";
            return Err(not_done("too_large", text));
        }
        Ok((zip, version))
    }
}
