//! What every retrieval stage produced, for comparing engines. The same JSON
//! as `cymatix_context/retrieval/stage_dump.py`.

use indexmap::IndexMap;
use serde_json::{json, Value};

const VERSION: i64 = 1;

pub struct StageDump {
    /// Record only these stages; `None` records all.
    only: Option<Vec<String>>,
    stages: IndexMap<String, Value>,
}

impl StageDump {
    pub fn new(only: Option<Vec<String>>) -> Self {
        Self {
            only,
            stages: IndexMap::new(),
        }
    }

    pub fn wants(&self, stage: &str) -> bool {
        match &self.only {
            None => true,
            Some(names) => names.iter().any(|name| name == stage),
        }
    }

    pub fn put(&mut self, stage: &str, value: Value) {
        if self.wants(stage) {
            self.stages.insert(stage.to_string(), value);
        }
    }

    /// Ids with their scores, in the order given.
    pub fn put_pairs<'a>(&mut self, stage: &str, pairs: impl IntoIterator<Item = (&'a str, f64)>) {
        if self.wants(stage) {
            let pairs = pairs.into_iter().map(|(id, score)| json!([id, score]));
            self.put(stage, pairs.collect());
        }
    }

    /// A score map: best first, ties by id.
    pub fn put_scores<'a>(
        &mut self,
        stage: &str,
        scores: impl IntoIterator<Item = (&'a str, f64)>,
    ) {
        if self.wants(stage) {
            let mut pairs: Vec<_> = scores.into_iter().collect();
            pairs.sort_by(|a, b| b.1.total_cmp(&a.1).then_with(|| a.0.cmp(b.0)));
            self.put_pairs(stage, pairs);
        }
    }

    pub fn as_json(&self) -> Value {
        json!({
            "version": VERSION,
            "stages": self.stages,
            "order": self.stages.keys().collect::<Vec<_>>(),
        })
    }
}
