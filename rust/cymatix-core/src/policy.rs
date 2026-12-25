//! Who decides what may be stored: a plugin, when there is one that wants to
//! (`evaluate_ingest_policy` in `server/security.py`).

use serde_json::{Map, Value};

use crate::principal::Principal;

/// What is about to be stored.
pub struct Incoming<'a> {
    /// `None` for what the server reads by itself.
    pub principal: Option<&'a Principal>,
    pub content: &'a str,
    pub content_type: &'a str,
    pub metadata: Option<&'a Map<String, Value>>,
}

/// It may be stored, perhaps with changes.
#[derive(Debug, Default, PartialEq)]
pub struct Changes {
    /// Instead of the content.
    pub content: Option<String>,
    /// To add to the metadata.
    pub metadata: Map<String, Value>,
}

#[derive(Debug, PartialEq)]
pub enum Verdict {
    Allowed(Changes),
    Denied(String),
    /// Nobody could be asked.
    Unknown,
}

pub trait Policy: Send + Sync {
    /// May wait for an answer.
    fn decide(&self, incoming: &Incoming<'_>) -> Verdict;
}
