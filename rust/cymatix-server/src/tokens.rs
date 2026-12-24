//! How many tokens went through the model proxy, since the start and ever
//! (`telemetry/metrics.py`). The second count is kept in `metrics.json` next
//! to the store, in the form Python writes.

use std::io;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, PoisonError};
use std::time::{SystemTime, UNIX_EPOCH};

use cymatix_core::signals::py_int;
use serde_json::{json, Value};

/// The file is written at most this often, and at the end.
const PERSIST_INTERVAL_S: f64 = 30.0;

#[derive(Clone, Copy, Default)]
struct Counts {
    prompt: i64,
    completion: i64,
    /// Worked out from the length of the text, when the model did not say.
    estimated_prompt: i64,
    estimated_completion: i64,
}

impl Counts {
    fn add(&mut self, prompt: i64, completion: i64, estimated: bool) {
        let (p, c) = match estimated {
            true => (&mut self.estimated_prompt, &mut self.estimated_completion),
            false => (&mut self.prompt, &mut self.completion),
        };
        *p = p.saturating_add(prompt);
        *c = c.saturating_add(completion);
    }

    fn as_json(&self) -> Value {
        json!({
            "prompt_tokens": self.prompt,
            "completion_tokens": self.completion,
            "total": self.prompt.saturating_add(self.completion),
            "estimated_prompt_tokens": self.estimated_prompt,
            "estimated_completion_tokens": self.estimated_completion,
            "estimated_total": self.estimated_prompt.saturating_add(self.estimated_completion),
        })
    }
}

struct State {
    session: Counts,
    lifetime: Counts,
    started_at: f64,
    first_seen_at: f64,
    persisted_at: f64,
}

pub struct TokenCounter {
    path: PathBuf,
    /// A read-only server counts, and writes no file.
    persists: bool,
    state: Mutex<State>,
}

fn now() -> f64 {
    let since = SystemTime::now().duration_since(UNIX_EPOCH);
    since.unwrap_or_default().as_secs_f64()
}

impl TokenCounter {
    /// Goes on from the counts in the file. One that cannot be read counts as
    /// none, and is replaced.
    pub fn open(path: &Path, persists: bool) -> Self {
        let saved = match std::fs::read(path) {
            Ok(text) => serde_json::from_slice(&text).unwrap_or_else(|e| {
                log::warn!("{} is damaged, counting from zero: {e}", path.display());
                Value::Null
            }),
            Err(e) => {
                if e.kind() != io::ErrorKind::NotFound {
                    log::warn!("cannot read {}: {e}", path.display());
                }
                Value::Null
            }
        };
        let count = |name: &str| saved[name].as_i64().unwrap_or(0).max(0);
        let now = now();
        let state = State {
            session: Counts::default(),
            lifetime: Counts {
                prompt: count("prompt_tokens"),
                completion: count("completion_tokens"),
                estimated_prompt: count("estimated_prompt_tokens"),
                estimated_completion: count("estimated_completion_tokens"),
            },
            started_at: now,
            first_seen_at: saved["first_seen_at"].as_f64().unwrap_or(now),
            persisted_at: now,
        };
        Self {
            path: path.to_path_buf(),
            persists,
            state: Mutex::new(state),
        }
    }

    pub fn add(&self, prompt: i64, completion: i64, estimated: bool) {
        if prompt < 0 || completion < 0 {
            log::warn!("a negative number of tokens was not counted");
            return;
        }
        let mut state = self.lock();
        state.session.add(prompt, completion, estimated);
        state.lifetime.add(prompt, completion, estimated);
        if now() - state.persisted_at >= PERSIST_INTERVAL_S {
            self.persist(&mut state);
        }
    }

    /// Adds the counts a model server sent. `false` when there are none in it.
    pub fn add_usage(&self, usage: &Value) -> bool {
        let count = |name: &str| usage.get(name).map_or(Some(0), py_int);
        let counts = (count("prompt_tokens"), count("completion_tokens"));
        match counts {
            _ if !usage.is_object() => false,
            (None, _) | (_, None) | (Some(0), Some(0)) => false,
            (Some(prompt), Some(completion)) => {
                self.add(prompt, completion, false);
                true
            }
        }
    }

    /// `GET /metrics/tokens`
    pub fn snapshot(&self) -> Value {
        let state = self.lock();
        let mut session = state.session.as_json();
        session["started_at"] = state.started_at.into();
        let mut lifetime = state.lifetime.as_json();
        lifetime["first_seen_at"] = state.first_seen_at.into();
        json!({
            "session": session,
            "lifetime": lifetime,
            "persist_path": self.path.to_string_lossy(),
            "persist_interval_s": PERSIST_INTERVAL_S,
        })
    }

    /// Writes the file now.
    pub fn flush(&self) {
        self.persist(&mut self.lock());
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn persist(&self, state: &mut State) {
        if !self.persists {
            return;
        }
        state.persisted_at = now();
        let counts = json!({
            "completion_tokens": state.lifetime.completion,
            "estimated_completion_tokens": state.lifetime.estimated_completion,
            "estimated_prompt_tokens": state.lifetime.estimated_prompt,
            "first_seen_at": state.first_seen_at,
            "prompt_tokens": state.lifetime.prompt,
            "updated_at": state.persisted_at,
        });
        // A reader sees the old file or the new one, never half of one.
        let half = format!("metrics_{}.tmp", std::process::id());
        let half = self.path.with_file_name(half);
        let written = std::fs::write(&half, format!("{counts:#}"));
        if let Err(e) = written.and_then(|()| std::fs::rename(&half, &self.path)) {
            log::warn!("the token counts were not saved: {e}");
            let _ = std::fs::remove_file(&half);
        }
    }
}
