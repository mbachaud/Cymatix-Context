//! One device: its readings, its store, and what others have not got yet.

use std::fmt;
use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use cymatix_core::clock::Clock;
use cymatix_core::config::Config;
use cymatix_core::engine::{Access, Engine};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::summary::{self, Span};

const HOUR: i64 = 3600;
const DAY: i64 = 86_400;
/// Raw readings older than this are deleted, and refused when they come late:
/// their summary could not be written again from all of them.
const KEEP_READINGS_S: f64 = 14.0 * 86_400.0;
const MOST_TEXT: usize = 64 * 1024;
/// A batch has to fit in one message of the Wear OS data layer (100 KB).
const BATCH_BYTES: usize = 80 * 1024;

/// Small answers and a small cache, and no trace of what was asked.
const SETTINGS: &str = "\
[budget]
expression_tokens = 1500
[trace]
enabled = false
";

const TABLES: &str = "
CREATE TABLE IF NOT EXISTS readings (
    kind TEXT NOT NULL, at REAL NOT NULL, value REAL NOT NULL,
    PRIMARY KEY (kind, at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS spans (
    day INTEGER NOT NULL, start INTEGER NOT NULL, offset_s INTEGER NOT NULL,
    changed INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (day, start, offset_s)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS texts (
    source TEXT PRIMARY KEY, body TEXT NOT NULL,
    version INTEGER NOT NULL, seq INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS texts_by_seq ON texts (seq);
CREATE TABLE IF NOT EXISTS peers (name TEXT PRIMARY KEY, seq INTEGER NOT NULL);
";

#[derive(Debug)]
pub struct NodeError(pub String);

impl fmt::Display for NodeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for NodeError {}

impl From<rusqlite::Error> for NodeError {
    fn from(e: rusqlite::Error) -> Self {
        Self(e.to_string())
    }
}

type Result<T> = std::result::Result<T, NodeError>;

#[derive(Debug, Clone)]
pub struct Reading {
    pub kind: String,
    /// Seconds since 1970.
    pub at: f64,
    pub value: f64,
}

pub struct Node {
    device: String,
    engine: Engine,
    clock: Arc<dyn Clock>,
    /// Held through every change, so that texts are numbered in the order
    /// they are stored.
    db: Mutex<Connection>,
}

impl Node {
    /// `device` is a word such as `watch`; it starts the names of its texts.
    pub fn open(folder: &Path, device: &str, clock: Arc<dyn Clock>) -> Result<Self> {
        if device.is_empty()
            || !device
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        {
            return Err(NodeError(format!("not a name for a device: {device:?}")));
        }
        let failed = |e: &dyn fmt::Display| NodeError(e.to_string());
        std::fs::create_dir_all(folder).map_err(|e| failed(&e))?;
        let store = folder.join("genomes").join("main").join("genome.db");
        let nothing = |_: &str| None;
        let (config, _) = Config::parse(Some(SETTINGS), &nothing).map_err(|e| failed(&e))?;
        let engine = Engine::open(&store, config, Access::ReadWrite, clock.clone(), &nothing)
            .map_err(|e| failed(&e))?;
        let db = Connection::open(folder.join("readings.db"))?;
        db.pragma_update(None, "journal_mode", "WAL")?;
        db.execute_batch(TABLES)?;
        Ok(Self {
            device: device.into(),
            engine,
            clock,
            db: Mutex::new(db),
        })
    }

    fn db(&self) -> MutexGuard<'_, Connection> {
        self.db.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Keeps readings and returns how many were new. The same reading twice
    /// counts once, since sensors deliver some again. `offset_s` is how far
    /// local time is ahead of UTC.
    pub fn record(&self, readings: &[Reading], offset_s: i64) -> Result<usize> {
        if offset_s.abs() > 15 * HOUR {
            return Err(NodeError(format!("no such time zone: {offset_s} s")));
        }
        let now = self.clock.now();
        let mut db = self.db();
        let tx = db.transaction()?;
        let mut new = 0;
        for reading in readings {
            let Reading { kind, at, value } = reading;
            let in_time = *at > now - KEEP_READINGS_S && *at < now + 300.0;
            if summary::kind(kind).is_none() || !value.is_finite() || !in_time {
                continue;
            }
            let added = tx
                .prepare_cached("INSERT OR IGNORE INTO readings VALUES (?, ?, ?)")?
                .execute(params![kind, at, value])?;
            if added == 0 {
                continue;
            }
            new += 1;
            for (is_day, length) in [(false, HOUR), (true, DAY)] {
                let local = *at as i64 + offset_s;
                let start = local - local.rem_euclid(length) - offset_s;
                tx.prepare_cached(
                    "INSERT INTO spans VALUES (?, ?, ?, 1) \
                     ON CONFLICT DO UPDATE SET changed = 1",
                )?
                .execute(params![is_day, start, offset_s])?;
            }
        }
        tx.commit()?;
        Ok(new)
    }

    /// Writes the texts of every hour and day that got readings, and returns
    /// how many. Without `all`, only of those that are over.
    pub fn summarize(&self, all: bool) -> Result<usize> {
        let now = self.clock.now();
        let db = self.db();
        let due: Vec<(bool, i64, i64)> = db
            .prepare(
                "SELECT day, start, offset_s FROM spans WHERE changed = 1 \
                 AND (?1 OR start + CASE day WHEN 1 THEN 86400 ELSE 3600 END <= ?2) \
                 ORDER BY start, day",
            )?
            .query_map(params![all, now], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
            .collect::<std::result::Result<_, _>>()?;
        let mut written = 0;
        for (is_day, start, offset) in due {
            let (span, length) = if is_day {
                (Span::Day, DAY)
            } else {
                (Span::Hour, HOUR)
            };
            let readings: Vec<(String, f64, f64)> = db
                .prepare_cached(
                    "SELECT kind, at, value FROM readings WHERE at >= ? AND at < ? ORDER BY at",
                )?
                .query_map([start, start + length], |r| {
                    Ok((r.get(0)?, r.get(1)?, r.get(2)?))
                })?
                .collect::<std::result::Result<_, _>>()?;
            if let Some(text) = summary::text(&self.device, &span, start, offset, &readings) {
                let word = if is_day { "day" } else { "hour" };
                let source = format!("{}/{word}/{start}{offset:+}", self.device);
                let version = (now * 1000.0) as i64;
                written += usize::from(self.keep(&db, &source, &text, version)?);
            }
            db.execute(
                "UPDATE spans SET changed = 0 WHERE day = ? AND start = ? AND offset_s = ?",
                params![is_day, start, offset],
            )?;
        }
        db.execute(
            "DELETE FROM readings WHERE at < ?",
            [now - KEEP_READINGS_S - DAY as f64],
        )?;
        db.execute(
            "DELETE FROM spans WHERE changed = 0 AND start < ?",
            [now - KEEP_READINGS_S - 2.0 * DAY as f64],
        )?;
        Ok(written)
    }

    /// Stores a text in place of the earlier one of this source. `false` when
    /// it is there already, or a later one is.
    fn keep(&self, db: &Connection, source: &str, text: &str, version: i64) -> Result<bool> {
        let known: Option<(String, i64)> = db
            .query_row(
                "SELECT body, version FROM texts WHERE source = ?",
                [source],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        let replaces = match &known {
            Some((body, at)) if body == text || *at > version => return Ok(false),
            known => known.is_some(),
        };
        let failed = |e: &dyn fmt::Display| NodeError(format!("{source}: {e}"));
        // First, since it hides everything of the source. The row below is
        // written last, so whatever stops this, it is done again.
        if replaces {
            self.engine
                .hide_source(source.into())
                .map_err(|e| failed(&e))?;
        }
        let request = json!({
            "content": text, "content_type": "text", "metadata": {"source_id": source},
        });
        let request = request.as_object().cloned().unwrap_or_default();
        self.engine
            .ingest(&request)
            .map_err(|e| failed(&format!("{e:?}")))?;
        db.execute(
            "INSERT INTO texts VALUES (?1, ?2, ?3, (SELECT COALESCE(MAX(seq), 0) + 1 FROM texts)) \
             ON CONFLICT (source) DO UPDATE SET body = ?2, version = ?3, seq = excluded.seq",
            params![source, text, version],
        )?;
        Ok(true)
    }

    /// The next texts `peer` has not confirmed, at most one batch. `upto` is
    /// what it confirms; `texts` is empty when it has everything.
    pub fn outbox(&self, peer: &str) -> Result<Value> {
        let db = self.db();
        let sent = confirmed(&db, peer)?;
        let mut found = db.prepare_cached(
            "SELECT source, body, version, seq FROM texts WHERE seq > ? ORDER BY seq LIMIT 500",
        )?;
        let mut rows = found.query([sent])?;
        let (mut texts, mut size, mut upto) = (Vec::new(), 0, sent);
        while let Some(row) = rows.next()? {
            let text = json!({
                "source": row.get::<_, String>(0)?,
                "text": row.get::<_, String>(1)?,
                "version": row.get::<_, i64>(2)?,
            });
            size += text.to_string().len() + 1;
            if size > BATCH_BYTES && !texts.is_empty() {
                break;
            }
            upto = row.get(3)?;
            texts.push(text);
        }
        Ok(json!({ "texts": texts, "upto": upto }))
    }

    /// `peer` has everything up to here.
    pub fn confirm(&self, peer: &str, upto: i64) -> Result<()> {
        let db = self.db();
        let last: i64 =
            db.query_row("SELECT COALESCE(MAX(seq), 0) FROM texts", [], |r| r.get(0))?;
        db.execute(
            "INSERT INTO peers VALUES (?1, ?2) \
             ON CONFLICT (name) DO UPDATE SET seq = MAX(seq, excluded.seq)",
            params![peer, upto.clamp(0, last)],
        )?;
        Ok(())
    }

    /// `peer` is somebody new under the same name, who has nothing yet.
    pub fn forget(&self, peer: &str) -> Result<()> {
        self.db()
            .execute("DELETE FROM peers WHERE name = ?", [peer])?;
        Ok(())
    }

    /// Stores what another device's [`Node::outbox`] gave, and returns what to
    /// confirm to it. All or an error: a batch that failed is sent again.
    pub fn receive(&self, batch: &Value) -> Result<Value> {
        let bad = |what: &str| NodeError(format!("not a batch of texts: {what}"));
        let texts = batch["texts"].as_array().ok_or_else(|| bad("no texts"))?;
        let upto = batch["upto"].as_i64().ok_or_else(|| bad("no upto"))?;
        let own = format!("{}/", self.device);
        let mut checked = Vec::with_capacity(texts.len());
        for text in texts {
            let source = text["source"].as_str().ok_or_else(|| bad("no source"))?;
            let body = text["text"].as_str().ok_or_else(|| bad("no text"))?;
            let version = text["version"].as_i64().ok_or_else(|| bad("no version"))?;
            let plain = |b: u8| b.is_ascii_alphanumeric() || b"-+/_.".contains(&b);
            if source.is_empty() || source.len() > 200 || !source.bytes().all(plain) {
                return Err(bad("a source with a strange name"));
            }
            if source.starts_with(&own) {
                return Err(bad("a text of this device"));
            }
            if body.trim().is_empty() || body.len() > MOST_TEXT || body.contains('\0') {
                return Err(bad("a text that is empty or too long"));
            }
            checked.push((source, body, version));
        }
        let db = self.db();
        let mut stored = 0;
        for (source, body, version) in checked {
            stored += usize::from(self.keep(&db, source, body, version)?);
        }
        Ok(json!({ "upto": upto, "stored": stored }))
    }

    /// What the store has on a question, as text for a person or a model.
    /// The texts name dates, so "today" and "yesterday" are searched as dates.
    pub fn ask(&self, question: &str, offset_s: i64) -> Result<Value> {
        let mut question = question.to_string();
        let local = self.clock.now() as i64 + offset_s;
        let words = question.to_lowercase();
        for (word, ago) in [("today", 0), ("yesterday", DAY)] {
            if words.contains(word) {
                question = format!("{question} {}", summary::day(local - ago));
            }
        }
        let request = json!({
            "query": question, "ignore_delivered": true, "max_genes": 6, "include_raw": true, "max_item_chars": 2000,
        });
        let request: Map<String, Value> = request.as_object().cloned().unwrap_or_default();
        let answer = self
            .engine
            .packet(&request, false)
            .map_err(|e| NodeError(e.to_string()))?;
        if answer.status != 200 {
            return Err(NodeError(answer.body.to_string()));
        }
        Ok(answer.body)
    }

    pub fn status(&self) -> Result<Value> {
        let db = self.db();
        let count = |sql: &str| db.query_row(sql, [], |r| r.get::<_, i64>(0));
        let last: i64 = count("SELECT COALESCE(MAX(seq), 0) FROM texts")?;
        let mut waiting = Map::new();
        let mut peers = db.prepare("SELECT name, seq FROM peers")?;
        for peer in peers.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))? {
            let (name, seq) = peer?;
            let left = db.query_row("SELECT COUNT(*) FROM texts WHERE seq > ?", [seq], |r| {
                r.get::<_, i64>(0)
            })?;
            waiting.insert(name, left.into());
        }
        let mut latest = Map::new();
        // SQLite takes `value` from the row that has the maximum.
        let mut found = db.prepare("SELECT kind, MAX(at), value FROM readings GROUP BY kind")?;
        let rows = found.query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, f64>(1)?,
                r.get::<_, f64>(2)?,
            ))
        })?;
        for row in rows {
            let (kind, at, value) = row?;
            latest.insert(kind, json!({ "at": at, "value": value }));
        }
        Ok(json!({
            "device": self.device,
            "readings": count("SELECT COUNT(*) FROM readings")?,
            "texts": count("SELECT COUNT(*) FROM texts")?,
            "last": last,
            "waiting": waiting,
            "latest": latest,
        }))
    }
}

impl Drop for Node {
    fn drop(&mut self) {
        self.engine.close();
    }
}

fn confirmed(db: &Connection, peer: &str) -> Result<i64> {
    let seq = db
        .query_row("SELECT seq FROM peers WHERE name = ?", [peer], |r| r.get(0))
        .optional()?;
    Ok(seq.unwrap_or(0))
}
