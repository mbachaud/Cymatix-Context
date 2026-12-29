//! Numbers for whoever watches many servers at once. The names and labels are
//! those of `telemetry/otel.py`, which our Grafana dashboards ask for.
//!
//! One switchboard for the whole program, as in Python: these numbers come
//! from everywhere, and nearly nobody turns them on. Until then every call
//! here ends at once.

use std::sync::OnceLock;
use std::time::Instant;

use serde_json::Value;

use crate::party;
use crate::signals::{is_true, py_str};

pub type Labels<'a> = &'a [(&'static str, &'a str)];

/// Where the numbers go. No call may wait for anything.
pub trait Sink: Send + Sync {
    fn count(&self, name: &'static str, by: u64, labels: Labels<'_>);
    /// One value of many, to see how they spread.
    fn measure(&self, name: &'static str, value: f64, labels: Labels<'_>);
    /// How it stands now.
    fn set(&self, name: &'static str, value: f64, labels: Labels<'_>);
}

static SINK: OnceLock<Box<dyn Sink>> = OnceLock::new();

/// Turns them on, once and for good. `false` when they were on already.
pub fn send_to(sink: Box<dyn Sink>) -> bool {
    SINK.set(sink).is_ok()
}

pub fn is_on() -> bool {
    SINK.get().is_some()
}

pub fn count(name: &'static str, by: u64, labels: Labels<'_>) {
    if let Some(sink) = SINK.get() {
        sink.count(name, by, labels);
    }
}

pub fn measure(name: &'static str, value: f64, labels: Labels<'_>) {
    if let Some(sink) = SINK.get() {
        sink.measure(name, value, labels);
    }
}

pub fn set(name: &'static str, value: f64, labels: Labels<'_>) {
    if let Some(sink) = SINK.get() {
        sink.set(name, value, labels);
    }
}

/// How long one part of a search takes.
pub fn timed<T>(signal: &'static str, work: impl FnOnce() -> T) -> T {
    let started = Instant::now();
    let done = work();
    let took = started.elapsed().as_secs_f64();
    measure("cymatix_genome_signal_seconds", took, &[("signal", signal)]);
    done
}

/// Which programs are told apart. The others are one, so that no caller can
/// make a new series with every request.
const AGENTS: [&str; 7] = [
    "laude", "raude", "taude", "gemini", "codex", "claude", "manual",
];

/// Who asks, as a label: `_resolve_caller_agent` in `server/helpers.py`.
pub(crate) struct Agents {
    known: Vec<String>,
    /// `CYMATIX_AGENT`: who asks when a request does not say.
    default: Option<String>,
}

impl Agents {
    /// `CYMATIX_AGENT_ALLOW` names more of them.
    pub fn new(env: &dyn Fn(&str) -> Option<String>) -> Self {
        let more = env("CYMATIX_AGENT_ALLOW").unwrap_or_default();
        let more = more.split(',').filter_map(party::name);
        Self {
            known: AGENTS.into_iter().map(String::from).chain(more).collect(),
            default: env("CYMATIX_AGENT").as_deref().and_then(party::name),
        }
    }

    pub fn label(&self, field: Option<&Value>, header: Option<&str>) -> &str {
        let field = field.filter(|field| is_true(field)).map(py_str);
        let said = field.as_deref().and_then(party::name);
        let said = said.or_else(|| header.and_then(party::name));
        let Some(said) = said.as_ref().or(self.default.as_ref()) else {
            return "unknown";
        };
        let known = self.known.iter().find(|known| *known == said);
        known.map_or("other", String::as_str)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_known_agents_get_a_label_of_their_own() {
        let none = Agents::new(&|_| None);
        assert_eq!(none.label(None, None), "unknown");
        assert_eq!(none.label(Some(&" Codex ".into()), Some("claude")), "codex");
        assert_eq!(none.label(Some(&"  ".into()), Some("claude")), "claude");
        assert_eq!(none.label(Some(&"somebody".into()), None), "other");

        let set = Agents::new(&|name| match name {
            "CYMATIX_AGENT_ALLOW" => Some("Mine, ,yours".into()),
            "CYMATIX_AGENT" => Some("mine".into()),
            _ => None,
        });
        assert_eq!(set.label(None, None), "mine");
        assert_eq!(set.label(Some(&"yours".into()), None), "yours");
    }
}
