//! Deleting documents for good (`delete_gene`), for somebody who has a right
//! to that. Hiding, in `upkeep.rs`, is for everything else.
//!
//! What the store itself holds is gone afterwards. The search indexes beside
//! it forget a text when they are built again, and copies of the store are
//! not looked for.

use std::collections::{BTreeSet, HashSet};

use rusqlite::types::Value as Sql;
use rusqlite::{params, params_from_iter, Connection, OptionalExtension, Transaction};
use serde::Serialize;

use crate::exchange::{question_of, CODONS};
use crate::ownership::CHUNK_OF;
use crate::store::{placeholders, StoreError};
use crate::upsert::{forget_indexed, has_text_index};

/// Which documents: those that are all of this. With nothing set, none.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Selection {
    pub ids: Option<Vec<String>>,
    pub org: Option<String>,
    pub participant: Option<String>,
    pub source: Option<String>,
    /// Seconds since 1970; older ones.
    pub before: Option<f64>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Erased {
    pub dry_run: bool,
    pub matched: usize,
    pub deleted: usize,
    pub gene_ids: Vec<String>,
    /// Documents that stand for a file of which a part was erased: they hold
    /// some of its text.
    pub file_gene_ids: Vec<String>,
}

impl Selection {
    pub fn is_empty(&self) -> bool {
        *self == Self::default()
    }

    pub fn find(&self, conn: &Connection) -> Result<Vec<String>, StoreError> {
        if self.is_empty() {
            return Ok(Vec::new());
        }
        let mut conditions = Vec::new();
        let mut values = Vec::new();
        let texts = [
            ("a.org_id = ?", &self.org),
            ("a.participant_id = ?", &self.participant),
            ("g.source_id = ?", &self.source),
        ];
        for (condition, text) in texts {
            if let Some(text) = text {
                conditions.push(condition);
                values.push(Sql::Text(text.clone()));
            }
        }
        if let Some(before) = self.before {
            conditions.push(
                "COALESCE(g.observed_at, CASE WHEN json_valid(g.epigenetics) THEN \
                 CAST(json_extract(g.epigenetics, '$.created_at') AS REAL) END) < ?",
            );
            values.push(Sql::Real(before));
        }
        let query = |condition: &str, values: &[Sql]| -> Result<BTreeSet<String>, StoreError> {
            let sql = format!(
                "SELECT g.gene_id FROM genes g LEFT JOIN gene_attribution a \
                 ON a.gene_id = g.gene_id WHERE {condition}"
            );
            let mut find = conn.prepare(&sql)?;
            let found = find.query_map(params_from_iter(values), |row| row.get(0))?;
            Ok(found.collect::<Result<_, _>>()?)
        };
        let matching = match conditions.is_empty() {
            true => None,
            false => Some(query(&conditions.join(" AND "), &values)?),
        };
        let Some(ids) = &self.ids else {
            return Ok(matching.into_iter().flatten().collect());
        };
        let mut found = BTreeSet::new();
        for batch in ids.chunks(500) {
            let marks = format!("g.gene_id IN ({})", placeholders(batch.len()));
            let batch: Vec<Sql> = batch.iter().cloned().map(Sql::Text).collect();
            found.extend(query(&marks, &batch)?);
        }
        found.retain(|id| {
            matching
                .as_ref()
                .is_none_or(|matching| matching.contains(id))
        });
        Ok(found.into_iter().collect())
    }
}

/// The documents that stand for the files these are parts of.
pub fn files_of(conn: &Connection, ids: &[String]) -> Result<Vec<String>, StoreError> {
    let erased: HashSet<&String> = ids.iter().collect();
    let mut files: BTreeSet<String> = BTreeSet::new();
    for batch in ids.chunks(500) {
        let sql = format!(
            "SELECT gene_id_b FROM gene_relations WHERE relation = ? AND gene_id_a IN ({})",
            placeholders(batch.len())
        );
        let values = std::iter::once(Sql::Integer(CHUNK_OF));
        let values = values.chain(batch.iter().cloned().map(Sql::Text));
        let mut find = conn.prepare(&sql)?;
        for id in find.query_map(params_from_iter(values), |row| row.get(0))? {
            files.insert(id?);
        }
    }
    Ok(files
        .into_iter()
        .filter(|id| !erased.contains(id))
        .collect())
}

/// So many pages of the full-text index are written before others may write.
const PAGES_AT_ONCE: i64 = 2000;

/// A deleted text leaves its words in the full-text index, marked as gone,
/// until its parts are merged. Does some of that. `false` when all is done.
/// The first step makes all parts one.
pub fn forget_words(tx: &Transaction<'_>, is_first: bool) -> Result<bool, StoreError> {
    if !has_text_index(tx)? {
        return Ok(false);
    }
    let pages = if is_first {
        -PAGES_AT_ONCE
    } else {
        PAGES_AT_ONCE
    };
    let before = tx.total_changes();
    let sql = "INSERT INTO genes_fts(genes_fts, rank) VALUES ('merge', ?)";
    tx.execute(sql, [pages])?;
    // As SQLite says how to tell.
    Ok(tx.total_changes() - before >= 2)
}

/// Deletes them and every row about them. Returns how many there were.
pub fn erase(tx: &Transaction<'_>, ids: &[String]) -> Result<usize, StoreError> {
    let mut has = tx.prepare("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?")?;
    let mut about = Vec::new();
    for (table, columns) in [
        ("promoter_index", &["gene_id"][..]),
        ("entity_graph", &["gene_id"]),
        ("path_key_index", &["gene_id"]),
        ("filename_index", &["gene_id"]),
        ("splade_terms", &["gene_id"]),
        ("symbol_defs", &["gene_id"]),
        ("gene_attribution", &["gene_id"]),
        ("session_delivery_log", &["gene_id"]),
        ("sync_gene_owner", &["gene_id"]),
        ("gene_relations", &["gene_id_a", "gene_id_b"]),
        ("harmonic_links", &["gene_id_a", "gene_id_b"]),
        (
            "okf_links",
            &["resolved_source_gene_id", "resolved_target_gene_id"],
        ),
    ] {
        if has.exists([table])? {
            let columns = columns.iter();
            about.extend(columns.map(|column| format!("DELETE FROM {table} WHERE {column} = ?")));
        }
    }
    let mut logs = Vec::new();
    // `?2` is whose the chat was, `?3` whether it is certain that it was one.
    for (table, whose) in [
        // Does not say who asked.
        ("health_log", "?3 AND ?2 IS ?2"),
        (
            "cwola_log",
            "(party_id = ?2 OR (?3 AND (?2 IS NULL OR party_id IS NULL)))",
        ),
    ] {
        if has.exists([table])? {
            let sql = format!("UPDATE {table} SET query = '' WHERE query = ?1 AND {whose}");
            logs.push(sql);
        }
    }
    if has.exists(["know_marks"])? {
        let sql = "DELETE FROM know_marks WHERE question = ?1 AND ?3 AND ?2 IS ?2";
        logs.push(sql.into());
    }
    let has_owners = has.exists(["gene_attribution"])?;
    let mut deleted = 0;
    for id in ids {
        // The question of a saved chat was written down there, too.
        // Anybody can store a text that looks like one, but not its codons.
        // Python gives some chats others.
        let text = tx
            .prepare_cached("SELECT content, codons IS ? FROM genes WHERE gene_id = ?")?
            .query_row([CODONS, id.as_str()], |row| {
                Ok((row.get::<_, Option<String>>(0)?, row.get::<_, bool>(1)?))
            })
            .optional()?;
        let (text, is_saved) = text.unwrap_or_default();
        let text = text.unwrap_or_default();
        if let Some(question) = question_of(&text) {
            let party: Option<String> = match has_owners {
                true => tx
                    .prepare_cached("SELECT party_id FROM gene_attribution WHERE gene_id = ?")?
                    .query_row([id], |row| row.get(0))
                    .optional()?
                    .flatten(),
                false => None,
            };
            for sql in &logs {
                tx.prepare_cached(sql)?
                    .execute(params![question, party, is_saved])?;
            }
        }
        // Before the text is gone: the index is told what it had.
        forget_indexed(tx, id)?;
        for sql in &about {
            tx.prepare_cached(sql)?.execute([id])?;
        }
        deleted += tx
            .prepare_cached("DELETE FROM genes WHERE gene_id = ?")?
            .execute([id])?;
    }
    Ok(deleted)
}
