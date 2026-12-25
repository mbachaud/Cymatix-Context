//! Stores one document with all its index rows (`upsert_doc`,
//! `storage/indexes.py`). Everything happens in the caller's transaction.

use fancy_regex::Regex;
use rusqlite::{params, params_from_iter, OptionalExtension, Transaction};
use sha2::{Digest, Sha256};

use crate::config::Config;
use crate::document::{Signals, Tags};
use crate::pytext::{char_len, lower};
use crate::store::{placeholders, StoreError};

/// More entities than this of one document are not indexed.
const MAX_ENTITIES: usize = 15;
/// `StructuralRelation.COVER`: the two documents share entities.
const COVER: i64 = 5;
/// What a shrunk document has instead of its text, before the source.
const SHRUNK: &str = "[COMPRESSED:euchromatin] source=";

/// A document that is about to be stored. What is `None` gets Python's
/// default.
#[derive(Debug, Clone)]
pub struct NewDocument {
    /// Else it is made from the text.
    pub gene_id: Option<String>,
    pub content: String,
    pub complement: String,
    pub codons: Vec<String>,
    pub tags: Tags,
    pub signals: Signals,
    pub key_values: Vec<String>,
    /// 0 open, 1 normal, 2 cold.
    pub chromatin: i64,
    pub is_fragment: bool,
    pub embedding: Option<Vec<f32>>,
    pub source_id: Option<String>,
    pub repo_root: Option<String>,
    pub source_kind: Option<String>,
    pub observed_at: Option<f64>,
    pub mtime: Option<f64>,
    pub content_hash: Option<String>,
    pub volatility_class: Option<String>,
    pub authority_class: Option<String>,
    pub support_span: Option<String>,
    pub last_verified_at: Option<f64>,
    pub version: Option<i64>,
    pub supersedes: Option<String>,
}

impl NewDocument {
    pub fn new(content: String, now: f64) -> Self {
        Self {
            gene_id: None,
            content,
            complement: String::new(),
            codons: Vec::new(),
            tags: Tags::default(),
            signals: Signals::new(now),
            key_values: Vec::new(),
            chromatin: 0,
            is_fragment: false,
            embedding: None,
            source_id: None,
            repo_root: None,
            source_kind: None,
            observed_at: None,
            mtime: None,
            content_hash: None,
            volatility_class: None,
            authority_class: None,
            support_span: None,
            last_verified_at: None,
            version: None,
            supersedes: None,
        }
    }
}

fn sha256(text: &str) -> String {
    let hash = Sha256::digest(text);
    hash.iter().map(|b| format!("{b:02x}")).collect()
}

/// `make_gene_id`: the same text is the same document.
pub fn gene_id(content: &str) -> String {
    let mut id = sha256(content);
    id.truncate(16);
    id
}

// -- The density gate --------------------------------------------------------

/// Whether a new document is judged before it is stored.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Gate {
    Apply,
    Bypass,
}

/// `DENY_PATTERNS`: files that machines write and nobody asks about.
const DENIED: [&str; 23] = [
    r"[\\/]\.next[\\/]",
    r"[\\/]node_modules[\\/]",
    r"[\\/]__pycache__[\\/]",
    r"[\\/]dist[\\/]",
    r"[\\/]build[\\/](?!\.(bat|ps1|sh)$)",
    r"[\\/]target[\\/]debug[\\/]",
    r"[\\/]target[\\/]release[\\/]",
    r"[\\/]package-lock\.json$",
    r"[\\/]yarn\.lock$",
    r"[\\/]Cargo\.lock$",
    r"[\\/]uv\.lock$",
    r"[\\/]poetry\.lock$",
    r"[\\/]Pipfile\.lock$",
    r"[\\/]composer\.lock$",
    r"\.min\.(js|css|mjs)$",
    r"\.map$",
    r"app-paths-manifest\.json$",
    r"app-build-manifest\.json$",
    r"_buildManifest\.js$",
    r"_ssgManifest\.js$",
    r"client-reference-manifest\.(js|json)$",
    r"server-reference-manifest\.(js|json)$",
    r"\.(pyc|pyo|so|dll|dylib|exe|wasm|bin|pack|idx)$",
];
/// Translations into other languages than English.
const LOCALE: &str = r"[\\/]locale[\\/](?!en[\\/])[a-z]{2,3}[\\/]";

/// What the gate knows of this store's settings.
pub struct GateRules {
    denied: Regex,
}

impl GateRules {
    pub fn new(config: &Config) -> Result<Self, StoreError> {
        let ingestion = &config.ingestion;
        let mut patterns = DENIED.to_vec();
        if ingestion.locale_demotion_enabled {
            patterns.push(LOCALE);
        }
        patterns.extend(ingestion.deny_list_extra.iter().map(String::as_str));
        let denied = Regex::new(&format!("(?i){}", patterns.join("|"))).map_err(|e| {
            StoreError::Write(format!("[ingestion] deny_list_extra is not a pattern: {e}"))
        })?;
        Ok(Self { denied })
    }

    pub fn denies(&self, source: &str) -> bool {
        self.denied.is_match(source).unwrap_or(false)
    }
}

/// `apply_density_gate`: how a new document starts (0 open, 1 normal, 2 cold),
/// and why.
pub fn density_gate(new: &NewDocument, rules: &GateRules, now: f64) -> (i64, &'static str) {
    if new.source_id.as_deref().is_some_and(|s| rules.denies(s)) {
        return (2, "deny_list");
    }
    let signals = &new.signals;
    let lately = signals
        .recent_accesses
        .iter()
        .filter(|t| **t > now - 3600.0);
    if lately.count() >= 3 {
        return (0, "access_rate_override");
    }
    if signals.access_count >= 5 {
        return (0, "access_override");
    }
    // Tags and facts for each 1,000 characters.
    let size = char_len(&new.content).max(100) as f64 / 1000.0;
    let tags = (new.tags.domains.len() + new.tags.entities.len()) as f64 / size;
    let facts = new.key_values.len() as f64 / size;
    let used = (signals.access_count as f64 / 10.0).min(1.0);
    let summary = f64::from(u8::from(char_len(&new.complement) > 50));
    match tags * 0.4 + facts * 0.3 + used * 0.2 + summary * 0.1 {
        score if score < 0.5 => (2, "low_score_hetero"),
        score if score < 1.0 => (1, "low_score_euchro"),
        _ => (0, "open"),
    }
}

// -- Storing -----------------------------------------------------------------

/// Stores a document, or replaces the one with its id. Returns the id.
pub fn upsert(
    tx: &Transaction<'_>,
    mut new: NewDocument,
    gate: Gate,
    rules: &GateRules,
    config: &Config,
    now: f64,
) -> Result<String, StoreError> {
    let given = new.gene_id.take().filter(|id| !id.is_empty());
    let id = given.unwrap_or_else(|| gene_id(&new.content));
    // Who stores a document in another state has a reason to.
    if gate == Gate::Apply && new.chromatin == 0 {
        new.chromatin = density_gate(&new, rules, now).0;
    }
    let index = TextIndex::of(tx)?;
    let prior = tx
        .prepare_cached("SELECT 1 FROM genes WHERE gene_id = ?")?
        .exists([&id])?;
    // The index keeps no text, so what stands in it has to be read before
    // anything it was made from changes.
    let indexed = match (index, prior) {
        (TextIndex::WithoutText, true) => really_indexed_row(tx, &id, &new.content)?,
        _ => None,
    };
    let old = Old::of(tx, &id, prior)?;
    write_row(tx, &id, &new, now)?;
    write_tags(tx, &id, &new.tags)?;
    match index {
        TextIndex::WithoutText => {
            if let Some(old) = &indexed {
                forget_text(tx, old)?;
            }
            index_text(tx, &id)?;
        }
        TextIndex::WithText => {
            if prior {
                forget_text_by_id(tx, &id)?;
            }
            let tags = new.tags.domains.iter().chain(&new.tags.entities);
            let tags: Vec<String> = tags.map(|t| lower(t)).collect();
            let source = new.source_id.as_deref().unwrap_or_default();
            let text = format!("{source} {} {}", tags.join(" "), new.content);
            tx.prepare_cached(
                "INSERT INTO genes_fts(gene_id, content, complement) VALUES (?, ?, ?)",
            )?
            .execute([&id, &text, &new.complement])?;
        }
    }
    if config.ingestion.entity_graph && !new.tags.entities.is_empty() {
        old.forget_entities(tx, &id)?;
        write_entities(tx, &id, &new.tags.entities)?;
        let cutoff = config.ingestion.entity_autolink_hub_cutoff;
        link_by_entity(tx, &id, &new.tags.entities, cutoff, now)?;
    }
    old.forget_file_name(tx, &id)?;
    if let Some(stem) = new.source_id.as_deref().and_then(filename_stem) {
        tx.prepare_cached(
            "INSERT OR IGNORE INTO filename_index (filename_stem, gene_id) VALUES (?, ?)",
        )?
        .execute([&stem, &id])?;
    }
    Ok(id)
}

/// `compress_to_euchromatin`: of a document in the middle tier that has a
/// summary, only that and the way to the source are kept. The text index
/// keeps every word, so searches still find it.
pub(crate) fn shrink(tx: &Transaction<'_>, id: &str) -> Result<(), StoreError> {
    tx.prepare_cached(
        "UPDATE genes SET content = ?1 || COALESCE(NULLIF(source_id, ''), 'unknown'), \
         compression_tier = 1 WHERE gene_id = ?2 AND chromatin = 1 AND complement != ''",
    )?
    .execute([SHRUNK, id])?;
    Ok(())
}

/// The same for a document in any tier.
pub(crate) fn shorten(tx: &Transaction<'_>, id: &str) -> Result<(), StoreError> {
    tx.prepare_cached(
        "UPDATE genes SET content = ?1 || COALESCE(NULLIF(source_id, ''), 'unknown'), \
         compression_tier = 1 WHERE gene_id = ?2 AND complement != ''",
    )?
    .execute([SHRUNK, id])?;
    Ok(())
}

fn write_row(
    tx: &Transaction<'_>,
    id: &str,
    new: &NewDocument,
    now: f64,
) -> Result<(), StoreError> {
    let list = |items: &[String]| serde_json::to_string(items).expect("text has a form");
    let observed_at = new.observed_at.unwrap_or(new.signals.created_at);
    let hash = new.content_hash.clone();
    let hash = hash.or_else(|| (!new.content.is_empty()).then(|| sha256(&new.content)));
    let embedding = new.embedding.as_ref().filter(|e| !e.is_empty());
    let embedding: Option<Vec<u8>> =
        embedding.map(|e| e.iter().flat_map(|x| x.to_le_bytes()).collect());
    tx.prepare_cached(
        "INSERT OR REPLACE INTO genes (gene_id, content, complement, codons, promoter, \
         epigenetics, chromatin, is_fragment, embedding, source_id, repo_root, source_kind, \
         observed_at, mtime, content_hash, volatility_class, authority_class, support_span, \
         last_verified_at, version, supersedes, key_values, compression_tier, last_seen) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, \
         ?18, ?19, ?20, ?21, ?22, ?7, ?23)",
    )?
    .execute(params![
        id,
        new.content,
        new.complement,
        list(&new.codons),
        new.tags.to_json(),
        new.signals.to_json(),
        new.chromatin,
        new.is_fragment,
        embedding,
        new.source_id,
        new.repo_root,
        new.source_kind,
        observed_at,
        new.mtime,
        hash,
        new.volatility_class,
        new.authority_class,
        new.support_span,
        new.last_verified_at.unwrap_or(observed_at),
        new.version,
        new.supersedes,
        (!new.key_values.is_empty()).then(|| list(&new.key_values)),
        now,
    ])?;
    Ok(())
}

fn write_tags(tx: &Transaction<'_>, id: &str, tags: &Tags) -> Result<(), StoreError> {
    tx.prepare_cached("DELETE FROM promoter_index WHERE gene_id = ?")?
        .execute([id])?;
    let mut write = tx.prepare_cached("INSERT INTO promoter_index VALUES (?, ?, ?)")?;
    for (kind, tags) in [("domain", &tags.domains), ("entity", &tags.entities)] {
        for tag in tags {
            write.execute([id, kind, &lower(tag)])?;
        }
    }
    Ok(())
}

// -- Full text ---------------------------------------------------------------

/// The two kinds of full-text index a store can have.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum TextIndex {
    /// Reads the text through the view `genes_fts_source`.
    WithoutText,
    /// Has a copy of every text, in stores from before that view.
    WithText,
}

impl TextIndex {
    fn of(tx: &Transaction<'_>) -> Result<Self, StoreError> {
        let sql: String = tx
            .prepare_cached("SELECT sql FROM sqlite_master WHERE name = 'genes_fts'")?
            .query_row([], |row| row.get(0))?;
        let sql = sql.replace('"', "'").replace(' ', "");
        Ok(match sql.contains("content=") {
            true => Self::WithoutText,
            false => Self::WithText,
        })
    }
}

/// `rowid`, id, text and summary, as they were indexed.
type IndexedRow = (i64, String, String, String);

fn indexed_row(tx: &Transaction<'_>, id: &str) -> Result<Option<IndexedRow>, StoreError> {
    let mut find = tx.prepare_cached(
        "SELECT rowid, gene_id, content, complement FROM genes_fts_source WHERE gene_id = ?",
    )?;
    let text = |row: &rusqlite::Row<'_>, at: usize| {
        let text: Option<String> = row.get(at)?;
        Ok::<_, rusqlite::Error>(text.unwrap_or_default())
    };
    let row = find.query_row([id], |row| {
        Ok((row.get(0)?, text(row, 1)?, text(row, 2)?, text(row, 3)?))
    });
    Ok(row.optional()?)
}

/// The same with the text that was indexed, also when the document was shrunk
/// since (`fetch_indexed_fts_row`). `incoming` is the text that replaces it.
fn really_indexed_row(
    tx: &Transaction<'_>,
    id: &str,
    incoming: &str,
) -> Result<Option<IndexedRow>, StoreError> {
    let Some(row) = indexed_row(tx, id)? else {
        return Ok(None);
    };
    let (stored, hash): (Option<String>, Option<String>) = tx
        .prepare_cached("SELECT content, content_hash FROM genes WHERE gene_id = ?")?
        .query_row([id], |row| Ok((row.get(0)?, row.get(1)?)))?;
    let stored = stored.unwrap_or_default();
    if !stored.starts_with(SHRUNK) || !is_indexed(tx, row.0)? {
        return Ok(Some(row));
    }
    // An imported or rebuilt row can have the pointer line itself indexed, and
    // a text can quote one: only a miss proves that the full text is indexed.
    // A NUL would cut the question short, so it counts as a hit.
    let maybe_pointer = stored.contains('\0') || {
        let phrase = format!("content : \"{}\"", stored.replace('"', "\"\""));
        tx.prepare_cached("SELECT 1 FROM genes_fts WHERE genes_fts MATCH ? AND rowid = ?")?
            .exists(params![phrase, row.0])?
    };
    let is_same = !maybe_pointer && !incoming.is_empty() && Some(sha256(incoming)) == hash;
    let text = if is_same {
        let before = row.2.strip_suffix(&stored).unwrap_or(&row.2);
        format!("{before}{incoming}")
    } else {
        // Reads the whole index once.
        let words: Vec<String> = tx
            .prepare_cached(
                "SELECT term FROM genes_fts_vocab WHERE doc = ? AND col = 'content' \
                 ORDER BY offset",
            )?
            .query_map([row.0], |row| row.get(0))?
            .collect::<Result<_, _>>()?;
        words.join(" ")
    };
    Ok(Some((row.0, row.1, text, row.3)))
}

pub(crate) fn has_text_index(tx: &Transaction<'_>) -> Result<bool, StoreError> {
    let sql = "SELECT 1 FROM sqlite_master WHERE name = 'genes_fts'";
    Ok(tx.prepare_cached(sql)?.exists([])?)
}

/// Takes a document out of the full-text index, before its row goes.
pub(crate) fn forget_indexed(tx: &Transaction<'_>, id: &str) -> Result<(), StoreError> {
    if !has_text_index(tx)? {
        return Ok(());
    }
    match TextIndex::of(tx)? {
        TextIndex::WithoutText => {
            if let Some(old) = really_indexed_row(tx, id, "")? {
                forget_text(tx, &old)?;
            }
            Ok(())
        }
        TextIndex::WithText => forget_text_by_id(tx, id),
    }
}

fn is_indexed(tx: &Transaction<'_>, rowid: i64) -> rusqlite::Result<bool> {
    tx.prepare_cached("SELECT 1 FROM genes_fts_docsize WHERE id = ?")?
        .exists([rowid])
}

fn index_text(tx: &Transaction<'_>, id: &str) -> Result<(), StoreError> {
    if let Some((rowid, id, text, summary)) = indexed_row(tx, id)? {
        tx.prepare_cached(
            "INSERT INTO genes_fts(rowid, gene_id, content, complement) VALUES (?, ?, ?, ?)",
        )?
        .execute(params![rowid, id, text, summary])?;
    }
    Ok(())
}

/// Removing words the index does not hold would damage it.
fn forget_text(tx: &Transaction<'_>, old: &IndexedRow) -> Result<(), StoreError> {
    if is_indexed(tx, old.0)? {
        tx.prepare_cached(
            "INSERT INTO genes_fts(genes_fts, rowid, gene_id, content, complement) \
             VALUES ('delete', ?, ?, ?, ?)",
        )?
        .execute(params![old.0, old.1, old.2, old.3])?;
    }
    Ok(())
}

/// Finds the rows of a document through the index itself, because its id is
/// one of the indexed texts. Without a hit the whole table is searched.
fn forget_text_by_id(tx: &Transaction<'_>, id: &str) -> Result<(), StoreError> {
    let find = || -> rusqlite::Result<Vec<i64>> {
        let phrase = format!("gene_id : \"{}\"", id.replace('"', "\"\""));
        tx.prepare_cached("SELECT rowid, gene_id FROM genes_fts WHERE genes_fts MATCH ?")?
            .query_map([phrase], |row| Ok((row.get(0)?, row.get(1)?)))?
            .filter_map(|row| match row {
                Ok((rowid, found)) => {
                    let found: String = found;
                    (found == id).then_some(Ok(rowid))
                }
                Err(e) => Some(Err(e)),
            })
            .collect()
    };
    let rows = match id.contains('\0') {
        true => Vec::new(), // would cut the phrase short
        false => find().unwrap_or_default(),
    };
    if rows.is_empty() {
        tx.execute("DELETE FROM genes_fts WHERE gene_id = ?", [id])?;
    }
    for row in rows {
        tx.prepare_cached("DELETE FROM genes_fts WHERE rowid = ?")?
            .execute([row])?;
    }
    Ok(())
}

// -- Entities and file names -------------------------------------------------

/// Where the entities and the file name of the document that is replaced are
/// found. A big ingest drops the indexes for that (`bulk.rs`), and without
/// them looking for the document's id would read both tables.
enum Old {
    ById,
    /// Its entities and its source.
    ByKey(Vec<String>, Option<String>),
}

impl Old {
    /// Before the row and its tags change.
    fn of(tx: &Transaction<'_>, id: &str, exists: bool) -> Result<Self, StoreError> {
        let indexes: i64 = tx
            .prepare_cached(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' \
                 AND name IN ('idx_entity_graph_gene', 'idx_filename_gene')",
            )?
            .query_row([], |row| row.get(0))?;
        if indexes == 2 {
            return Ok(Self::ById);
        }
        if !exists {
            return Ok(Self::ByKey(Vec::new(), None));
        }
        let entities = tx
            .prepare_cached(
                "SELECT tag_value FROM promoter_index WHERE gene_id = ? AND tag_type = 'entity'",
            )?
            .query_map([id], |row| row.get(0))?
            .collect::<Result<_, _>>()?;
        let source = tx
            .prepare_cached("SELECT source_id FROM genes WHERE gene_id = ?")?
            .query_row([id], |row| row.get(0))?;
        Ok(Self::ByKey(entities, source))
    }

    fn forget_entities(&self, tx: &Transaction<'_>, id: &str) -> Result<(), StoreError> {
        match self {
            Self::ById => {
                tx.prepare_cached("DELETE FROM entity_graph WHERE gene_id = ?")?
                    .execute([id])?;
            }
            Self::ByKey(entities, _) => {
                let sql = "DELETE FROM entity_graph WHERE entity = ? AND gene_id = ?";
                let mut delete = tx.prepare_cached(sql)?;
                for entity in entities {
                    delete.execute([entity.as_str(), id])?;
                }
            }
        }
        Ok(())
    }

    fn forget_file_name(&self, tx: &Transaction<'_>, id: &str) -> Result<(), StoreError> {
        match self {
            Self::ById => {
                tx.prepare_cached("DELETE FROM filename_index WHERE gene_id = ?")?
                    .execute([id])?;
            }
            Self::ByKey(_, source) => {
                if let Some(stem) = source.as_deref().and_then(filename_stem) {
                    let sql = "DELETE FROM filename_index WHERE filename_stem = ? AND gene_id = ?";
                    tx.prepare_cached(sql)?.execute([stem.as_str(), id])?;
                }
            }
        }
        Ok(())
    }
}

fn write_entities(tx: &Transaction<'_>, id: &str, entities: &[String]) -> Result<(), StoreError> {
    let mut write =
        tx.prepare_cached("INSERT OR IGNORE INTO entity_graph (entity, gene_id) VALUES (?, ?)")?;
    for entity in entities.iter().take(MAX_ENTITIES) {
        write.execute([&lower(entity), id])?;
    }
    Ok(())
}

/// `auto_link_by_entity`: links a document to the ten that share the most
/// entities with it, at least two. An entity that more than `cutoff`
/// documents have says nothing (0: every entity counts).
fn link_by_entity(
    tx: &Transaction<'_>,
    id: &str,
    entities: &[String],
    cutoff: i64,
    now: f64,
) -> Result<(), StoreError> {
    if entities.len() < 2 {
        return Ok(());
    }
    let mut asked: Vec<String> = entities
        .iter()
        .take(MAX_ENTITIES)
        .map(|e| lower(e))
        .collect();
    if cutoff > 0 {
        let mut count = tx.prepare_cached(
            "SELECT COUNT(*) FROM (SELECT 1 FROM entity_graph WHERE entity = ? LIMIT ?)",
        )?;
        let mut kept = Vec::with_capacity(asked.len());
        for entity in asked {
            let documents: i64 = count.query_row(params![entity, cutoff + 1], |r| r.get(0))?;
            if documents <= cutoff {
                kept.push(entity);
            }
        }
        asked = kept;
        if asked.len() < 2 {
            return Ok(());
        }
    }
    let sql = format!(
        "SELECT gene_id, COUNT(*) AS shared FROM entity_graph WHERE entity IN ({}) \
         AND gene_id != ? GROUP BY gene_id HAVING shared >= 2 ORDER BY shared DESC, gene_id \
         LIMIT 10",
        placeholders(asked.len())
    );
    let peers: Vec<(String, i64)> = tx
        .prepare_cached(&sql)?
        .query_map(
            params_from_iter(asked.iter().map(String::as_str).chain([id])),
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?
        .collect::<Result<_, _>>()?;
    let mut write = tx.prepare_cached(
        "INSERT OR REPLACE INTO gene_relations \
         (gene_id_a, gene_id_b, relation, confidence, updated_at) VALUES (?, ?, ?, ?, ?)",
    )?;
    for (peer, shared) in peers {
        let confidence = (shared as f64 / asked.len() as f64).min(1.0);
        write.execute(params![id, peer, COVER, confidence, now])?;
    }
    Ok(())
}

/// Whether so many files have this name that it says nothing.
pub(crate) fn is_common_stem(stem: &str) -> bool {
    const COMMON: [&str; 18] = [
        "__init__", "__main__", "index", "main", "test", "tests", "config", "setup", "readme",
        "license", "notice", "package", "mod", "lib", "util", "utils", "helper", "helpers",
    ];
    COMMON.contains(&stem)
}

/// The name of a file without its ending, when it is worth looking for.
pub fn filename_stem(source: &str) -> Option<String> {
    let name = source.rsplit(['/', '\\']).next()?;
    let (stem, ending) = name.rsplit_once('.')?;
    let is_ending =
        (1..=6).contains(&ending.len()) && ending.bytes().all(|b| b.is_ascii_alphanumeric());
    let is_plain = stem
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b));
    if stem.is_empty() || !is_ending || !is_plain {
        return None;
    }
    let stem = stem.to_ascii_lowercase();
    let stem = stem.split('.').next().unwrap_or_default();
    (stem.len() >= 2 && !is_common_stem(stem)).then(|| stem.to_string())
}
