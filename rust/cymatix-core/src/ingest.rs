//! Storing a text as documents: `ingest`, `_commit_prepared` and
//! `_upsert_parent_doc` in `context_manager.py`.
//!
//! [`prepare`] cuts and tags without a store, on any thread. [`store`] writes
//! the result in the caller's transaction.

use std::sync::Arc;
use std::time::{Duration, Instant};

use rusqlite::{params, OptionalExtension, Transaction};
use serde_json::{Map, Value};

use crate::chunk::{split, Kind};
use crate::clock::Clock;
use crate::config::Config;
use crate::metrics;
use crate::ownership::{self, Identity, Owner, Placed, CHUNK_OF, PARENT_CHARS};
use crate::provenance::apply_provenance;
use crate::pytext::{char_len, char_prefix};
use crate::registry::ensure_party;
use crate::signals::is_true;
use crate::store::StoreError;
use crate::tables;
use crate::tagger::{Origin, Tagger};
use crate::upsert::{shrink, upsert, Gate, GateRules, NewDocument};
use crate::writer::Writer;

#[derive(Debug, Clone, Copy)]
pub struct Item<'a> {
    pub text: &'a str,
    /// "text", "code", or whatever else the caller names.
    pub content_type: &'a str,
    pub metadata: Option<&'a Map<String, Value>>,
}

/// A text cut into documents, ready to be stored.
#[derive(Debug, Clone)]
pub struct Tagged {
    documents: Vec<NewDocument>,
    /// The document that stands for the whole file, when there are several
    /// blocks and they have a source.
    parent: Option<NewDocument>,
}

/// What ingesting needs besides the store.
pub struct Ingestor {
    tagger: Tagger,
    pub(crate) rules: Arc<GateRules>,
    pub(crate) config: Arc<Config>,
    clock: Arc<dyn Clock>,
}

impl Ingestor {
    pub fn new(
        config: Arc<Config>,
        rules: Arc<GateRules>,
        clock: Arc<dyn Clock>,
        env: &dyn Fn(&str) -> Option<String>,
    ) -> Self {
        Self {
            tagger: Tagger::new(&config, env),
            rules,
            config,
            clock,
        }
    }

    pub fn prepare(&self, item: &Item<'_>) -> Result<Tagged, String> {
        let squeezes = self.config.ingestion.squeeze_tables;
        let text = match Kind::of_request(item.content_type) {
            Kind::Text if squeezes => tables::squeeze(item.text),
            _ => item.text.into(),
        };
        let item = Item {
            text: &text,
            ..*item
        };
        prepare(&item, &self.tagger, self.clock.now())
    }

    /// Stores it in one transaction and returns the ids of the blocks.
    pub fn store(
        &self,
        writer: &Writer,
        tagged: Tagged,
        owner: Option<Owner>,
    ) -> Result<Vec<String>, StoreError> {
        let (rules, config) = (self.rules.clone(), self.config.clone());
        let now = self.clock.now();
        writer.write(move |tx| store(tx, tagged, owner.as_ref(), &rules, &config, now))
    }
}

/// How long one part of an ingest took.
pub(crate) fn report(stage: &'static str, took: Duration) {
    let labels = [("stage", stage)];
    metrics::measure(
        "cymatix_pipeline_stage_seconds",
        took.as_secs_f64(),
        &labels,
    );
}

/// Cuts and tags. Refuses metadata Python cannot use either.
pub fn prepare(item: &Item<'_>, tagger: &Tagger, now: f64) -> Result<Tagged, String> {
    let source = source(item.metadata)?;
    let started = Instant::now();
    let blocks = split(item.text, Kind::of_request(item.content_type), source);
    report("ingest_chunk", started.elapsed());
    let started = Instant::now();
    let origin = Origin {
        content_type: item.content_type,
        source,
        metadata: item.metadata,
        total: blocks.len(),
    };
    let documents = blocks
        .iter()
        .map(|block| tagger.document(block, &origin, now))
        .collect::<Result<Vec<_>, _>>()?;
    report("ingest_tag", started.elapsed());
    let source = source.filter(|s| !s.is_empty() && documents.len() >= 2);
    let parent = source.map(|source| parent(item.text, source, documents.len(), now));
    Ok(Tagged { documents, parent })
}

/// `metadata["path"] or metadata["source_id"]`
pub(crate) fn source(metadata: Option<&Map<String, Value>>) -> Result<Option<&str>, String> {
    let get = |name: &str| metadata.and_then(|m| m.get(name));
    let (name, value) = match get("path").filter(|path| is_true(path)) {
        Some(path) => ("path", path),
        None => ("source_id", get("source_id").unwrap_or(&Value::Null)),
    };
    match value {
        Value::Null => Ok(None),
        Value::String(source) => Ok(Some(source)),
        _ => Err(format!("metadata.{name} is not text")),
    }
}

/// The start of the file, and later the ids of its blocks.
fn parent(text: &str, source: &str, blocks: usize, now: f64) -> NewDocument {
    let mut new = NewDocument::new(char_prefix(text, PARENT_CHARS).to_string(), now);
    new.complement = format!("File-level parent aggregating {blocks} chunks of {source}");
    new.key_values = vec![
        format!("chunk_count={blocks}"),
        format!("total_size_bytes={}", char_len(text)),
        "is_parent=true".into(),
    ];
    new.tags.sequence_index = Some(-1);
    new.source_id = Some(source.to_string());
    apply_provenance(&mut new, "text", now);
    new
}

/// Stores all of it and returns the ids of the blocks. Whoever calls this
/// rolls back when it fails, so that a file is stored completely or not at all.
pub fn store(
    tx: &Transaction<'_>,
    tagged: Tagged,
    owner: Option<&Owner>,
    rules: &GateRules,
    config: &Config,
    now: f64,
) -> Result<Vec<String>, StoreError> {
    if let Some(owner) = owner {
        ensure_party(tx, &owner.party, now)?;
    }
    let looks_at_owners = ownership::applies(tx, owner)?;
    let mut all_shared = true;
    let mut ids = Vec::with_capacity(tagged.documents.len());
    for mut new in tagged.documents {
        let placed = match looks_at_owners {
            true => ownership::place(tx, &mut new, &Identity::Text, owner, now)?,
            false => Placed::Shared,
        };
        all_shared &= placed != Placed::Owned;
        ids.push(match (placed, new.gene_id.take()) {
            (Placed::Keep, Some(id)) => id,
            (_, id) => {
                new.gene_id = id;
                let id = upsert(tx, new, Gate::Apply, rules, config, now)?;
                shrink(tx, &id)?;
                id
            }
        });
    }
    if let Some(mut parent) = tagged.parent {
        parent.codons = ids.clone();
        // Without its parent a file is still found by its blocks.
        tx.execute_batch("SAVEPOINT parent")?;
        let stored = store_parent(
            tx,
            parent,
            looks_at_owners.then_some(all_shared),
            owner,
            rules,
            config,
            now,
        );
        if let Err(e) = stored {
            log::warn!("a file is stored without the document that stands for all of it: {e}");
            tx.execute_batch("ROLLBACK TO parent")?;
        }
        tx.execute_batch("RELEASE parent")?;
    }
    Ok(ids)
}

/// The documents of a source that searches find, each with the document it
/// replaced. Taken before a text that is to replace them is stored.
pub fn versions(
    tx: &Transaction<'_>,
    source: &str,
) -> Result<Vec<(String, Option<String>)>, StoreError> {
    let sql = "SELECT gene_id, supersedes FROM genes WHERE source_id = ? AND chromatin < 2 \
               ORDER BY rowid";
    let found = tx
        .prepare_cached(sql)?
        .query_map([source], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<Result<_, _>>()?;
    Ok(found)
}

/// After `store`: the documents in `before` that the new text did not write
/// again are hidden from searches, as far as `may` lets them through, and the
/// new ones say which they replace. Text and links of the hidden ones stay.
/// Returns the hidden ones.
pub fn supersede(
    tx: &Transaction<'_>,
    before: Vec<(String, Option<String>)>,
    ids: &[String],
    may: impl FnOnce(&Transaction<'_>, Vec<String>) -> Result<Vec<String>, StoreError>,
) -> Result<Vec<String>, StoreError> {
    let mut say = tx.prepare_cached("UPDATE genes SET supersedes = ?1 WHERE gene_id = ?2")?;
    let mut left = Vec::new();
    for (id, replaced) in &before {
        if ids.contains(id) {
            // Written again as it was: it still replaces what it replaced.
            if let Some(replaced) = replaced.as_ref().filter(|old| !ids.contains(old)) {
                say.execute(params![replaced, id])?;
            }
            continue;
        }
        let blocks: Option<String> = tx
            .prepare_cached("SELECT codons FROM genes WHERE gene_id = ? AND chromatin < 2")?
            .query_row([id], |row| row.get(0))
            .optional()?
            .flatten();
        let blocks = blocks.and_then(|text| serde_json::from_str::<Vec<String>>(&text).ok());
        // The document that stands for the whole file keeps its id.
        if blocks.as_deref() != Some(ids) {
            left.push(id.clone());
        }
    }
    let hidden = crate::upkeep::tombstone(tx, &may(tx, left)?)?;
    // A text that comes back is current again: nothing replaces it any more.
    let mut current =
        tx.prepare_cached("UPDATE genes SET supersedes = NULL WHERE supersedes = ?")?;
    for id in ids {
        current.execute([id])?;
    }
    let was_there = |id: &&String| before.iter().any(|(old, _)| old == *id);
    let mut fresh: Vec<&String> = Vec::new();
    for id in ids.iter().filter(|id| !was_there(id)) {
        if !fresh.contains(&id) {
            fresh.push(id);
        }
    }
    for (new, old) in fresh.into_iter().zip(&hidden) {
        say.execute(params![old, new])?;
    }
    Ok(hidden)
}

/// `shared_blocks` is `None` when no owners are looked at.
fn store_parent(
    tx: &Transaction<'_>,
    mut parent: NewDocument,
    shared_blocks: Option<bool>,
    owner: Option<&Owner>,
    rules: &GateRules,
    config: &Config,
    now: f64,
) -> Result<(), StoreError> {
    let path = parent.source_id.clone().unwrap_or_default();
    match shared_blocks {
        None => parent.gene_id = Some(ownership::plain_parent_id(&path)),
        Some(shared_blocks) => {
            let identity = Identity::Parent {
                path: &path,
                shared_blocks,
            };
            if ownership::place(tx, &mut parent, &identity, owner, now)? == Placed::Keep {
                return Ok(());
            }
        }
    }
    let blocks = parent.codons.clone();
    // It holds no text of its own to be judged by.
    let id = upsert(tx, parent, Gate::Bypass, rules, config, now)?;
    let mut link = tx.prepare_cached(
        "INSERT OR REPLACE INTO gene_relations \
         (gene_id_a, gene_id_b, relation, confidence, updated_at) VALUES (?, ?, ?, 1.0, ?)",
    )?;
    for block in blocks {
        link.execute(params![block, id, CHUNK_OF, now])?;
    }
    Ok(())
}
