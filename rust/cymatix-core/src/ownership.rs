//! Which row an ingested document goes to, and who owns it
//! (`identity/ownership.py`).
//!
//! A row has at most one owner, and ingesting must not change what another
//! party can find, so each party has its own row for a text, under an id made
//! from the party and the text. A text nobody owns has the hash of the text as
//! its id. Versions before 0.15 gave that plain id to the first party too; it
//! keeps those rows.
//!
//! The id goes back to the caller, so it must not depend on what other parties
//! stored. Everything happens in the caller's transaction.

use rusqlite::{params, OptionalExtension, Transaction};

use crate::store::StoreError;
use crate::upsert::{gene_id, NewDocument};

/// `StructuralRelation.CHUNK_OF`: from a block to the document of its file.
pub(crate) const CHUNK_OF: i64 = 100;
/// How much of a file its own document holds, in characters.
pub(crate) const PARENT_CHARS: usize = 1024;

/// The party an ingest acts for.
#[derive(Debug, Clone, PartialEq)]
pub struct Owner {
    pub party: String,
    pub org: Option<String>,
    /// `false` when the party's searches skip what nobody owns. It then gets
    /// its own copy of such a text.
    pub reads_unowned: bool,
}

/// What `place` decided.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Placed {
    /// Write it; it belongs to the caller.
    Owned,
    /// Write it; it belongs to nobody.
    Shared,
    /// Nobody owns the stored one and the caller can read it: leave it.
    Keep,
}

/// What an id is made from.
pub(crate) enum Identity<'a> {
    /// A document's text.
    Text,
    /// The path of the file whose parent the document is. One nobody owns is
    /// only reused when nobody owns the caller's blocks either.
    Parent { path: &'a str, shared_blocks: bool },
}

/// What a parent document's id is made from.
fn parent_text(path: &str) -> String {
    format!("{path}::parent")
}

/// The id of a party's own copy of a text; `None` is nobody's.
fn copy_id(text: &str, party: Option<&str>) -> String {
    gene_id(&format!("{}\0{text}", party.unwrap_or_default()))
}

/// Whether an ingest has to look at owners at all: when the caller names a
/// party, or some document has an owner.
pub(crate) fn applies(tx: &Transaction<'_>, owner: Option<&Owner>) -> Result<bool, StoreError> {
    if owner.is_some() {
        return Ok(true);
    }
    let any = "SELECT 1 FROM gene_attribution LIMIT 1";
    Ok(tx.prepare_cached(any)?.exists([])?)
}

struct Stored {
    party: Option<String>,
    chromatin: i64,
    source: Option<String>,
    codons: Option<String>,
}

fn stored(tx: &Transaction<'_>, id: &str) -> Result<Option<Stored>, StoreError> {
    let row = tx
        .prepare_cached(
            "SELECT a.party_id, g.chromatin, g.source_id, g.codons FROM genes g \
             LEFT JOIN gene_attribution a ON a.gene_id = g.gene_id WHERE g.gene_id = ?",
        )?
        .query_row([id], |row| {
            Ok(Stored {
                party: row.get(0)?,
                chromatin: row.get(1)?,
                source: row.get(2)?,
                codons: row.get(3)?,
            })
        });
    Ok(row.optional()?)
}

/// Chooses the document's id, records its owner, and says whether to write it.
pub(crate) fn place(
    tx: &Transaction<'_>,
    new: &mut NewDocument,
    identity: &Identity<'_>,
    owner: Option<&Owner>,
    now: f64,
) -> Result<Placed, StoreError> {
    let party = owner.map(|owner| owner.party.as_str());
    let (plain, mine) = match identity {
        Identity::Text => (gene_id(&new.content), copy_id(&new.content, party)),
        Identity::Parent { path, .. } => {
            let text = parent_text(path);
            (gene_id(&text), copy_id(&text, party))
        }
    };
    let is_mine = |held: &Stored| held.party.as_deref() == party;
    let id = if stored(tx, &mine)?.as_ref().is_some_and(is_mine) {
        mine
    } else {
        match stored(tx, &plain)? {
            None if party.is_some() => mine,
            None => plain,
            Some(held) if is_mine(&held) => plain,
            Some(held) => {
                let is_same = match identity {
                    Identity::Text => true,
                    Identity::Parent { shared_blocks, .. } => {
                        let blocks = held.codons.as_deref().unwrap_or("[]");
                        let blocks: Option<Vec<String>> = serde_json::from_str(blocks).ok();
                        *shared_blocks && blocks.as_ref() == Some(&new.codons)
                    }
                };
                // Searches return no document of the lowest tier.
                let is_readable = held.party.is_none()
                    && held.chromatin < 2
                    && owner.is_some_and(|owner| owner.reads_unowned);
                if is_readable && is_same {
                    // Its path, tags and tier are what every party searches,
                    // so the caller only confirms that the text is current.
                    if held.source == new.source_id {
                        tx.prepare_cached(
                            "UPDATE genes SET last_verified_at = ? WHERE gene_id = ?",
                        )?
                        .execute(params![now, plain])?;
                    }
                    new.gene_id = Some(plain);
                    return Ok(Placed::Keep);
                }
                mine
            }
        }
    };
    let placed = match owner {
        Some(owner) => {
            set_owner(tx, &id, &owner.party, owner.org.as_deref(), now)?;
            Placed::Owned
        }
        None => {
            // A deleted document leaves its owner row behind.
            tx.prepare_cached("DELETE FROM gene_attribution WHERE gene_id = ?")?
                .execute([&id])?;
            Placed::Shared
        }
    };
    new.gene_id = Some(id);
    Ok(placed)
}

/// The id of the parent document that an ingest without a party has written
/// for a file.
pub(crate) fn unowned_parent_id(tx: &Transaction<'_>, path: &str) -> Result<String, StoreError> {
    let copy = copy_id(&parent_text(path), None);
    Ok(match stored(tx, &copy)? {
        Some(_) => copy,
        None => plain_parent_id(path),
    })
}

/// The id of the parent of a file when no owners are looked at.
pub(crate) fn plain_parent_id(path: &str) -> String {
    gene_id(&parent_text(path))
}

/// Makes `party` the owner. Where it is that already, nothing changes.
pub(crate) fn set_owner(
    tx: &Transaction<'_>,
    id: &str,
    party: &str,
    org: Option<&str>,
    now: f64,
) -> Result<(), StoreError> {
    tx.prepare_cached(
        "INSERT INTO gene_attribution (gene_id, party_id, authored_at, org_id) \
         VALUES (?1, ?2, ?3, \
                 COALESCE(?4, (SELECT org_id FROM parties WHERE party_id = ?2), 'local')) \
         ON CONFLICT(gene_id) DO UPDATE SET party_id = excluded.party_id, \
         org_id = excluded.org_id, authored_at = excluded.authored_at, participant_id = NULL, \
         agent_id = NULL, authored_tz = NULL WHERE party_id != excluded.party_id",
    )?
    .execute(params![id, party, now, org])?;
    Ok(())
}

/// `file_parents_with_their_chunks`: gives a file's document that has no owner
/// the owner of the blocks its text comes from. Stores from before 0.14.1 have
/// such documents. Returns how many it gave one.
pub(crate) fn file_parents(tx: &Transaction<'_>, now: f64) -> Result<usize, StoreError> {
    // CROSS JOIN fixes the order: a store without owners must not read its links.
    let parents: Vec<String> = tx
        .prepare(
            "SELECT DISTINCT r.gene_id_b FROM gene_attribution a \
             CROSS JOIN gene_relations r ON r.relation = ? AND r.gene_id_a = a.gene_id \
             LEFT JOIN gene_attribution p ON p.gene_id = r.gene_id_b WHERE p.gene_id IS NULL",
        )?
        .query_map([CHUNK_OF], |row| row.get(0))?
        .collect::<Result<_, _>>()?;
    let mut filed = 0;
    for parent in parents {
        let blocks: Option<Option<String>> = tx
            .prepare_cached("SELECT codons FROM genes WHERE gene_id = ?")?
            .query_row([&parent], |row| row.get(0))
            .optional()?;
        let blocks = blocks.flatten().unwrap_or_default();
        let blocks: Vec<String> = serde_json::from_str(&blocks).unwrap_or_default();
        let mut chars = 0;
        for block in blocks {
            let found: Option<(Option<i64>, Option<String>, Option<String>)> = tx
                .prepare_cached(
                    "SELECT length(g.content), a.party_id, a.org_id FROM genes g \
                     LEFT JOIN gene_attribution a ON a.gene_id = g.gene_id WHERE g.gene_id = ?",
                )?
                .query_row([&block], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
                .optional()?;
            let Some((length, party, org)) = found else {
                continue;
            };
            if let Some(party) = party {
                set_owner(tx, &parent, &party, org.as_deref(), now)?;
                filed += 1;
                break;
            }
            chars += length.unwrap_or(0);
            if chars >= PARENT_CHARS as i64 {
                break;
            }
        }
    }
    Ok(filed)
}
