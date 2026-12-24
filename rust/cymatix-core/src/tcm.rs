//! The topic each session is on (`scoring/tcm.py`), kept in memory only.
//!
//! A session's topic is a direction in 20 dimensions that turns towards every
//! document the session is shown. Documents that lie in that direction get a
//! little more weight, enough to decide between nearly equal ones.

use std::sync::{Mutex, PoisonError};

use indexmap::IndexMap;
use md5::{Digest, Md5};

use crate::document::Document;
use crate::pytext::{self, py_sum};

const DIMENSIONS: usize = 20;
/// How far one document turns the topic, 0 to 1.
const BETA: f64 = 0.5;
const BONUS_WEIGHT: f64 = 0.3;
/// `context_manager.TCM_SESSION_CAP`
const MAX_SESSIONS: usize = 256;
/// A shorter vector than this has no direction.
const NOTHING: f64 = 1e-12;

pub type Topic = [f64; DIMENSIONS];

/// A document's own direction: its old embedding if it has one, else its
/// tags, else its first codons.
pub fn topic_of(document: &Document) -> Topic {
    if let Some(embedding) = &document.embedding {
        if let Ok(embedding) = Topic::try_from(embedding.as_slice()) {
            return normalize(&embedding);
        }
    }
    let mut topic = [0.0; DIMENSIONS];
    let mut add = |tag: &String| {
        let hash = Md5::new()
            .chain_update(b"cymatix-tcm")
            .chain_update(pytext::lower(tag))
            .finalize();
        let number = |at: usize| usize::from(u16::from_le_bytes([hash[at], hash[at + 1]]));
        topic[number(0) % DIMENSIONS] += 0.5 + (number(2) % 1000) as f64 / 1000.0;
    };
    if document.domains.is_empty() && document.entities.is_empty() {
        document.codons.iter().take(5).for_each(&mut add);
    } else {
        let tags = document.domains.iter().chain(&document.entities);
        tags.for_each(&mut add);
    }
    normalize(&topic)
}

fn dot(a: &Topic, b: &Topic) -> f64 {
    a.iter().zip(b).map(|(x, y)| x * y).sum()
}

fn length(v: &Topic) -> f64 {
    dot(v, v).sqrt()
}

/// With length 1, or all zero if it has no direction.
fn normalize(v: &Topic) -> Topic {
    let length = length(v);
    if length < NOTHING {
        return [0.0; DIMENSIONS];
    }
    let scale = 1.0 / length;
    v.map(|x| x * scale)
}

/// The topic a session was on when it asked.
#[derive(Clone)]
pub struct Snapshot(Topic);

impl Snapshot {
    pub fn topic(&self) -> &Topic {
        &self.0
    }

    /// 0 to 0.3: how well a document fits the topic.
    pub fn bonus(&self, document: &Document) -> f64 {
        let other = topic_of(document);
        let (a, b) = (length(&self.0), length(&other));
        if a < NOTHING || b < NOTHING {
            return 0.0;
        }
        (BONUS_WEIGHT * (dot(&self.0, &other) / (a * b))).max(0.0)
    }
}

struct Session {
    topic: Topic,
    /// What the last document looked like.
    last: Topic,
}

impl Session {
    fn new(first: &Topic) -> Self {
        Self {
            topic: normalize(first),
            last: *first,
        }
    }

    /// Turns the topic by what is new in `document` against the one before.
    fn see(&mut self, document: &Topic) {
        let mut change = *document;
        for (x, last) in change.iter_mut().zip(&self.last) {
            *x -= last;
        }
        let change = normalize(&change);
        self.last = *document;

        let before = self.topic;
        let size = length(&before);
        if size < NOTHING {
            self.topic = change;
            return;
        }
        if length(&change) < NOTHING {
            return;
        }
        // Only the part that points away from the topic can turn it.
        let along = py_sum(change.iter().zip(&before).map(|(a, b)| a * b)) / (size * size);
        let mut across = change;
        for (x, b) in across.iter_mut().zip(&before) {
            *x -= along * b;
        }
        let across = normalize(&across);
        let across_size = length(&across);
        if across_size < NOTHING {
            return;
        }
        let keep = (1.0 - BETA * BETA * across_size * across_size)
            .max(0.0)
            .sqrt()
            / size;
        let mut after = before;
        for (x, new) in after.iter_mut().zip(&across) {
            *x = *x * keep + new * BETA;
        }
        self.topic = normalize(&after);
    }
}

/// The sessions seen lately, the longest unused first.
#[derive(Default)]
pub struct Sessions(Mutex<IndexMap<String, Session>>);

impl Sessions {
    /// Where a session is. Asking counts as using it.
    pub fn context(&self, session: Option<&str>) -> Option<Snapshot> {
        let mut sessions = self.lock();
        let (name, found) = sessions.shift_remove_entry(session?)?;
        let snapshot = Snapshot(found.topic);
        sessions.insert(name, found);
        Some(snapshot)
    }

    /// Shows a session these documents, in this order.
    pub fn drift(&self, session: &str, documents: &[Topic]) {
        let Some((first, rest)) = documents.split_first() else {
            return;
        };
        let mut sessions = self.lock();
        let state = match sessions.shift_remove(session) {
            Some(mut state) => {
                state.see(first);
                state
            }
            None => Session::new(first),
        };
        let state = rest.iter().fold(state, |mut state, document| {
            state.see(document);
            state
        });
        sessions.insert(session.to_string(), state);
        while sessions.len() > MAX_SESSIONS {
            sessions.shift_remove_index(0);
        }
    }

    /// Forgets one session, or all of them.
    pub fn reset(&self, session: Option<&str>) {
        let mut sessions = self.lock();
        match session {
            Some(session) => {
                sessions.shift_remove(session);
            }
            None => sessions.clear(),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, IndexMap<String, Session>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
}
