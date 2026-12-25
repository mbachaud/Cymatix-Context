//! The Support tab of the dashboard: a bug report to download, and the switch
//! of the packet trace. Nothing is sent anywhere.

use std::path::Path;
use std::sync::{Mutex, PoisonError};

use cymatix_core::config::Config;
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
    /// Both take their time and read much, so one after another.
    pub busy: Mutex<()>,
}

fn refused(why: impl Into<String>) -> Answer {
    (400, json!({"error": "bad_request", "message": why.into()}))
}

fn failed(why: impl Into<String>) -> Answer {
    (409, json!({"error": "not_done", "message": why.into()}))
}

impl Support {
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
