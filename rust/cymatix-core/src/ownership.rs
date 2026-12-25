//! Who owns a stored document (`identity/ownership.py`). Everything happens in
//! the caller's transaction.

use rusqlite::{params, OptionalExtension, Transaction};

use crate::store::StoreError;

/// `StructuralRelation.CHUNK_OF`: from a block to the document of its file.
pub(crate) const CHUNK_OF: i64 = 100;
/// How much of a file its own document holds, in characters.
pub(crate) const PARENT_CHARS: i64 = 1024;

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
            if chars >= PARENT_CHARS {
                break;
            }
        }
    }
    Ok(filed)
}
