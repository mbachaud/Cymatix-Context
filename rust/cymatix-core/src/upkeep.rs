//! Looking after a store (`knowledge_store.py`, `server/routes_admin.py`):
//! hiding documents, noticing changed sources, and catching up on facts.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::LazyLock;

use regex::Regex;
use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde::Serialize;

use crate::document::{Document, Signals, Tags};
use crate::files::{is_network_path, seconds};
use crate::pytext::{char_len, char_prefix, strip};
use crate::store::StoreError;
use crate::tagger::python;
use crate::upsert::{density_gate, shorten, GateRules, NewDocument};
use crate::writer::Writer;

/// `StructuralRelation.SYMBOL_REF`
const SYMBOL_REF: i64 = 101;
/// Changed this many at a time, so that other writes get their turn.
const BATCH: usize = 1000;

/// The documents of a source that searches still find.
pub fn live_documents(tx: &Transaction<'_>, source: &str) -> Result<Vec<String>, StoreError> {
    let found = tx
        .prepare_cached("SELECT gene_id FROM genes WHERE source_id = ? AND chromatin < 2")?
        .query_map([source], |row| row.get(0))?
        .collect::<Result<_, _>>()?;
    Ok(found)
}

/// `tombstone_genes`: searches no longer find these documents. Their text and
/// everything that points at them stays. Returns the ones there are.
pub fn tombstone(tx: &Transaction<'_>, ids: &[String]) -> Result<Vec<String>, StoreError> {
    let sql = "UPDATE genes SET chromatin = 2, compression_tier = 2 WHERE gene_id = ?";
    let mut hide = tx.prepare_cached(sql)?;
    let mut hidden = Vec::new();
    for id in ids {
        if hide.execute([id])? > 0 {
            hidden.push(id.clone());
        }
    }
    Ok(hidden)
}

// -- Compaction ---------------------------------------------------------------

/// What a compaction did, or would do.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Compacted {
    pub scanned: usize,
    pub to_euchromatin: usize,
    pub to_heterochromatin: usize,
    pub kept_open: usize,
    pub skipped_no_embedding: usize,
    pub by_reason: BTreeMap<&'static str, usize>,
}

/// What becomes of one document.
enum Fate {
    Shorten(String),
    Hide(String),
}

/// `compact_genome`: judges every document in the top tier as if it came in
/// now. Files on the deny list are hidden. A low score only counts for
/// documents with a vector, which nothing makes any more: Python wants to be
/// able to find the others again.
pub fn compact(
    conn: &Connection,
    writer: Option<&Writer>,
    rules: &GateRules,
    now: f64,
) -> Result<Compacted, StoreError> {
    let mut done = Compacted::default();
    let mut fates = Vec::new();
    let mut find = conn.prepare("SELECT * FROM genes WHERE compression_tier = 0")?;
    let mut rows = find.query([])?;
    while let Some(row) = rows.next()? {
        done.scanned += 1;
        // Python passes over a damaged row, too. It is stricter here than for
        // answers, which make do without tags or signals.
        let text = |name: &str| Ok::<_, StoreError>(row.get::<_, Option<String>>(name)?);
        let tags = text("promoter")?.and_then(|text| Tags::parse(&text));
        let signals = text("epigenetics")?.and_then(|text| Signals::parse(&text, now));
        let has_summary = text("complement")?.is_some();
        let (Ok(document), Some(tags), Some(signals), true) =
            (Document::from_row(row, now), tags, signals, has_summary)
        else {
            continue;
        };
        let new = NewDocument {
            complement: document.complement,
            tags,
            signals,
            key_values: document.key_values,
            source_id: document.source_id,
            ..NewDocument::new(document.content, now)
        };
        let (tier, reason) = density_gate(&new, rules, now);
        *done.by_reason.entry(reason).or_default() += 1;
        let id = document.gene_id;
        if tier == 0 {
            done.kept_open += 1;
        } else if reason != "deny_list" && document.embedding.is_none() {
            done.skipped_no_embedding += 1;
            done.kept_open += 1;
        } else if reason != "deny_list" && tier == 1 && char_len(&new.complement) > 30 {
            done.to_euchromatin += 1;
            fates.push(Fate::Shorten(id));
        } else {
            done.to_heterochromatin += 1;
            fates.push(Fate::Hide(id));
        }
    }
    let Some(writer) = writer else {
        return Ok(done);
    };
    let mut fates = fates.into_iter().peekable();
    while fates.peek().is_some() {
        let batch: Vec<Fate> = fates.by_ref().take(BATCH).collect();
        writer.write(move |tx| {
            for fate in &batch {
                match fate {
                    Fate::Shorten(id) => shorten(tx, id)?,
                    Fate::Hide(id) => drop(tombstone(tx, std::slice::from_ref(id))?),
                }
            }
            Ok(())
        })?;
    }
    writer.write(forget_lost_symbols)?;
    Ok(done)
}

/// Rows about code that belong to documents somebody deleted by hand.
fn forget_lost_symbols(tx: &Transaction<'_>) -> Result<(), StoreError> {
    tx.execute(
        "DELETE FROM symbol_defs WHERE gene_id NOT IN (SELECT gene_id FROM genes)",
        [],
    )?;
    tx.execute(
        "DELETE FROM gene_relations WHERE relation = ? AND \
         (gene_id_a NOT IN (SELECT gene_id FROM genes) \
          OR gene_id_b NOT IN (SELECT gene_id FROM genes))",
        [SYMBOL_REF],
    )?;
    Ok(())
}

/// `compact`: a document whose file changed after it was last used is
/// outdated. It stays findable, in the middle tier, and a hidden one stays
/// hidden. Returns how many there are.
pub fn mark_changed_sources(
    conn: &Connection,
    writer: &Writer,
    now: f64,
) -> Result<usize, StoreError> {
    let mut modified: HashMap<String, Option<f64>> = HashMap::new();
    let mut outdated = Vec::new();
    let sql = "SELECT gene_id, source_id, epigenetics FROM genes \
               WHERE source_id != '' AND chromatin < 2";
    let mut find = conn.prepare(sql)?;
    let mut rows = find.query([])?;
    while let Some(row) = rows.next()? {
        let (Ok(id), Ok(source)) = (row.get::<_, String>(0), row.get::<_, String>(1)) else {
            continue;
        };
        let at = modified.entry(source).or_insert_with_key(|source| {
            if is_network_path(source) {
                return None;
            }
            let changed = std::fs::metadata(source).and_then(|file| file.modified());
            changed.ok().map(seconds)
        });
        let Some(at) = *at else { continue };
        let signals: Option<String> = row.get(2)?;
        let used = signals.and_then(|text| Signals::parse(&text, now));
        if at > used.map_or(now, |signals| signals.last_accessed) {
            outdated.push(id);
        }
    }
    let mut count = 0;
    for batch in outdated.chunks(BATCH) {
        let batch = batch.to_vec();
        count += writer.write(move |tx| {
            let mut marked = 0;
            let mut read = tx.prepare_cached("SELECT epigenetics FROM genes WHERE gene_id = ?")?;
            let mut write = tx.prepare_cached(
                "UPDATE genes SET epigenetics = ?, chromatin = 1 \
                 WHERE gene_id = ? AND chromatin < 2",
            )?;
            for id in &batch {
                let text: Option<Option<String>> =
                    read.query_row([id], |row| row.get(0)).optional()?;
                let signals = text.flatten().and_then(|text| Signals::parse(&text, now));
                let mut signals = signals.unwrap_or_else(|| Signals::new(now));
                signals.decay_score = signals.decay_score.min(0.5);
                marked += write.execute(params![signals.to_json(), id])?;
            }
            Ok(marked)
        })?;
    }
    writer.write(forget_lost_symbols)?;
    if count > 0 {
        log::info!("the sources of {count} documents have changed");
    }
    Ok(count)
}

// -- Facts --------------------------------------------------------------------

/// `POST /admin/kv-backfill`: looks for facts in documents that have none.
/// Returns how many it looked at.
pub fn backfill_facts(conn: &Connection, writer: &Writer) -> Result<usize, StoreError> {
    let mut found = Vec::new();
    let mut find = conn.prepare(
        "SELECT gene_id, content FROM genes \
         WHERE key_values IS NULL OR key_values = '[]' OR key_values = 'null'",
    )?;
    let mut rows = find.query([])?;
    while let Some(row) = rows.next()? {
        let content: Option<String> = row.get(1)?;
        let facts = facts(char_prefix(&content.unwrap_or_default(), 3000));
        let facts = serde_json::to_string(&facts).expect("text has a form");
        found.push((row.get::<_, String>(0)?, facts));
    }
    let count = found.len();
    for batch in found.chunks(BATCH) {
        let batch = batch.to_vec();
        writer.write(move |tx| {
            let sql = "UPDATE genes SET key_values = ? WHERE gene_id = ?";
            let mut write = tx.prepare_cached(sql)?;
            for (id, facts) in &batch {
                write.execute([facts, id])?;
            }
            Ok(())
        })?;
    }
    Ok(count)
}

/// Not the tagger's patterns: these find assignments, JSON fields and
/// "**Name**: value" lines.
fn facts(text: &str) -> Vec<String> {
    static PATTERNS: LazyLock<[Regex; 4]> = LazyLock::new(|| {
        [
            r#"(?m)^\s*([A-Za-z_]\w*)\s*=\s*["']([^"'\n]{1,100})["']"#,
            r"(?m)^\s*([A-Za-z_]\w*)\s*=\s*(\d+(?:\.\d+)?)\s*$",
            r#""([a-z_]\w*)":\s*["']?([^,}"'\n]{1,80})["']?"#,
            r"(?:\*\*|[-*])\s*([A-Za-z ]{2,30})(?:\*\*)?:\s*(.{1,80})",
        ]
        .map(python)
    });
    let mut found = BTreeSet::new();
    for pattern in PATTERNS.iter() {
        for m in pattern.captures_iter(text) {
            let (name, value) = (char_prefix(strip(&m[1]), 40), char_prefix(strip(&m[2]), 80));
            found.insert(format!("{name}={value}"));
        }
    }
    found.into_iter().take(15).collect()
}
