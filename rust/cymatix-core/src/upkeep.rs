//! Looking after a store: hiding documents whose source is gone.

use rusqlite::Transaction;

use crate::store::StoreError;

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
