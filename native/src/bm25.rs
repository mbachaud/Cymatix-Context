//! Block-Max WAND BM25 sidecar index backed by `tantivy` (#552 / v0.13).
//!
//! SQLite remains the single source of truth. This module builds and queries a
//! read-optimized Tantivy index stored beside `<genome>.db` (e.g.
//! `<genome>.db.tantivy/`) so Tier-3 BM25 + `bm25_shortlist` run in ~0.4-5 ms
//! at 1M+ chunks instead of 1.5-2.0 s in single-threaded SQLite FTS5.
//!
//! Parity with SQLite `genes_fts(gene_id, content, complement)`:
//! - Indexes all three columns (`gene_id`, `content`, `complement`).
//! - Uses a `unicode61`-style tokenizer (`c.is_alphanumeric() || c == '_'`) +
//!   lowercase so code identifiers like `is_monotonic_increasing` stay intact.
//! - Uses `PhraseQuery` for multi-token terms (e.g. `"us-east-1"`), matching
//!   SQLite FTS5 quoted-term semantics.

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::Instant;

use rusqlite::{Connection, OpenFlags};
use tantivy::collector::TopDocs;
use tantivy::query::{BooleanQuery, Occur, PhraseQuery, Query, TermQuery};
use tantivy::schema::{
    Field, IndexRecordOption, Schema, TextFieldIndexing, TextOptions, Value as TantivyValue,
    STORED, STRING,
};
use tantivy::tokenizer::{LowerCaser, TextAnalyzer, Token, TokenStream, Tokenizer};
use tantivy::{doc, Index, IndexReader, ReloadPolicy, TantivyDocument, Term};

const TOKENIZER_NAME: &str = "cymatix_unicode61";

/// Tokenizer matching SQLite FTS5's default `unicode61`: contiguous runs of
/// `char::is_alphanumeric() || c == '_'`.
#[derive(Clone, Default)]
struct Unicode61Tokenizer;

struct Unicode61TokenStream<'a> {
    text: &'a str,
    chars: std::str::CharIndices<'a>,
    token: Token,
}

impl Tokenizer for Unicode61Tokenizer {
    type TokenStream<'a> = Unicode61TokenStream<'a>;

    fn token_stream<'a>(&'a mut self, text: &'a str) -> Self::TokenStream<'a> {
        Unicode61TokenStream {
            text,
            chars: text.char_indices(),
            token: Token::default(),
        }
    }
}

#[inline]
fn is_fts_token_char(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

impl<'a> TokenStream for Unicode61TokenStream<'a> {
    fn advance(&mut self) -> bool {
        self.token.text.clear();
        self.token.position = self.token.position.wrapping_add(1);
        while let Some((start, c)) = self.chars.next() {
            if is_fts_token_char(c) {
                let mut end = start + c.len_utf8();
                while let Some((idx, nc)) = self.chars.clone().next() {
                    if is_fts_token_char(nc) {
                        self.chars.next();
                        end = idx + nc.len_utf8();
                    } else {
                        break;
                    }
                }
                self.token.offset_from = start;
                self.token.offset_to = end;
                self.token.text.push_str(&self.text[start..end]);
                return true;
            }
        }
        false
    }

    fn token(&self) -> &Token {
        &self.token
    }

    fn token_mut(&mut self) -> &mut Token {
        &mut self.token
    }
}

struct CachedIndex {
    index: Index,
    reader: IndexReader,
    gene_id_field: Field,
    body_field: Field,
}

static BM25_POOL: Mutex<Option<HashMap<String, Arc<CachedIndex>>>> = Mutex::new(None);

fn norm_dir_key(dir: &str) -> String {
    if let Ok(canon) = std::fs::canonicalize(dir) {
        return canon.to_string_lossy().into_owned();
    }
    #[cfg(windows)]
    {
        dir.replace('/', "\\")
    }
    #[cfg(not(windows))]
    {
        dir.to_string()
    }
}

fn build_schema() -> (Schema, Field, Field) {
    let mut builder = Schema::builder();
    let gene_id = builder.add_text_field("gene_id", STRING | STORED);
    let text_indexing = TextFieldIndexing::default()
        .set_tokenizer(TOKENIZER_NAME)
        .set_index_option(IndexRecordOption::WithFreqsAndPositions);
    let text_opts = TextOptions::default().set_indexing_options(text_indexing);
    let body = builder.add_text_field("body", text_opts);
    (builder.build(), gene_id, body)
}

fn register_tokenizer(index: &Index) {
    let analyzer = TextAnalyzer::builder(Unicode61Tokenizer)
        .filter(LowerCaser)
        .build();
    index.tokenizers().register(TOKENIZER_NAME, analyzer);
}

fn open_cached(index_dir: &str) -> Result<Arc<CachedIndex>, String> {
    let key = norm_dir_key(index_dir);
    {
        let g = BM25_POOL.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(map) = g.as_ref() {
            if let Some(ci) = map.get(&key) {
                return Ok(Arc::clone(ci));
            }
        }
    }

    let path = Path::new(index_dir);
    if !path.is_dir() {
        return Err(format!("tantivy index dir not found: {index_dir}"));
    }
    let index = Index::open_in_dir(path).map_err(|e| format!("open tantivy index: {e}"))?;
    register_tokenizer(&index);
    let schema = index.schema();
    let gene_id_field = schema
        .get_field("gene_id")
        .map_err(|e| format!("missing gene_id field: {e}"))?;
    let body_field = schema
        .get_field("body")
        .map_err(|e| format!("missing body field: {e}"))?;
    let reader = index
        .reader_builder()
        .reload_policy(ReloadPolicy::Manual)
        .try_into()
        .map_err(|e| format!("build tantivy reader: {e}"))?;

    let ci = Arc::new(CachedIndex {
        index,
        reader,
        gene_id_field,
        body_field,
    });
    let mut g = BM25_POOL.lock().unwrap_or_else(|e| e.into_inner());
    let map = g.get_or_insert_with(HashMap::new);
    map.insert(key, Arc::clone(&ci));
    Ok(ci)
}

/// Drop cached Tantivy readers (all, or for one index_dir) so files can be
/// rebuilt or removed on Windows.
pub fn clear_pool(index_dir: Option<&str>) {
    let mut g = BM25_POOL.lock().unwrap_or_else(|e| e.into_inner());
    match index_dir {
        None => *g = None,
        Some(dir) => {
            if let Some(map) = g.as_mut() {
                let key = norm_dir_key(dir);
                map.remove(&key);
                map.remove(dir);
                #[cfg(windows)]
                map.remove(&dir.replace('/', "\\"));
            }
        }
    }
}

/// Build a fresh Tantivy BM25 index from SQLite `genes(gene_id, content, complement)`.
/// Streams rows directly in Rust with multi-threaded Tantivy indexing.
pub fn build_from_sqlite(
    db_path: &str,
    index_dir: &str,
    num_threads: usize,
    heap_mb: usize,
) -> Result<(usize, f64), String> {
    let t0 = Instant::now();
    clear_pool(Some(index_dir));

    let dir_path = Path::new(index_dir);
    if dir_path.exists() {
        std::fs::remove_dir_all(dir_path)
            .map_err(|e| format!("remove existing tantivy dir: {e}"))?;
    }
    std::fs::create_dir_all(dir_path).map_err(|e| format!("create tantivy dir: {e}"))?;

    let (schema, gene_id_field, body_field) = build_schema();
    let index = Index::create_in_dir(dir_path, schema)
        .map_err(|e| format!("create tantivy index: {e}"))?;
    register_tokenizer(&index);

    let threads = num_threads.clamp(1, 16);
    let mem_bytes = heap_mb.clamp(64, 4096) * 1024 * 1024;
    let mut writer = index
        .writer_with_num_threads(threads, mem_bytes)
        .map_err(|e| format!("create tantivy writer: {e}"))?;

    let conn = Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(|e| format!("open sqlite {db_path}: {e}"))?;

    let mut stmt = conn
        .prepare("SELECT gene_id, COALESCE(content, ''), COALESCE(complement, '') FROM genes")
        .map_err(|e| format!("prepare genes scan: {e}"))?;
    let mut rows = stmt
        .query([])
        .map_err(|e| format!("query genes scan: {e}"))?;

    let mut count = 0usize;
    let mut combined = String::with_capacity(4096);
    while let Some(r) = rows
        .next()
        .map_err(|e| format!("step genes scan: {e}"))?
    {
        let gid: String = r.get(0).map_err(|e| format!("read gene_id: {e}"))?;
        let content: String = r.get(1).map_err(|e| format!("read content: {e}"))?;
        let complement: String = r.get(2).map_err(|e| format!("read complement: {e}"))?;
        combined.clear();
        combined.push_str(&gid);
        if !content.is_empty() {
            combined.push('\n');
            combined.push_str(&content);
        }
        if !complement.is_empty() {
            combined.push('\n');
            combined.push_str(&complement);
        }
        writer
            .add_document(doc!(
                gene_id_field => gid,
                body_field => combined.as_str(),
            ))
            .map_err(|e| format!("add_document: {e}"))?;
        count += 1;
    }

    writer
        .commit()
        .map_err(|e| format!("commit tantivy index: {e}"))?;
    drop(writer);

    Ok((count, t0.elapsed().as_secs_f64()))
}

/// Query the Tantivy BM25 index with OR-joined terms using Block-Max WAND.
/// Multi-token terms (e.g. `"us-east-1"`) become exact `PhraseQuery` clauses
/// matching SQLite FTS5 quoted-term semantics.
/// Returns `[(gene_id, -bm25_score), ...]` (negative rank convention matching
/// SQLite FTS5 `ORDER BY rank`, lower = better).
pub fn search(
    index_dir: &str,
    terms: &[String],
    limit: usize,
) -> Result<Vec<(String, f64)>, String> {
    if terms.is_empty() || limit == 0 {
        return Ok(Vec::new());
    }
    let ci = open_cached(index_dir)?;
    let mut analyzer = ci
        .index
        .tokenizers()
        .get(TOKENIZER_NAME)
        .ok_or_else(|| "missing tokenizer".to_string())?;

    let mut seen_clauses: HashSet<Vec<String>> = HashSet::with_capacity(terms.len());
    let mut subqueries: Vec<(Occur, Box<dyn Query>)> = Vec::with_capacity(terms.len());
    for raw in terms {
        let mut toks: Vec<String> = Vec::new();
        let mut stream = analyzer.token_stream(raw);
        while stream.advance() {
            let tok = stream.token().text.as_str();
            if !tok.is_empty() {
                toks.push(tok.to_string());
            }
        }
        if toks.is_empty() || !seen_clauses.insert(toks.clone()) {
            continue;
        }
        if toks.len() == 1 {
            let term = Term::from_field_text(ci.body_field, &toks[0]);
            let q = TermQuery::new(term, IndexRecordOption::WithFreqs);
            subqueries.push((Occur::Should, Box::new(q)));
        } else {
            let phrase_terms: Vec<Term> = toks
                .iter()
                .map(|t| Term::from_field_text(ci.body_field, t))
                .collect();
            subqueries.push((Occur::Should, Box::new(PhraseQuery::new(phrase_terms))));
        }
    }
    if subqueries.is_empty() {
        return Ok(Vec::new());
    }

    let query = BooleanQuery::new(subqueries);
    let searcher = ci.reader.searcher();
    let top_docs = searcher
        .search(&query, &TopDocs::with_limit(limit))
        .map_err(|e| format!("tantivy search: {e}"))?;

    let mut out = Vec::with_capacity(top_docs.len());
    for (score, doc_addr) in top_docs {
        let retrieved: TantivyDocument = searcher
            .doc(doc_addr)
            .map_err(|e| format!("fetch doc: {e}"))?;
        if let Some(gid) = retrieved
            .get_first(ci.gene_id_field)
            .and_then(|v| v.as_str())
        {
            out.push((gid.to_string(), -(score as f64)));
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn build_and_search_bm25_sidecar() {
        let base = std::env::temp_dir().join(format!("cymatix_bm25_test_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();
        let db = base.join("test.db");
        let idx_dir = base.join("test.db.tantivy");

        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, content TEXT, complement TEXT); \
             INSERT INTO genes VALUES \
               ('g1', 'Redwood Console rollout incident in us-east-1 with latency spike', 'src/rollout.py'), \
               ('g2', 'Office facilities watering schedule for common-area snake plants', 'facilities/plants.md'), \
               ('g3', 'Check is_monotonic_increasing before sorting', 'pandas/core/indexes/base.py');",
        )
        .unwrap();
        drop(conn);

        let (n, _elapsed) = build_from_sqlite(
            db.to_str().unwrap(),
            idx_dir.to_str().unwrap(),
            2,
            64,
        )
        .unwrap();
        assert_eq!(n, 3);

        // Underscore identifier stays intact (does not match generic 'increasing' alone).
        let hits_code = search(
            idx_dir.to_str().unwrap(),
            &["is_monotonic_increasing".into()],
            5,
        )
        .unwrap();
        assert_eq!(hits_code.len(), 1);
        assert_eq!(hits_code[0].0, "g3");
        assert!(hits_code[0].1 < 0.0);

        // Complement column is indexed and searchable.
        let hits_comp = search(
            idx_dir.to_str().unwrap(),
            &["facilities".into(), "plants".into()],
            5,
        )
        .unwrap();
        assert_eq!(hits_comp[0].0, "g2");

        // Multi-token hyphenated term matches as exact PhraseQuery.
        let hits_phrase = search(
            idx_dir.to_str().unwrap(),
            &["us-east-1".into()],
            5,
        )
        .unwrap();
        assert_eq!(hits_phrase.len(), 1);
        assert_eq!(hits_phrase[0].0, "g1");

        clear_pool(Some(idx_dir.to_str().unwrap()));
        let _ = std::fs::remove_dir_all(&base);
    }
}
