//! The Support tab of the dashboard: a bug report to download, and the switch
//! of the packet trace. Nothing is sent anywhere.

use std::path::Path;
use std::sync::{Mutex, PoisonError};

use cymatix_core::config::Config;
use cymatix_plugins::Found;
use serde_json::{json, Value};

use super::plugin_page::Answer;
use super::OwnEnv;
use crate::commands::report::{make, Asked, Full};
use crate::commands::status::ServerToAsk;
use crate::commands::trace_switch::{in_sentence, look, settings_file, tell, turn, Switch};
use crate::roots::Roots;

/// Longer than any question or answer somebody would paste.
const LONGEST_TEXT: usize = 200_000;

pub struct Support {
    pub roots: Roots,
    pub env: OwnEnv,
    /// The launcher asks for a token, so whoever comes this far is the user.
    pub knows_who_asks: bool,
    /// A plugin decided who may ask the server when the launcher started. It
    /// may still do so, whatever the settings say by now.
    pub had_guard: bool,
    /// Both take their time and read much, so one after another.
    pub busy: Mutex<()>,
}

/// Whether one of these decides who may ask the server.
pub fn has_guard(found: &[Found], config: &Config) -> bool {
    let is_on = |one: &&Found| !config.plugins.disabled.contains(&one.name);
    found.iter().filter(is_on).any(|one| one.controls_access)
}

fn refused(why: impl Into<String>) -> Answer {
    (400, json!({"error": "bad_request", "message": why.into()}))
}

fn failed(why: impl Into<String>) -> Answer {
    (409, json!({"error": "not_done", "message": why.into()}))
}

impl Support {
    /// Everybody with an account on this computer can open a dashboard without
    /// a token. Where the server asks for sign-in they must not get around it
    /// here.
    ///
    /// Reads files, so not for a thread that must not wait.
    pub fn refuse_stranger(&self) -> Option<Answer> {
        if self.knows_who_asks || self.is_open() {
            return None;
        }
        let why =
            "Your server asks for sign-in and this dashboard does not, so it cannot tell who \
                   asks. Use the desktop app, or a terminal: `cymatix-rs report --full`, \
                   `cymatix-rs trace`, and [plugins] in the settings.";
        Some((403, json!({"error": "forbidden", "message": why})))
    }

    /// Whether the server answers everybody on this computer. Not knowing is no.
    fn is_open(&self) -> bool {
        let Ok((config, _)) = Config::load(None, &self.env) else {
            return false;
        };
        let (server, plugins) = (&config.server, &config.plugins);
        if self.had_guard
            || !server.admin_token.is_empty()
            || server.require_auth
            || !plugins.required.is_empty()
        {
            return false;
        }
        let found = cymatix_plugins::find(&config, &self.env, env!("CARGO_PKG_VERSION"));
        found.is_ok_and(|found| !has_guard(&found, &config))
    }

    /// `GET /trace`: what the settings say, and what the running server does.
    pub fn trace(&self, server: String) -> Answer {
        let path = settings_file(None, &self.env).0;
        match Config::load(None, &self.env) {
            Ok((config, _)) => {
                let server = ServerToAsk::At(server);
                (200, look(&path, &config, Some(&server), &self.env))
            }
            Err(e) => failed(e.to_string()),
        }
    }

    /// `POST /trace` with `{"to": "off"}`, `"on"` or `"full"`.
    pub fn switch(&self, server: &str, asked: &Value) -> Answer {
        let (to, level) = match asked["to"].as_str() {
            Some("off") => (Switch::Off, "metadata"),
            Some("on") => (Switch::On, "metadata"),
            Some("full") => (Switch::Full, "full"),
            _ => return refused("to must be off, on or full"),
        };
        if let Some(refused) = self.refuse_stranger() {
            return refused;
        }
        let _one = self.busy.lock().unwrap_or_else(PoisonError::into_inner);
        let path = settings_file(None, &self.env).0;
        let changed = match turn(&path, true, to) {
            Ok(changed) => changed,
            Err(why) => return failed(why),
        };
        let config = Config::load(None, &self.env).ok();
        let told = tell(server, &path, config.as_ref().map(|(config, _)| config));
        let backup = changed.backup.as_deref().map(Path::display);
        let body = json!({
            "ok": true,
            "settings": path.display().to_string(),
            "backup": backup.map(|path| path.to_string()),
            "server": in_sentence(&told, to != Switch::Off, level),
        });
        (200, body)
    }

    /// `POST /report`. Safe to share unless `"private": true`.
    pub fn report(&self, server: String, asked: &Value) -> Answer {
        let mut texts = ["packet_id", "question", "answer", "expected"].map(|name| {
            let text = asked[name].as_str().map(str::trim);
            text.filter(|text| !text.is_empty()).map(String::from)
        });
        let is_long = |text: &Option<String>| text.as_ref().is_some_and(|t| t.len() > LONGEST_TEXT);
        if texts.iter().any(is_long) {
            return refused("one of the texts is too long");
        }
        let is_private = asked["private"] == true;
        let [packet_id, question, answer, expected] = texts.each_mut().map(Option::take);
        if !is_private
            && [&question, &answer, &expected]
                .iter()
                .any(|text| text.is_some())
        {
            // They would be left out, and nobody would know.
            return refused("a question or an answer is only for a private report");
        }
        if let Some(refused) = self.refuse_stranger().filter(|_| is_private) {
            return refused;
        }
        let asked = Asked {
            packet_id,
            full: is_private.then_some(Full {
                question,
                answer,
                expected,
            }),
            server: Some(ServerToAsk::At(server)),
            ..Asked::default()
        };
        let _one = self.busy.lock().unwrap_or_else(PoisonError::into_inner);
        let made = make(&asked, &self.roots, &self.env);
        let made = made.and_then(|report| Ok((report.file_name()?, report)));
        match made {
            Ok((name, report)) => {
                let body = json!({
                    "file_name": name,
                    "private": report.is_private,
                    "summary": report.summary,
                    "notes": report.notes,
                    "text": report.text,
                });
                (200, body)
            }
            Err(why) => failed(why),
        }
    }
}
