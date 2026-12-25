//! The plugins in the dashboard (`docs/plugins.md`). What they say is shown as
//! text; nothing of it is taken as HTML.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Mutex, PoisonError};
use std::time::{Duration, Instant};

use base64::prelude::{Engine as _, BASE64_STANDARD};
use cymatix_core::config::Config;
use cymatix_plugins::{
    default_folder, discover, Belongs, Found, Host, Part, Problem, Rules, TRUSTED,
};
use serde_json::{json, Value};

use crate::commands::Env;
use crate::roots::Roots;

/// One that did not answer is left alone for a while: the page asks every two
/// seconds and would wait for it each time.
const REST: Duration = Duration::from_secs(30);
const LARGEST_IMAGE: usize = 256 * 1024;
const MOST_ITEMS: usize = 100;

pub struct Plugins {
    found: Vec<Found>,
    host: Host,
    resting: Mutex<HashMap<(String, Part), Instant>>,
}

/// Everything in the plugin folder.
pub fn find(config: &Config, roots: &Roots, env: Env<'_>) -> Vec<Found> {
    let settings = &config.plugins;
    let mut allows_unsigned = env("CYMATIX_ALLOW_UNSIGNED_PLUGINS").as_deref() == Some("1");
    if allows_unsigned && !settings.dir.is_empty() && config.source.via == "cwd" {
        // They came with whatever project this is, and so did the plugins.
        log::warn!(
            "[plugins] dir in the cymatix.toml of this folder leads to signed plugins only; name \
             that file in CYMATIX_CONFIG to allow others"
        );
        allows_unsigned = false;
    }
    let folder = match settings.dir.as_str() {
        "" => default_folder(&env),
        dir => Some(roots.cwd.join(dir)),
    };
    let rules = Rules {
        keys: TRUSTED,
        allows_unsigned,
        core: env!("CARGO_PKG_VERSION"),
    };
    folder.map_or_else(Vec::new, |folder| discover(settings, &folder, &rules))
}

/// Where each plugin has a folder for its own files.
pub fn data(roots: &Roots) -> PathBuf {
    roots.state.join("plugin-data")
}

impl Plugins {
    pub fn start(found: Vec<Found>, url: String, roots: &Roots) -> Self {
        let belongs = Belongs {
            role: "launcher",
            url,
            data: data(roots),
        };
        Self {
            host: Host::start(found.clone(), belongs),
            found,
            resting: Mutex::default(),
        }
    }

    pub fn stop(&self) {
        self.host.stop();
    }

    /// Asks one for something the page shows.
    fn ask(&self, name: &str, part: Part) -> Option<Value> {
        let resting = || self.resting.lock().unwrap_or_else(PoisonError::into_inner);
        let key = (name.to_string(), part);
        if resting()
            .get(&key)
            .is_some_and(|until| Instant::now() < *until)
        {
            return None;
        }
        match self.host.call(name, part, &json!({})) {
            Ok(answer) => Some(answer),
            Err(problem) => {
                if let Problem::BadAnswer(why) = &problem {
                    log::warn!("plugin {name}, {}: {why}", part.name());
                    resting().insert(key, Instant::now() + REST);
                }
                None
            }
        }
    }

    /// Asks all that offer this, at the same time.
    fn ask_all(&self, part: Part) -> Vec<(&str, Option<Value>)> {
        let names = self.host.with(part);
        std::thread::scope(|scope| {
            let asked: Vec<_> = names
                .iter()
                .map(|name| (*name, scope.spawn(move || self.ask(name, part))))
                .collect();
            let answers = asked.into_iter();
            answers
                .map(|(name, asked)| (name, asked.join().unwrap_or_default()))
                .collect()
        })
    }

    /// `GET /api/plugins`
    pub fn list(&self) -> Value {
        let (menus, states) = std::thread::scope(|scope| {
            let menus = scope.spawn(|| self.ask_all(Part::Menu));
            let states = self.ask_all(Part::Status);
            (menus.join().unwrap_or_default(), states)
        });
        let answer = |all: &[(&str, Option<Value>)], name: &str| {
            let found = all.iter().find(|(other, _)| *other == name);
            found.map(|(_, answer)| answer.clone())
        };
        let rows = self.found.iter().map(|one| {
            let menu = answer(&menus, &one.name).flatten().unwrap_or_default();
            json!({
                "name": one.name,
                "version": one.version,
                "source": "directory",
                "signed": one.is_signed,
                "status": if one.plugin.is_ok() { "loaded" } else { "skipped" },
                "reason": one.plugin.as_ref().err(),
                "menu": menu_items(&menu),
                "status_info": match (&one.plugin, answer(&states, &one.name)) {
                    (Err(why), _) => json!({"level": "warn", "text": why}),
                    (_, Some(Some(status))) => status_shown(&status),
                    (_, Some(None)) => json!({"level": "error", "text": "it does not answer"}),
                    (_, None) => json!({"level": "ok", "text": ""}),
                },
            })
        });
        json!({"plugins": rows.collect::<Vec<_>>(), "services": self.host.status()})
    }

    /// What the page renders as panels.
    pub fn panels(&self) -> Vec<Value> {
        let answers = self.ask_all(Part::Panels).into_iter();
        let answers = answers.filter_map(|(name, answer)| Some((name, answer?)));
        let panels = answers.flat_map(|(name, answer)| {
            let panels = answer["panels"].as_array().cloned().unwrap_or_default();
            panels.into_iter().filter_map(move |panel| {
                let id = panel["id"].as_str().filter(|id| is_word(id))?;
                let items = panel["items"].as_array()?.iter().take(MOST_ITEMS);
                Some(json!({
                    "id": format!("plugin-{name}-{id}"),
                    "title": panel["title"].as_str()?,
                    "plugin": name,
                    "rows": items.filter_map(item).collect::<Vec<_>>(),
                }))
            })
        });
        panels.collect()
    }

    /// Somebody pressed a button.
    pub fn act(&self, name: &str, id: &str) -> Result<Value, Problem> {
        let answer = self.host.call(name, Part::Action, &json!({"id": id}))?;
        let mut shown = json!({});
        if let Some(message) = answer["message"].as_str() {
            shown["message"] = message.into();
        }
        if let Some(url) = answer["open"].as_str().filter(|url| is_https(url)) {
            shown["open"] = url.into();
        }
        Ok(shown)
    }

    /// Hands a request for one of its pages to the plugin.
    pub fn page(&self, name: &str, request: &Value) -> Result<Page, Problem> {
        let answer = self.host.call(name, Part::Pages, request)?;
        let bad = |why: &str| Problem::BadAnswer(why.into());
        let status = answer["status"].as_u64().unwrap_or(200);
        let body = match (answer["body"].as_str(), answer["body_base64"].as_str()) {
            (Some(text), _) => text.as_bytes().to_vec(),
            (None, Some(coded)) => {
                let bytes = BASE64_STANDARD.decode(coded);
                bytes.map_err(|_| bad("its body is no base64"))?
            }
            (None, None) => Vec::new(),
        };
        let kind = answer["content_type"]
            .as_str()
            .unwrap_or("text/plain; charset=utf-8");
        let is_plain = kind.bytes().all(|b| (b' '..=b'~').contains(&b));
        Ok(Page {
            status: u16::try_from(status)
                .ok()
                .filter(|s| (200..600).contains(s))
                .ok_or_else(|| bad("its status"))?,
            kind: is_plain
                .then(|| kind.to_string())
                .ok_or_else(|| bad("its content type"))?,
            body,
        })
    }
}

pub struct Page {
    pub status: u16,
    pub kind: String,
    pub body: Vec<u8>,
}

/// It becomes a part of an address or of an element's name.
fn is_word(text: &str) -> bool {
    let is_plain = |b: u8| b.is_ascii_alphanumeric() || b"-_.".contains(&b);
    (1..=64).contains(&text.len()) && text.bytes().all(is_plain)
}

fn is_https(url: &str) -> bool {
    url.starts_with("https://") && !url.contains(|c: char| c <= ' ' || c == '\u{7f}')
}

fn menu_items(answer: &Value) -> Vec<Value> {
    let items = answer["items"].as_array().into_iter().flatten();
    let items = items.filter_map(|item| {
        Some(json!({
            "id": item["id"].as_str().filter(|id| is_word(id))?,
            "label": item["label"].as_str()?,
            "enabled": item["enabled"] != false,
        }))
    });
    items.take(MOST_ITEMS).collect()
}

fn status_shown(answer: &Value) -> Value {
    let level = answer["level"].as_str().unwrap_or_default();
    match (level, answer["text"].as_str()) {
        ("ok" | "warn" | "error", Some(text)) => json!({"level": level, "text": text}),
        _ => json!({"level": "error", "text": "its status makes no sense"}),
    }
}

/// An item of a panel, or `None` for one this version cannot show.
fn item(item: &Value) -> Option<Value> {
    let text = |name: &str| item[name].as_str();
    if let Some(line) = text("text") {
        let tone = text("tone").unwrap_or("normal");
        let is_known = ["normal", "muted", "ok", "warn", "error"].contains(&tone);
        return Some(json!({"text": line, "tone": if is_known { tone } else { "normal" }}));
    }
    if let (Some(label), Some(value)) = (text("label"), text("value")) {
        return Some(json!({"label": label, "value": value}));
    }
    if let (Some(button), Some(action)) = (text("button"), text("action")) {
        let action = Some(action).filter(|action| is_word(action))?;
        return Some(json!({"button": button, "action": action, "confirm": text("confirm")}));
    }
    if let Some(image) = text("image").filter(|image| image.len() <= LARGEST_IMAGE / 3 * 4 + 4) {
        let bytes = BASE64_STANDARD.decode(image).ok()?;
        let is_png = bytes.starts_with(b"\x89PNG\r\n\x1a\n");
        return is_png.then(|| json!({"image": image, "alt": text("alt").unwrap_or_default()}));
    }
    let (link, url) = (text("link")?, text("url").filter(|url| is_https(url))?);
    Some(json!({"link": link, "url": url}))
}
