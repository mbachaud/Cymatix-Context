//! Block-Max WAND BM25 sidecar index backed by `tantivy` (#552 / v0.13).
//!
//! SQLite remains the single source of truth. This module builds and queries a
//! read-optimized Tantivy index stored beside `<genome>.db` (e.g.
//! `<genome>.db.tantivy/`) so Tier-3 BM25 + `bm25_shortlist` run in ~0.4-50 ms
//! at 1M+ chunks instead of 1.5-2.0 s in single-threaded SQLite FTS5.
//!
//! Schema v1 (default): one `body` field = `gene_id` + `content` + `complement`
//! with a `unicode61`-style tokenizer (`c.is_alphanumeric() || c == '_'`) +
//! lowercase, matching SQLite `genes_fts`; multi-token terms (`"us-east-1"`)
//! become `PhraseQuery` clauses, matching FTS5 quoted-term semantics.
//!
//! Schema v2 (EXPERIMENTAL opt-in, `schema = "v2"` at build time; the schema is
//! read back from the index at search time):
//! - `body_exact`: `content` (+ `complement` unless it is a prefix of content)
//!   with the same `unicode61` tokenizer as v1.
//! - `body_stem`: the same text, split on punctuation and `_`, lowercased,
//!   English Porter stemmed.
//! - `meta`: `gene_id` + `source_id`, split on `/ \ _ - .` and lowercased.
//!
//! `search` weights the v2 fields with `Boosts { exact, stem, meta }` (a boost
//! of 0 drops that field's clauses); v1 indexes ignore the boosts.

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::{Arc, Mutex, RwLock};
use std::time::Instant;

use rusqlite::{Connection, OpenFlags};
use tantivy::collector::TopDocs;
use tantivy::directory::MmapDirectory;
use tantivy::indexer::merge_indices;
use tantivy::query::{
    Bm25StatisticsProvider, BooleanQuery, BoostQuery, Occur, PhraseQuery, Query, TermQuery,
};
use tantivy::schema::{
    Field, IndexRecordOption, Schema, TextFieldIndexing, TextOptions, Value as TantivyValue,
    STORED, STRING,
};
use tantivy::tokenizer::{
    Language, LowerCaser, SimpleTokenizer, Stemmer, TextAnalyzer, Token, TokenStream, Tokenizer,
};
use tantivy::{
    doc, Index, IndexReader, IndexWriter, ReloadPolicy, Searcher, SingleSegmentIndexWriter,
    TantivyDocument, Term,
};

const TOKENIZER_NAME: &str = "cymatix_unicode61";
const TOKENIZER_SPLIT_LOWER: &str = "cymatix_split_lower";
const TOKENIZER_SPLIT_PORTER_EN: &str = "cymatix_split_porter_en";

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
    // v1 single-field
    body_field: Option<Field>,
    body_tokenizer: String,
    // v2 multi-field
    body_exact_field: Option<Field>,
    body_stem_field: Option<Field>,
    meta_field: Option<Field>,
}

static BM25_POOL: Mutex<Option<HashMap<String, Arc<CachedIndex>>>> = Mutex::new(None);

/// Searches hold this shared; `swap_dir` holds it exclusively, so no reader of
/// this process has files of the directory open while it is renamed (Windows
/// refuses the rename otherwise).
static SWAP_GATE: RwLock<()> = RwLock::new(());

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

/// Query-time field weights for v2 indexes (ignored by v1 indexes).
#[derive(Clone, Copy, Debug)]
pub struct Boosts {
    pub exact: f32,
    pub stem: f32,
    pub meta: f32,
}

impl Default for Boosts {
    fn default() -> Self {
        // Equal weights: the 2026-12-07 10-bed joint boost sweep beat the ERB-tuned
        // e=1.0 s=0.35 m=0.5 (delivered +122/-33, no bed net-negative).
        Boosts {
            exact: 1.0,
            stem: 1.0,
            meta: 1.0,
        }
    }
}

/// Sidecar schema chosen at build time.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SchemaVersion {
    V1,
    V2,
}

impl SchemaVersion {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_ascii_lowercase().as_str() {
            "v1" | "1" | "" => Ok(SchemaVersion::V1),
            "v2" | "2" => Ok(SchemaVersion::V2),
            other => Err(format!(
                "unknown tantivy schema {other:?} (expected v1 or v2)"
            )),
        }
    }
}

fn build_schema_v1(tokenizer_name: &str) -> (Schema, Field, Field) {
    let mut builder = Schema::builder();
    let gene_id = builder.add_text_field("gene_id", STRING | STORED);
    let text_indexing = TextFieldIndexing::default()
        .set_tokenizer(tokenizer_name)
        .set_index_option(IndexRecordOption::WithFreqsAndPositions);
    let text_opts = TextOptions::default().set_indexing_options(text_indexing);
    let body = builder.add_text_field("body", text_opts);
    (builder.build(), gene_id, body)
}

fn build_schema_v2() -> (Schema, Field, Field, Field, Field) {
    let mut builder = Schema::builder();
    let gene_id = builder.add_text_field("gene_id", STRING | STORED);

    let exact_opts = TextOptions::default().set_indexing_options(
        TextFieldIndexing::default()
            .set_tokenizer(TOKENIZER_NAME)
            .set_index_option(IndexRecordOption::WithFreqsAndPositions),
    );
    let body_exact = builder.add_text_field("body_exact", exact_opts);

    let stem_opts = TextOptions::default().set_indexing_options(
        TextFieldIndexing::default()
            .set_tokenizer(TOKENIZER_SPLIT_PORTER_EN)
            .set_index_option(IndexRecordOption::WithFreqs),
    );
    let body_stem = builder.add_text_field("body_stem", stem_opts);

    let meta_opts = TextOptions::default().set_indexing_options(
        TextFieldIndexing::default()
            .set_tokenizer(TOKENIZER_SPLIT_LOWER)
            .set_index_option(IndexRecordOption::WithFreqs),
    );
    let meta = builder.add_text_field("meta", meta_opts);

    (builder.build(), gene_id, body_exact, body_stem, meta)
}

fn register_tokenizers(index: &Index) {
    let u61 = TextAnalyzer::builder(Unicode61Tokenizer)
        .filter(LowerCaser)
        .build();
    index.tokenizers().register(TOKENIZER_NAME, u61);

    let split_lower = TextAnalyzer::builder(SimpleTokenizer::default())
        .filter(LowerCaser)
        .build();
    index
        .tokenizers()
        .register(TOKENIZER_SPLIT_LOWER, split_lower);

    let split_porter = TextAnalyzer::builder(SimpleTokenizer::default())
        .filter(LowerCaser)
        .filter(Stemmer::new(Language::English))
        .build();
    index
        .tokenizers()
        .register(TOKENIZER_SPLIT_PORTER_EN, split_porter);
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
    register_tokenizers(&index);
    let schema = index.schema();
    let gene_id_field = schema
        .get_field("gene_id")
        .map_err(|e| format!("missing gene_id field: {e}"))?;

    let body_field = schema.get_field("body").ok();
    let body_exact_field = schema.get_field("body_exact").ok();
    let body_stem_field = schema.get_field("body_stem").ok();
    let meta_field = schema.get_field("meta").ok();

    if body_field.is_none() && body_exact_field.is_none() {
        return Err("missing body or body_exact field in tantivy schema".to_string());
    }

    let body_tokenizer = if let Some(bf) = body_field {
        match schema.get_field_entry(bf).field_type() {
            tantivy::schema::FieldType::Str(opts) => opts
                .get_indexing_options()
                .map(|o| o.tokenizer().to_string())
                .unwrap_or_else(|| TOKENIZER_NAME.to_string()),
            _ => TOKENIZER_NAME.to_string(),
        }
    } else {
        TOKENIZER_NAME.to_string()
    };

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
        body_tokenizer,
        body_exact_field,
        body_stem_field,
        meta_field,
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

fn table_has_column(conn: &Connection, table: &str, col: &str) -> bool {
    let sql = format!("PRAGMA table_info({table})");
    if let Ok(mut stmt) = conn.prepare(&sql) {
        if let Ok(mut rows) = stmt.query([]) {
            while let Ok(Some(r)) = rows.next() {
                if let Ok(name) = r.get::<_, String>(1) {
                    if name == col {
                        return true;
                    }
                }
            }
        }
    }
    false
}

/// v2 field texts of one document: `body` (exact + stem fields) and `meta`.
fn v2_text(
    gid: &str,
    content: &str,
    complement: &str,
    source_id: &str,
    body: &mut String,
    meta: &mut String,
) {
    // Avoid doubling length when complement is a verbatim prefix/copy of content.
    body.clear();
    body.push_str(content);
    if !complement.is_empty() && !content.starts_with(complement) {
        if !body.is_empty() {
            body.push('\n');
        }
        body.push_str(complement);
    }
    meta.clear();
    meta.push_str(gid);
    if !source_id.is_empty() {
        meta.push(' ');
        meta.push_str(source_id);
    }
}

/// v1 `body` text of one document.
fn v1_text(gid: &str, content: &str, complement: &str, out: &mut String) {
    out.clear();
    out.push_str(gid);
    if !content.is_empty() {
        out.push('\n');
        out.push_str(content);
    }
    if !complement.is_empty() {
        out.push('\n');
        out.push_str(complement);
    }
}

/// The fields of a new index.
#[derive(Clone, Copy)]
enum Fields {
    V1 {
        gene_id: Field,
        body: Field,
    },
    V2 {
        gene_id: Field,
        exact: Field,
        stem: Field,
        meta: Field,
    },
}

impl Fields {
    fn document(self, row: &OverlayDoc, body: &mut String, meta: &mut String) -> TantivyDocument {
        match self {
            Self::V1 {
                gene_id,
                body: field,
            } => {
                v1_text(&row.gene_id, &row.content, &row.complement, body);
                doc!(gene_id => row.gene_id.as_str(), field => body.as_str())
            }
            Self::V2 {
                gene_id,
                exact,
                stem,
                meta: field,
            } => {
                v2_text(
                    &row.gene_id,
                    &row.content,
                    &row.complement,
                    &row.source_id,
                    body,
                    meta,
                );
                doc!(
                    gene_id => row.gene_id.as_str(),
                    exact => body.as_str(),
                    stem => body.as_str(),
                    field => meta.as_str(),
                )
            }
        }
    }
}

/// Build a fresh Tantivy BM25 index from SQLite `genes`.
///
/// Every thread indexes a run of consecutive rows, and the runs are joined in
/// the order of the rows into one segment. So the index depends on the rows
/// alone. When threads shared the rows as they came, chance decided the order
/// of hits with equal scores.
pub fn build_from_sqlite(
    db_path: &str,
    index_dir: &str,
    num_threads: usize,
    heap_mb: usize,
    schema: SchemaVersion,
) -> Result<(usize, f64), String> {
    build_from_sqlite_with_schema(
        db_path,
        index_dir,
        num_threads,
        heap_mb,
        schema == SchemaVersion::V2,
    )
}

fn build_from_sqlite_with_schema(
    db_path: &str,
    index_dir: &str,
    num_threads: usize,
    heap_mb: usize,
    v2: bool,
) -> Result<(usize, f64), String> {
    let t0 = Instant::now();
    clear_pool(Some(index_dir));

    let dir_path = Path::new(index_dir);
    if dir_path.exists() {
        std::fs::remove_dir_all(dir_path)
            .map_err(|e| format!("remove existing tantivy dir: {e}"))?;
    }
    let runs_dir = dir_path.join("runs");
    std::fs::create_dir_all(&runs_dir).map_err(|e| format!("create tantivy dir: {e}"))?;

    let (schema, fields) = if v2 {
        let (schema, gene_id, exact, stem, meta) = build_schema_v2();
        (
            schema,
            Fields::V2 {
                gene_id,
                exact,
                stem,
                meta,
            },
        )
    } else {
        let (schema, gene_id, body) = build_schema_v1(TOKENIZER_NAME);
        (schema, Fields::V1 { gene_id, body })
    };
    let threads = num_threads.clamp(1, 16);
    let heap = heap_mb.clamp(64, 4096) * 1024 * 1024;
    // An index in memory takes several times the space of its text.
    let run_bytes = heap / threads / 4;

    let (send, receive) = std::sync::mpsc::sync_channel::<(usize, Vec<OverlayDoc>)>(0);
    // Held by the workers alone: once all have failed, sending fails too.
    let receive = Arc::new(Mutex::new(receive));
    let work = |receive: Arc<Mutex<std::sync::mpsc::Receiver<(usize, Vec<OverlayDoc>)>>>| -> Result<Vec<(usize, Index)>, String> {
        let mut done = Vec::new();
        loop {
            let next = receive.lock().unwrap_or_else(|e| e.into_inner()).recv();
            let Ok((n, rows)) = next else {
                return Ok(done);
            };
            let dir = runs_dir.join(n.to_string());
            done.push((n, index_run(&dir, &schema, fields, rows, heap / threads)?));
        }
    };
    let (count, mut runs) = std::thread::scope(|scope| {
        let work = &work;
        let workers: Vec<_> = (0..threads)
            .map(|_| {
                let receive = receive.clone();
                scope.spawn(move || work(receive))
            })
            .collect();
        drop(receive);
        let read = read_runs(db_path, run_bytes, |n, rows| send.send((n, rows)).is_ok());
        drop(send);
        let mut runs = Vec::new();
        for worker in workers {
            runs.extend(
                worker
                    .join()
                    .map_err(|_| "a tantivy worker panicked".to_string())??,
            );
        }
        Ok::<_, String>((read?, runs))
    })?;
    runs.sort_by_key(|(n, _)| *n);
    let runs: Vec<Index> = runs.into_iter().map(|(_, index)| index).collect();
    if runs.is_empty() {
        Index::create_in_dir(dir_path, schema).map_err(|e| format!("create tantivy index: {e}"))?;
    } else {
        let out = MmapDirectory::open(dir_path).map_err(|e| format!("open tantivy dir: {e}"))?;
        merge_indices(&runs, out).map_err(|e| format!("join tantivy runs: {e}"))?;
    }
    // Windows deletes no file that is still open.
    drop(runs);
    std::fs::remove_dir_all(&runs_dir).map_err(|e| format!("remove tantivy runs: {e}"))?;
    Ok((count, t0.elapsed().as_secs_f64()))
}

/// Hands on every document in the order of the rows, in runs of about `bytes`
/// of text, until `take` returns false. Returns how many there are.
fn read_runs(
    db_path: &str,
    bytes: usize,
    take: impl Fn(usize, Vec<OverlayDoc>) -> bool,
) -> Result<usize, String> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(db_path, flags)
        .map_err(|e| format!("open sqlite {db_path}: {e}"))?;
    let source_id = if table_has_column(&conn, "genes", "source_id") {
        "COALESCE(source_id, '')"
    } else {
        "''"
    };
    let sql = format!(
        "SELECT gene_id, COALESCE(content, ''), COALESCE(complement, ''), {source_id} FROM genes ORDER BY rowid"
    );
    let mut stmt = conn
        .prepare(&sql)
        .map_err(|e| format!("prepare genes scan: {e}"))?;
    let mut rows = stmt
        .query([])
        .map_err(|e| format!("query genes scan: {e}"))?;
    let (mut count, mut n, mut size, mut run) = (0, 0, 0, Vec::new());
    while let Some(r) = rows.next().map_err(|e| format!("step genes scan: {e}"))? {
        let column = |at: usize| {
            r.get::<_, String>(at)
                .map_err(|e| format!("read genes column {at}: {e}"))
        };
        let row = OverlayDoc {
            gene_id: column(0)?,
            content: column(1)?,
            complement: column(2)?,
            source_id: column(3)?,
        };
        size += row.gene_id.len() + row.content.len() + row.complement.len() + row.source_id.len();
        run.push(row);
        count += 1;
        if size >= bytes {
            if !take(n, std::mem::take(&mut run)) {
                return Ok(count);
            }
            n += 1;
            size = 0;
        }
    }
    if !run.is_empty() {
        take(n, run);
    }
    Ok(count)
}

/// One segment of its own, in its own folder.
fn index_run(
    dir: &Path,
    schema: &Schema,
    fields: Fields,
    rows: Vec<OverlayDoc>,
    memory: usize,
) -> Result<Index, String> {
    std::fs::create_dir(dir).map_err(|e| format!("create {}: {e}", dir.display()))?;
    let index = Index::create_in_dir(dir, schema.clone())
        .map_err(|e| format!("create tantivy run: {e}"))?;
    register_tokenizers(&index);
    let mut writer = SingleSegmentIndexWriter::new(index, memory)
        .map_err(|e| format!("create tantivy writer: {e}"))?;
    let (mut body, mut meta) = (String::with_capacity(4096), String::with_capacity(256));
    for row in &rows {
        writer
            .add_document(fields.document(row, &mut body, &mut meta))
            .map_err(|e| format!("add_document: {e}"))?;
    }
    drop(rows);
    writer
        .finalize()
        .map_err(|e| format!("write tantivy run: {e}"))
}

fn tokenize_with(analyzer: &mut TextAnalyzer, raw: &str) -> Vec<String> {
    let mut toks = Vec::new();
    let mut stream = analyzer.token_stream(raw);
    while stream.advance() {
        let tok = stream.token().text.as_str();
        if !tok.is_empty() {
            toks.push(tok.to_string());
        }
    }
    toks
}

/// The words of a text as the `body_stem` field holds them, in order.
pub fn stems(text: &str) -> Vec<String> {
    let mut analyzer = TextAnalyzer::builder(SimpleTokenizer::default())
        .filter(LowerCaser)
        .filter(Stemmer::new(Language::English))
        .build();
    tokenize_with(&mut analyzer, text)
}

/// How many documents hold each of these [`stems`], and how many documents
/// there are. `None` for an index without stems.
pub fn doc_freqs(index_dir: &str, stems: &[String]) -> Result<Option<(Vec<u64>, u64)>, String> {
    let _gate = SWAP_GATE.read().unwrap_or_else(|e| e.into_inner());
    let ci = open_cached(index_dir)?;
    let Some(field) = ci.body_stem_field else {
        return Ok(None);
    };
    let searcher = ci.reader.searcher();
    let count = |stem: &String| searcher.doc_freq(&Term::from_field_text(field, stem));
    let counts = stems.iter().map(count).collect::<Result<Vec<u64>, _>>();
    let counts = counts.map_err(|e| format!("count documents: {e}"))?;
    Ok(Some((counts, searcher.num_docs())))
}

fn maybe_boost(q: Box<dyn Query>, boost: f32) -> Box<dyn Query> {
    if (boost - 1.0).abs() < 1e-6 {
        q
    } else {
        Box::new(BoostQuery::new(q, boost))
    }
}

/// The OR query for `terms`, or None when no term yields a token.
/// Dispatches to the v2 fields (`body_exact` + `body_stem` + `meta`) on a v2
/// index, or the single v1 `body` field on legacy indexes.
fn build_query(
    ci: &CachedIndex,
    terms: &[String],
    boosts: Boosts,
) -> Result<Option<BooleanQuery>, String> {
    let mut subqueries: Vec<(Occur, Box<dyn Query>)> = Vec::with_capacity(terms.len() * 3);

    if let Some(exact_field) = ci.body_exact_field {
        // ── v2 multi-field search ──────────────────────────────────
        let exact_boost = boosts.exact;
        let stem_boost = boosts.stem;
        let meta_boost = boosts.meta;

        let mut exact_an = ci
            .index
            .tokenizers()
            .get(TOKENIZER_NAME)
            .ok_or_else(|| "missing exact tokenizer".to_string())?;
        let active_terms: Vec<&String> = terms.iter().collect();

        // 1. body_exact clauses
        if exact_boost > 0.0 {
            let mut seen: HashSet<Vec<String>> = HashSet::with_capacity(active_terms.len());
            for raw in &active_terms {
                let toks = tokenize_with(&mut exact_an, raw);
                if toks.is_empty() || !seen.insert(toks.clone()) {
                    continue;
                }
                if toks.len() == 1 {
                    let term = Term::from_field_text(exact_field, &toks[0]);
                    let q: Box<dyn Query> =
                        Box::new(TermQuery::new(term, IndexRecordOption::WithFreqs));
                    subqueries.push((Occur::Should, maybe_boost(q, exact_boost)));
                } else {
                    let pts: Vec<Term> = toks
                        .iter()
                        .map(|t| Term::from_field_text(exact_field, t))
                        .collect();
                    let q: Box<dyn Query> = Box::new(PhraseQuery::new(pts));
                    subqueries.push((Occur::Should, maybe_boost(q, exact_boost)));
                }
            }
        }

        // 2. body_stem clauses (split on _ + English Porter stem)
        if stem_boost > 0.0 {
            if let Some(stem_field) = ci.body_stem_field {
                let mut stem_an = ci
                    .index
                    .tokenizers()
                    .get(TOKENIZER_SPLIT_PORTER_EN)
                    .ok_or_else(|| "missing stem tokenizer".to_string())?;
                let mut seen: HashSet<String> = HashSet::with_capacity(active_terms.len() * 2);
                for raw in &active_terms {
                    for tok in tokenize_with(&mut stem_an, raw) {
                        if seen.insert(tok.clone()) {
                            let term = Term::from_field_text(stem_field, &tok);
                            let q: Box<dyn Query> =
                                Box::new(TermQuery::new(term, IndexRecordOption::WithFreqs));
                            subqueries.push((Occur::Should, maybe_boost(q, stem_boost)));
                        }
                    }
                }
            }
        }

        // 3. meta clauses (gene_id + source_id path/folder/filename)
        if meta_boost > 0.0 {
            if let Some(meta_field) = ci.meta_field {
                let mut meta_an = ci
                    .index
                    .tokenizers()
                    .get(TOKENIZER_SPLIT_LOWER)
                    .ok_or_else(|| "missing meta tokenizer".to_string())?;
                let mut seen: HashSet<String> = HashSet::with_capacity(active_terms.len() * 2);
                for raw in &active_terms {
                    for tok in tokenize_with(&mut meta_an, raw) {
                        if seen.insert(tok.clone()) {
                            let term = Term::from_field_text(meta_field, &tok);
                            let q: Box<dyn Query> =
                                Box::new(TermQuery::new(term, IndexRecordOption::WithFreqs));
                            subqueries.push((Occur::Should, maybe_boost(q, meta_boost)));
                        }
                    }
                }
            }
        }
    } else if let Some(body_field) = ci.body_field {
        // ── v1 single-field search (backwards-compatible) ──────────
        let mut analyzer = ci
            .index
            .tokenizers()
            .get(&ci.body_tokenizer)
            .ok_or_else(|| format!("missing tokenizer {}", ci.body_tokenizer))?;

        let mut seen_clauses: HashSet<Vec<String>> = HashSet::with_capacity(terms.len());
        for raw in terms {
            let toks = tokenize_with(&mut analyzer, raw);
            if toks.is_empty() || !seen_clauses.insert(toks.clone()) {
                continue;
            }
            if toks.len() == 1 {
                let term = Term::from_field_text(body_field, &toks[0]);
                let q = TermQuery::new(term, IndexRecordOption::WithFreqs);
                subqueries.push((Occur::Should, Box::new(q)));
            } else {
                let phrase_terms: Vec<Term> = toks
                    .iter()
                    .map(|t| Term::from_field_text(body_field, t))
                    .collect();
                subqueries.push((Occur::Should, Box::new(PhraseQuery::new(phrase_terms))));
            }
        }
    }

    if subqueries.is_empty() {
        return Ok(None);
    }
    Ok(Some(BooleanQuery::new(subqueries)))
}

/// Top `limit` hits as `(gene_id, -score)`. `stats` supplies the BM25
/// statistics (document count, term frequencies, field lengths).
fn top_hits(
    searcher: &Searcher,
    query: &BooleanQuery,
    limit: usize,
    gene_id_field: Field,
    stats: &dyn Bm25StatisticsProvider,
) -> Result<Vec<(String, f64)>, String> {
    let top_docs = searcher
        .search_with_statistics_provider(query, &TopDocs::with_limit(limit), stats)
        .map_err(|e| format!("tantivy search: {e}"))?;
    let mut out = Vec::with_capacity(top_docs.len());
    for (score, doc_addr) in top_docs {
        let retrieved: TantivyDocument = searcher
            .doc(doc_addr)
            .map_err(|e| format!("fetch doc: {e}"))?;
        if let Some(gid) = retrieved.get_first(gene_id_field).and_then(|v| v.as_str()) {
            out.push((gid.to_string(), -(score as f64)));
        }
    }
    Ok(out)
}

/// Query the Tantivy BM25 index with OR-joined terms using Block-Max WAND.
pub fn search(
    index_dir: &str,
    terms: &[String],
    limit: usize,
    boosts: Boosts,
) -> Result<Vec<(String, f64)>, String> {
    if terms.is_empty() || limit == 0 {
        return Ok(Vec::new());
    }
    let _gate = SWAP_GATE.read().unwrap_or_else(|e| e.into_inner());
    let ci = open_cached(index_dir)?;
    let Some(query) = build_query(&ci, terms, boosts)? else {
        return Ok(Vec::new());
    };
    let searcher = ci.reader.searcher();
    top_hits(&searcher, &query, limit, ci.gene_id_field, &searcher)
}

/// BM25 statistics of several indexes taken as one.
struct MergedStats<'a>(&'a [Searcher]);

impl Bm25StatisticsProvider for MergedStats<'_> {
    fn total_num_tokens(&self, field: Field) -> tantivy::Result<u64> {
        self.0.iter().map(|s| s.total_num_tokens(field)).sum()
    }
    fn total_num_docs(&self) -> tantivy::Result<u64> {
        self.0.iter().map(|s| s.total_num_docs()).sum()
    }
    fn doc_freq(&self, term: &Term) -> tantivy::Result<u64> {
        self.0
            .iter()
            .map(|s| Bm25StatisticsProvider::doc_freq(s, term))
            .sum()
    }
}

/// `search` on each index in turn, scored with the statistics of all of them,
/// so scores compare across indexes as if they were one. Results are in input
/// order. Fails when the indexes do not share a schema.
pub fn search_shards(
    index_dirs: &[String],
    terms: &[String],
    limit: usize,
    boosts: Boosts,
) -> Result<Vec<Vec<(String, f64)>>, String> {
    if terms.is_empty() || limit == 0 || index_dirs.is_empty() {
        return Ok(vec![Vec::new(); index_dirs.len()]);
    }
    let _gate = SWAP_GATE.read().unwrap_or_else(|e| e.into_inner());
    let cis = index_dirs
        .iter()
        .map(|d| open_cached(d))
        .collect::<Result<Vec<_>, _>>()?;
    if cis
        .iter()
        .any(|c| c.index.schema() != cis[0].index.schema())
    {
        return Err("shard indexes have different schemas".to_string());
    }
    let Some(query) = build_query(&cis[0], terms, boosts)? else {
        return Ok(vec![Vec::new(); index_dirs.len()]);
    };
    let searchers: Vec<Searcher> = cis.iter().map(|c| c.reader.searcher()).collect();
    let stats = MergedStats(&searchers);
    searchers
        .iter()
        .map(|s| top_hits(s, &query, limit, cis[0].gene_id_field, &stats))
        .collect()
}

/// Move the finished index `tmp_dir` to `index_dir`; an existing index goes to
/// `old_dir` (the caller deletes it). Waits for this process's running
/// searches and closes its readers first. On failure the old index is back in
/// place and `tmp_dir` is left for the caller.
pub fn swap_dir(tmp_dir: &str, index_dir: &str, old_dir: &str) -> Result<(), String> {
    let _gate = SWAP_GATE.write().unwrap_or_else(|e| e.into_inner());
    clear_pool(Some(index_dir));
    let had_old = Path::new(index_dir).exists();
    if had_old {
        std::fs::rename(index_dir, old_dir).map_err(|e| format!("move old index aside: {e}"))?;
    }
    if let Err(e) = std::fs::rename(tmp_dir, index_dir) {
        if had_old {
            if let Err(e2) = std::fs::rename(old_dir, index_dir) {
                return Err(format!("install new index: {e}; restore old index: {e2}"));
            }
        }
        return Err(format!("install new index: {e}"));
    }
    Ok(())
}

/// One changed document for `Overlay::apply`.
pub struct OverlayDoc {
    pub gene_id: String,
    pub content: String,
    pub complement: String,
    pub source_id: String,
}

struct OverlayState {
    writer: IndexWriter,
    reader: IndexReader,
    /// Every changed id; base hits with one of these are stale.
    changed: Arc<HashSet<String>>,
    /// How many of them the base index holds (extra base hits to fetch).
    in_base: usize,
}

/// Documents written since the on-disk index was built, in a small in-memory
/// index of the same schema. `search` merges both: changed documents are
/// dropped from the base hits and scored here with the BASE index's BM25
/// statistics, so scores are comparable and unchanged documents keep theirs.
pub struct Overlay {
    index_dir: String,
    state: Mutex<OverlayState>,
}

impl Overlay {
    /// Empty overlay for the index at `index_dir` (keeps no file open).
    pub fn new(index_dir: &str) -> Result<Overlay, String> {
        let _gate = SWAP_GATE.read().unwrap_or_else(|e| e.into_inner());
        let ci = open_cached(index_dir)?;
        let index = Index::create_in_ram(ci.index.schema());
        register_tokenizers(&index);
        let writer = index
            .writer_with_num_threads(1, 15_000_000)
            .map_err(|e| format!("create overlay writer: {e}"))?;
        let reader = index
            .reader_builder()
            .reload_policy(ReloadPolicy::Manual)
            .try_into()
            .map_err(|e| format!("build overlay reader: {e}"))?;
        Ok(Overlay {
            index_dir: index_dir.to_string(),
            state: Mutex::new(OverlayState {
                writer,
                reader,
                changed: Arc::new(HashSet::new()),
                in_base: 0,
            }),
        })
    }

    /// Record `changed` ids and their current rows (`docs`; a changed id
    /// without a row was deleted). Visible to searches on return.
    pub fn apply(&self, changed: &[String], docs: &[OverlayDoc]) -> Result<(), String> {
        let _gate = SWAP_GATE.read().unwrap_or_else(|e| e.into_inner());
        let ci = open_cached(&self.index_dir)?;
        let base = ci.reader.searcher();
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let st = &mut *guard;
        let mut set = (*st.changed).clone();
        let mut in_base = st.in_base;
        for id in changed {
            let term = Term::from_field_text(ci.gene_id_field, id);
            if set.insert(id.clone())
                && base
                    .doc_freq(&term)
                    .map_err(|e| format!("overlay doc_freq: {e}"))?
                    > 0
            {
                in_base += 1;
            }
            st.writer.delete_term(term);
        }
        let (mut body, mut meta) = (String::new(), String::new());
        for d in docs {
            let document = match (
                ci.body_exact_field,
                ci.body_stem_field,
                ci.meta_field,
                ci.body_field,
            ) {
                (Some(exact), Some(stem), Some(meta_field), _) => {
                    v2_text(
                        &d.gene_id,
                        &d.content,
                        &d.complement,
                        &d.source_id,
                        &mut body,
                        &mut meta,
                    );
                    doc!(
                        ci.gene_id_field => d.gene_id.as_str(),
                        exact => body.as_str(),
                        stem => body.as_str(),
                        meta_field => meta.as_str(),
                    )
                }
                (_, _, _, Some(body_field)) => {
                    v1_text(&d.gene_id, &d.content, &d.complement, &mut body);
                    doc!(ci.gene_id_field => d.gene_id.as_str(), body_field => body.as_str())
                }
                _ => return Err("overlay: unsupported index schema".to_string()),
            };
            st.writer
                .add_document(document)
                .map_err(|e| format!("overlay add_document: {e}"))?;
        }
        st.writer
            .commit()
            .map_err(|e| format!("overlay commit: {e}"))?;
        st.reader
            .reload()
            .map_err(|e| format!("overlay reload: {e}"))?;
        st.changed = Arc::new(set);
        st.in_base = in_base;
        Ok(())
    }

    /// Number of changed ids recorded.
    pub fn len(&self) -> usize {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .changed
            .len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Top `limit` of base and overlay together, as `(gene_id, -score)`.
    pub fn search(
        &self,
        terms: &[String],
        limit: usize,
        boosts: Boosts,
    ) -> Result<Vec<(String, f64)>, String> {
        if terms.is_empty() || limit == 0 {
            return Ok(Vec::new());
        }
        let _gate = SWAP_GATE.read().unwrap_or_else(|e| e.into_inner());
        let ci = open_cached(&self.index_dir)?;
        let Some(query) = build_query(&ci, terms, boosts)? else {
            return Ok(Vec::new());
        };
        let (changed, in_base, live) = {
            let st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            (st.changed.clone(), st.in_base, st.reader.searcher())
        };
        let base = ci.reader.searcher();
        let mut hits = top_hits(
            &base,
            &query,
            limit.saturating_add(in_base),
            ci.gene_id_field,
            &base,
        )?;
        hits.retain(|(g, _)| !changed.contains(g));
        hits.extend(top_hits(&live, &query, limit, ci.gene_id_field, &base)?);
        // Stable: on a tie the base document comes first. Lower = better.
        hits.sort_by(|a, b| a.1.total_cmp(&b.1));
        hits.truncate(limit);
        Ok(hits)
    }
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

        let (n, _elapsed) = build_from_sqlite_with_schema(
            db.to_str().unwrap(),
            idx_dir.to_str().unwrap(),
            2,
            64,
            false,
        )
        .unwrap();
        assert_eq!(n, 3);

        let hits_code = search(
            idx_dir.to_str().unwrap(),
            &["is_monotonic_increasing".into()],
            5,
            Boosts::default(),
        )
        .unwrap();
        assert_eq!(hits_code.len(), 1);
        assert_eq!(hits_code[0].0, "g3");
        assert!(hits_code[0].1 < 0.0);

        let hits_comp = search(
            idx_dir.to_str().unwrap(),
            &["facilities".into(), "plants".into()],
            5,
            Boosts::default(),
        )
        .unwrap();
        assert_eq!(hits_comp[0].0, "g2");

        let hits_phrase = search(
            idx_dir.to_str().unwrap(),
            &["us-east-1".into()],
            5,
            Boosts::default(),
        )
        .unwrap();
        assert_eq!(hits_phrase.len(), 1);
        assert_eq!(hits_phrase[0].0, "g1");

        clear_pool(Some(idx_dir.to_str().unwrap()));
        let _ = std::fs::remove_dir_all(&base);
    }

    /// Threads take documents as they come. Which one got a document must not
    /// decide which of two equal hits comes first.
    #[test]
    fn equal_hits_come_in_the_order_of_the_rows() {
        let base = std::env::temp_dir().join(format!("cymatix_bm25_order_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();
        let db = base.join("test.db");
        let mut conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, content TEXT, complement TEXT, source_id TEXT);",
        )
        .unwrap();
        let ids: Vec<String> = (0..3000u32)
            .map(|n| format!("{:08x}", n.wrapping_mul(2_654_435_761)))
            .collect();
        let text = format!("harbour lighthouse {}", "calm water ".repeat(180));
        let tx = conn.transaction().unwrap();
        for id in &ids {
            tx.execute("INSERT INTO genes VALUES (?, ?, '', '')", [id, &text])
                .unwrap();
        }
        tx.commit().unwrap();
        drop(conn);
        for (v2, threads) in [(true, 1), (true, 4), (true, 8), (false, 8)] {
            let dir = base.join("test.db.tantivy");
            let dir = dir.to_str().unwrap();
            let (n, _) =
                build_from_sqlite_with_schema(db.to_str().unwrap(), dir, threads, 64, v2).unwrap();
            assert_eq!(n, ids.len());
            let hits = search(
                dir,
                &["harbour".into(), "lighthouse".into()],
                200,
                Boosts::default(),
            )
            .unwrap();
            let found: Vec<&String> = hits.iter().map(|(id, _)| id).collect();
            assert_eq!(
                found,
                ids[..200].iter().collect::<Vec<_>>(),
                "v2 {v2}, {threads} threads"
            );
            let left: Vec<_> = std::fs::read_dir(dir)
                .unwrap()
                .flatten()
                .filter(|e| e.path().is_dir())
                .collect();
            assert!(left.is_empty(), "{left:?}");
        }
        clear_pool(base.join("test.db.tantivy").to_str());
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn an_empty_store_has_an_empty_index() {
        let base = std::env::temp_dir().join(format!("cymatix_bm25_empty_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();
        let db = base.join("test.db");
        Connection::open(&db)
            .unwrap()
            .execute_batch(
                "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, content TEXT, complement TEXT);",
            )
            .unwrap();
        let dir = base.join("test.db.tantivy");
        let dir = dir.to_str().unwrap();
        let (n, _) = build_from_sqlite_with_schema(db.to_str().unwrap(), dir, 4, 64, true).unwrap();
        assert_eq!(n, 0);
        assert!(search(dir, &["anything".into()], 5, Boosts::default())
            .unwrap()
            .is_empty());
        clear_pool(Some(dir));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn build_and_search_v2_multifield_sidecar() {
        let base = std::env::temp_dir().join(format!("cymatix_bm25_v2_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();
        let db = base.join("test.db");
        let idx_dir = base.join("test.db.tantivy");

        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, content TEXT, complement TEXT, source_id TEXT); \
             INSERT INTO genes VALUES \
               ('g1', 'Capital expenditure totaled 42 million dollars.', '', 'filings/3M_2018_10K/page_04.txt'), \
               ('g2', 'Capital expenditure totaled 19 million dollars.', '', 'filings/ACME_2020_10K/page_02.txt'), \
               ('g3', 'Helper validates monotonic sorting order.', '', 'pandas/core/indexes/base.py');",
        )
        .unwrap();
        drop(conn);

        let (n, _elapsed) = build_from_sqlite_with_schema(
            db.to_str().unwrap(),
            idx_dir.to_str().unwrap(),
            2,
            64,
            true,
        )
        .unwrap();
        assert_eq!(n, 3);

        // Meta field routes 3M + 2018 directly to g1 even though content lacks '3M' or '2018'.
        let hits = search(
            idx_dir.to_str().unwrap(),
            &[
                "3m".into(),
                "2018".into(),
                "capital".into(),
                "expenditure".into(),
            ],
            5,
            Boosts::default(),
        )
        .unwrap();
        assert_eq!(hits[0].0, "g1");

        // Stemmed field matches 'validating' -> 'validates' in g3.
        let hits_stem = search(
            idx_dir.to_str().unwrap(),
            &["validating".into(), "sorted".into()],
            5,
            Boosts::default(),
        )
        .unwrap();
        assert_eq!(hits_stem[0].0, "g3");

        clear_pool(Some(idx_dir.to_str().unwrap()));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn overlay_masks_changed_docs_and_scores_on_the_base_scale() {
        let base = std::env::temp_dir().join(format!("cymatix_bm25_ov_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();
        let db = base.join("test.db");
        let idx = base.join("test.db.tantivy");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE genes (gene_id TEXT PRIMARY KEY, content TEXT, complement TEXT, source_id TEXT); \
             INSERT INTO genes VALUES ('g1','turbine blade report','',''), ('g2','turbine memo','',''), \
             ('g3','office plants','','');",
        )
        .unwrap();
        drop(conn);
        let (d, i) = (db.to_str().unwrap(), idx.to_str().unwrap());
        build_from_sqlite_with_schema(d, i, 1, 64, true).unwrap();
        let q = vec!["turbine".to_string()];
        let before = search(i, &q, 10, Boosts::default()).unwrap();

        let od = |g: &str, c: &str| OverlayDoc {
            gene_id: g.into(),
            content: c.into(),
            complement: String::new(),
            source_id: String::new(),
        };
        let ov = Overlay::new(i).unwrap();
        assert!(ov.is_empty());
        assert_eq!(ov.search(&q, 10, Boosts::default()).unwrap(), before);

        // g4 has g2's text: same score as g2. g1 loses the term.
        ov.apply(
            &["g4".into(), "g1".into()],
            &[od("g4", "turbine memo"), od("g1", "marmalade")],
        )
        .unwrap();
        let hits = ov.search(&q, 10, Boosts::default()).unwrap();
        assert_eq!(
            hits.iter().map(|h| h.0.as_str()).collect::<Vec<_>>(),
            ["g2", "g4"]
        );
        assert_eq!(hits[0].1, hits[1].1);

        // Re-applied as deleted: gone, and a limit of 1 is still filled.
        ov.apply(&["g4".into(), "g1".into()], &[]).unwrap();
        assert_eq!(ov.search(&q, 1, Boosts::default()).unwrap()[0].0, "g2");
        assert_eq!(ov.len(), 2);

        // The overlay holds no file open: the directory can be swapped.
        let (tmp, old) = (format!("{i}.tmp"), format!("{i}.old"));
        build_from_sqlite_with_schema(d, &tmp, 1, 64, true).unwrap();
        swap_dir(&tmp, i, &old).unwrap();
        assert_eq!(search(i, &q, 10, Boosts::default()).unwrap(), before);
        clear_pool(Some(i));
        let _ = std::fs::remove_dir_all(&base);
    }
}
