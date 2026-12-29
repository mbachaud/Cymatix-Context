//! How long the parts of the last answers took, for whoever watches the
//! server (`_stage_timer` and its ring in `context_manager.py`).

use std::cell::{Cell, RefCell};
use std::collections::VecDeque;
use std::sync::{Mutex, PoisonError};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use serde_json::{Map, Value};

use crate::metrics;
use crate::pytext::round_to;
use crate::registry::random_id;

/// So many parts are kept, of about eighteen answers.
pub const KEPT: usize = 128;

#[derive(Debug, Clone, Serialize)]
pub struct Stage {
    pub request_id: String,
    pub stage: &'static str,
    pub ms: f64,
    /// When it ended, by the real clock.
    pub ts: f64,
    #[serde(flatten)]
    pub more: Map<String, Value>,
}

/// The parts of one answer, timed one after the other.
pub struct Stages {
    id: String,
    since: Cell<Instant>,
    done: RefCell<Vec<Stage>>,
}

impl Default for Stages {
    fn default() -> Self {
        let mut id = random_id().unwrap_or_default();
        id.truncate(12);
        Self {
            id,
            since: Cell::new(Instant::now()),
            done: RefCell::default(),
        }
    }
}

impl Stages {
    /// What happened since the last part belongs to none.
    pub fn skip(&self) {
        self.since.set(Instant::now());
    }

    pub fn done(&self, stage: &'static str) {
        self.done_with(stage, Map::new());
    }

    pub fn done_with(&self, stage: &'static str, more: Map<String, Value>) {
        let took = self.since.replace(Instant::now()).elapsed();
        let now = SystemTime::now().duration_since(UNIX_EPOCH);
        self.done.borrow_mut().push(Stage {
            request_id: self.id.clone(),
            stage,
            ms: round_to(took.as_secs_f64() * 1000.0, 3),
            ts: now.map_or(0.0, |now| now.as_secs_f64()),
            more,
        });
    }
}

/// The last parts of all answers.
pub struct Recent {
    is_on: bool,
    kept: Mutex<VecDeque<Stage>>,
}

impl Recent {
    /// `CYMATIX_PIPELINE_RING=0` keeps nothing.
    pub fn new(env: &dyn Fn(&str) -> Option<String>) -> Self {
        let is_off = env("CYMATIX_PIPELINE_RING").is_some_and(|value| {
            let value = value.trim().to_lowercase();
            ["0", "false", "off", "no"].contains(&value.as_str())
        });
        Self {
            is_on: !is_off,
            kept: Mutex::default(),
        }
    }

    pub fn add(&self, stages: Stages) {
        for stage in stages.done.borrow().iter() {
            let (seconds, labels) = (stage.ms / 1000.0, [("stage", stage.stage)]);
            metrics::measure("cymatix_pipeline_stage_seconds", seconds, &labels);
        }
        if !self.is_on {
            return;
        }
        let mut kept = self.kept.lock().unwrap_or_else(PoisonError::into_inner);
        kept.extend(stages.done.into_inner());
        let surplus = kept.len().saturating_sub(KEPT);
        kept.drain(..surplus);
    }

    /// The newest `limit`, oldest first.
    pub fn last(&self, limit: usize) -> Vec<Stage> {
        let kept = self.kept.lock().unwrap_or_else(PoisonError::into_inner);
        let from = kept.len().saturating_sub(limit);
        kept.range(from..).cloned().collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_newest_parts_are_kept() {
        let recent = Recent::new(&|_| None);
        for n in 0..100 {
            let stages = Stages::default();
            stages.done("express");
            stages.done_with("assemble", Map::from_iter([("n".into(), n.into())]));
            recent.add(stages);
        }
        assert_eq!(recent.last(500).len(), KEPT);
        let last = recent.last(3);
        assert_eq!(last.len(), 3);
        assert_eq!(last[2].more["n"], 99);
        assert_eq!(last[1].request_id, last[2].request_id);
        assert_ne!(last[0].request_id, last[2].request_id);
    }
}
