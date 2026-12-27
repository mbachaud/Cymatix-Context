//! The searches that fill the candidate pool, in Python's order: filename,
//! exact tags, tag prefixes, full text, rare tags (`query_docs`, tiers 0.5
//! to 3.5).
//!
//! Every tier adds to the pool's scores and hands its own ranked list to the
//! fuser. Documents keep the place in which they were first found.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use indexmap::{IndexMap, IndexSet};
use rusqlite::types::{Value as Sql, ValueRef};
use rusqlite::{params_from_iter, OptionalExtension};
use rustc_hash::FxBuildHasher;

use crate::config::Config;
use crate::dump::StageDump;
use crate::kernels::tagidx::TagIdx;
use crate::kernels::tags;
use crate::kernels::tier::{union_len_tiers, LazyRrf, Tier};
use crate::metrics::{self, timed};
use crate::pytext;
use crate::sidecars::{self, TagIndex, TextIndex};
use crate::signals;
use crate::store::{placeholders, Reader, StoreError};
use crate::SQLITE_VARIABLE_LIMIT;

pub type Pairs = Vec<(String, f64)>;
/// What each tier gave each document.
pub type Contributions = IndexMap<String, IndexMap<&'static str, f64>>;

/// A title is scored over at least this many hits.
const TITLE_FETCH_DEPTH: usize = 3000;
/// SQLite joins at most this many `SELECT`s with `UNION ALL`.
const COMPOUND_SELECT_LIMIT: usize = 500;

/// What one request searches for.
#[derive(Clone)]
pub struct QueryTerms {
    /// Lower-case tags with their synonyms: domains, then entities.
    pub tags: Vec<String>,
    /// Full-text terms.
    pub text: Vec<String>,
    /// Those of the full-text terms that stand in the query's title.
    pub title: Vec<String>,
    pub max_genes: usize,
    pub links: Links,
    /// Leaves out file names and tags, unless the text finds nothing.
    pub text_only: bool,
}

impl QueryTerms {
    /// `query` is `None` for `/context/packet`, which passes only keywords.
    pub fn new(
        query: Option<&str>,
        domains: &[String],
        entities: &[String],
        max_genes: usize,
        config: &Config,
    ) -> Self {
        let mut tags = signals::expand_terms(domains, &config.synonym_map);
        tags.extend(signals::expand_terms(entities, &config.synonym_map));
        let text = signals::fts_terms(query, &tags);
        let title = match query {
            Some(query) if config.retrieval.query_title_weight > 0.0 => {
                signals::title_terms(query, &text, config.retrieval.query_title_min_terms)
            }
            _ => Vec::new(),
        };
        Self {
            tags,
            text,
            title,
            max_genes,
            links: Links::default(),
            text_only: false,
        }
    }
}

/// How far used-together links count for the documents they lead to.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Links {
    None,
    /// Between two candidates.
    #[default]
    Direct,
    /// Also a few steps on, to documents no search found.
    Far,
}

/// Whose documents a request may see (`_party_filter_scope`).
#[derive(Debug, Clone, PartialEq)]
pub struct PartyScope {
    /// The asking party, if it owns or could be shut out of any document.
    pub party: Option<String>,
    /// Another party owns documents, which must not be found.
    pub filters: bool,
}

impl PartyScope {
    /// For a query whose `genes` table is called `g`.
    pub(crate) fn clause(&self) -> &'static str {
        if self.filters {
            " AND (g.gene_id IN (SELECT gene_id FROM gene_attribution WHERE party_id = ?) \
             OR g.gene_id NOT IN (SELECT gene_id FROM gene_attribution))"
        } else {
            ""
        }
    }

    pub(crate) fn params(&self) -> impl Iterator<Item = Sql> + '_ {
        let party = self.party.iter().filter(|_| self.filters);
        party.map(|p| Sql::Text(p.clone()))
    }
}

pub fn party_scope(reader: &Reader<'_>, party: Option<&str>) -> Result<PartyScope, StoreError> {
    let nobody = PartyScope {
        party: None,
        filters: false,
    };
    let Some(party) = party else {
        return Ok(nobody);
    };
    if !reader.features().has_table("gene_attribution") {
        return Ok(nobody);
    }
    let any = |comparison: &str| -> rusqlite::Result<bool> {
        let sql = format!("SELECT 1 FROM gene_attribution WHERE party_id {comparison} ? LIMIT 1");
        let found = reader
            .connection()
            .prepare_cached(&sql)?
            .query_row([party], |_| Ok(()))
            .optional()?;
        Ok(found.is_some())
    };
    let filters = any("<")? || any(">")?;
    let known = filters || any("=")?;
    Ok(PartyScope {
        party: known.then(|| party.to_string()),
        filters,
    })
}

/// The candidates and everything the tiers said about them.
pub struct Pool {
    pub scores: IndexMap<String, f64>,
    pub contrib: Contributions,
    fuser: LazyRrf,
    /// The best full-text hits as `(id, -score)`: the shortlist. `None` when
    /// it is switched off or full text could not be searched.
    pub shortlist: Option<Pairs>,
    /// The full-text scores of the best hits, without a cap.
    pub text_scores: HashMap<String, f64>,
    /// Set for a large pool: the tag tiers, of which `scores` and `contrib`
    /// hold only documents that can still be ranked.
    uncopied: Option<TagTiers>,
}

/// What the tag searches found. From the tag index these are document
/// numbers, and only become text for the documents somebody asks about.
#[derive(Clone)]
struct TagTiers {
    exact: Tier,
    prefix: Tier,
    /// Rare tags.
    rare: Tier,
    /// How many documents the first two found together.
    count: usize,
}

impl TagTiers {
    fn new((exact, rare): (Tier, Tier), prefix: Tier) -> Self {
        let count = union_len_tiers(&[exact.clone(), prefix.clone()]);
        Self {
            exact,
            prefix,
            rare,
            count,
        }
    }
}

impl Pool {
    pub fn empty(config: &Config) -> Self {
        Self {
            scores: IndexMap::new(),
            contrib: IndexMap::new(),
            fuser: LazyRrf::new(config.retrieval.rrf_k.max(0) as usize, 0, 0.0),
            shortlist: None,
            text_scores: HashMap::new(),
            uncopied: None,
        }
    }

    pub(crate) fn add(&mut self, tier: &'static str, id: &str, score: f64) {
        *self.scores.entry(id.to_string()).or_insert(0.0) += score;
        self.note(tier, id, score);
    }

    fn note(&mut self, tier: &'static str, id: &str, score: f64) {
        let tiers = self.contrib.entry(id.to_string()).or_default();
        tiers.insert(tier, score);
    }

    /// The only documents that can be ranked, or `None` for all of them.
    pub fn shortlisted(&self, terms: &QueryTerms) -> Option<HashSet<String>> {
        if !terms.tags.iter().any(|t| pytext::char_len(t) > 2) {
            return None;
        }
        // An empty shortlist does not empty the answer: the tags still count.
        let hits = self.shortlist.as_ref().filter(|hits| !hits.is_empty())?;
        Some(hits.iter().map(|(id, _)| id.clone()).collect())
    }

    /// Hands a tier's ranked list to the fuser, and to the dump.
    pub(crate) fn fuse(
        &mut self,
        tier: &str,
        pairs: Pairs,
        weight: f64,
        dump: Option<&mut StageDump>,
    ) -> Result<(), StoreError> {
        self.fuse_tier(tier, &Tier::Str(Arc::new(pairs)), weight, dump)
    }

    fn fuse_tier(
        &mut self,
        name: &str,
        tier: &Tier,
        weight: f64,
        dump: Option<&mut StageDump>,
    ) -> Result<(), StoreError> {
        let stage = format!("tier.{name}");
        if let Some(dump) = dump.filter(|dump| dump.wants(&stage)) {
            let pairs = tier.to_pairs();
            dump.put_scores(&stage, pairs.iter().map(|(id, s)| (id.as_str(), *s)));
        }
        Ok(self.fuser.add(tier.clone(), weight)?)
    }

    /// The fused scores of these documents.
    pub fn fused(&self, ids: &[String]) -> Result<Pairs, StoreError> {
        // Ranking a few among many needs no sorting; ranking all of them does.
        const FEW: usize = 1000;
        Ok(if ids.len() <= FEW {
            self.fuser.scores_for_ids(ids)
        } else {
            self.fuser.to_eager()?.scores_for_ids(ids)
        })
    }

    /// Whether a tier found this document.
    /// Forgets what the reader may not show.
    pub fn keep_visible(&mut self, reader: &Reader<'_>) -> Result<(), StoreError> {
        let ids: Vec<String> = match reader.is_limited() {
            true => self
                .scores
                .keys()
                .chain(self.contrib.keys())
                .cloned()
                .collect(),
            false => return Ok(()),
        };
        if let Some(visible) = reader.visible(&ids)? {
            self.scores.retain(|id, _| visible.contains(id));
            self.contrib.retain(|id, _| visible.contains(id));
        }
        Ok(())
    }

    pub fn contains(&self, id: &str) -> bool {
        self.scores.contains_key(id) || self.contrib.contains_key(id)
    }

    /// Notes what the tag tiers gave these documents, if that was not copied.
    pub fn copy_contributions(&mut self, ids: &[String]) {
        let Some(tags) = self.uncopied.clone() else {
            return;
        };
        let missing: Vec<String> = ids
            .iter()
            .filter(|id| !self.contains(id))
            .cloned()
            .collect();
        for (name, tier) in [
            ("tag_exact", &tags.exact),
            ("tag_prefix", &tags.prefix),
            ("lex_anchor", &tags.rare),
        ] {
            for (id, score) in pairs_of(tier, Some(&missing)).iter() {
                self.note(name, id, *score);
            }
        }
    }

    /// How many documents the searches found, copied here or not.
    pub fn size(&self) -> usize {
        let Some(tags) = &self.uncopied else {
            return self.scores.len();
        };
        let here: Vec<String> = self.scores.keys().cloned().collect();
        let tagged = tags.exact.lookup(&here).into_iter();
        let tagged = tagged.zip(tags.prefix.lookup(&here));
        tags.count + tagged.filter(|(a, b)| a.is_none() && b.is_none()).count()
    }

    /// Whether there are too many documents to look for links between them.
    fn is_large(&self) -> bool {
        self.uncopied.is_some() || 2 * self.scores.len() > SQLITE_VARIABLE_LIMIT
    }
}

/// The pairs of a tier in its own order: all, or only those of these ids.
fn pairs_of(tier: &Tier, only: Option<&[String]>) -> Arc<Pairs> {
    let Some(ids) = only else {
        return tier.to_pairs();
    };
    let found = ids.iter().zip(tier.lookup(ids));
    let mut found: Vec<_> = found
        .filter_map(|(id, hit)| hit.map(|(at, score)| (at, id, score)))
        .collect();
    found.sort_unstable_by_key(|(at, ..)| *at);
    found.dedup_by_key(|(at, ..)| *at);
    let pairs = found.into_iter().map(|(_, id, score)| (id.clone(), score));
    Arc::new(pairs.collect())
}

/// The documents that anything after the tiers can ask about, when that is
/// not all of them: copying the others would only cost time (Python's
/// "compact mode").
fn worth_copying(
    pool: &Pool,
    tags: &TagTiers,
    text: Option<&TextHits>,
    terms: &QueryTerms,
    party: &PartyScope,
    corpus: usize,
    dump: Option<&StageDump>,
) -> Option<Vec<String>> {
    let whole = ["tier.tag_exact", "tier.tag_prefix", "tier.lex_anchor"];
    // Following links starts from the whole pool.
    if terms.links == Links::Far
        || party.party.is_some()
        // Those who watch want to see what each search gave.
        || metrics::is_on()
        || dump.is_some_and(|d| whole.iter().any(|stage| d.wants(stage)))
    {
        return None;
    }
    // Only a shortlist that is really used limits who can be ranked.
    pool.shortlisted(terms)?;
    let hits = text?.hits.iter().chain(&pool.shortlist).flatten();
    let ids: IndexSet<&String> = pool.scores.keys().chain(hits.map(|(id, _)| id)).collect();
    // The links of a small pool are looked up, and that needs all of it.
    let is_large = 2 * tags.count > SQLITE_VARIABLE_LIMIT && tags.count + ids.len() <= corpus;
    is_large.then(|| ids.into_iter().cloned().collect())
}

/// Runs the tiers. `None`: nothing matched.
pub fn run_tiers(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
    party: &PartyScope,
    dump: Option<&mut StageDump>,
) -> Result<Option<Pool>, StoreError> {
    run_tiers_with(reader, terms, config, party, None, dump)
}

/// Waits for hits another thread looks up in the full-text index.
pub(crate) type Pending<'a> = Box<dyn FnOnce() -> Result<Pairs, String> + 'a>;

/// The same when the full-text index is being searched already.
pub(crate) fn run_tiers_with(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
    party: &PartyScope,
    pending: Option<Pending<'_>>,
    mut dump: Option<&mut StageDump>,
) -> Result<Option<Pool>, StoreError> {
    let r = &config.retrieval;
    let mut pool = Pool::empty(config);
    let has_text = reader.features().has_table("genes_fts") && !terms.text.is_empty();
    let text_only = terms.text_only && has_text;

    if r.filename_anchor_enabled && !text_only {
        let weight = r.filename_anchor_weight;
        let hits = filename_hits(reader, &terms.tags, party)?;
        // A document can match by more than one name.
        let mut found: IndexMap<String, f64> = IndexMap::new();
        for id in hits {
            *found.entry(id).or_insert(0.0) += weight;
        }
        for (id, score) in &found {
            pool.add("filename_anchor", id, *score);
        }
        let pairs = found.into_iter().collect();
        pool.fuse("filename_anchor", pairs, weight, dump.as_deref_mut())?;
    }

    let corpus = reader.corpus_size()?.max(100) as usize;
    // Exact, prefix and rare tags are looked up together.
    let mut tags = TagTiers::new((named(Vec::new()), named(Vec::new())), named(Vec::new()));
    if !text_only {
        tags = timed("tag_exact", || {
            tag_tiers(reader, terms, config, party, corpus)
        })?;
    }
    let mut text = None;
    if has_text {
        // Text that is not a valid full-text query leaves this tier out.
        match timed("fts5", || full_text(reader, terms, config, party, pending)) {
            Ok(found) => {
                pool.shortlist = found.shortlist.clone();
                text = Some(found);
            }
            Err(e) => log::warn!("full-text search failed: {e}"),
        }
    }
    let only = match reader.is_limited() {
        // What must not be seen is taken out of the whole pool.
        true => None,
        false => worth_copying(
            &pool,
            &tags,
            text.as_ref(),
            terms,
            party,
            corpus,
            dump.as_deref(),
        ),
    };
    let only = only.as_deref();

    for (id, score) in pairs_of(&tags.exact, only).iter() {
        // Python assigns here: a filename score so far is replaced.
        pool.scores.insert(id.clone(), *score);
        pool.note("tag_exact", id, *score);
    }
    let weight = r.tag_exact_weight;
    pool.fuse_tier("tag_exact", &tags.exact, weight, dump.as_deref_mut())?;
    for (id, score) in pairs_of(&tags.prefix, only).iter() {
        pool.add("tag_prefix", id, *score);
    }
    let weight = r.tag_prefix_weight;
    pool.fuse_tier("tag_prefix", &tags.prefix, weight, dump.as_deref_mut())?;
    if let Some(hits) = text.and_then(|text| text.hits) {
        let cap = 2.0 * r.fts5_weight;
        for (id, score) in &hits {
            pool.add("fts5", id, score.min(cap));
        }
        pool.text_scores = hits.iter().cloned().collect();
        // Ranked by the uncapped score.
        pool.fuse("fts5", hits, r.fts5_weight, dump.as_deref_mut())?;
    }
    if pool.scores.is_empty() {
        if text_only {
            let terms = QueryTerms {
                text_only: false,
                ..terms.clone()
            };
            return run_tiers(reader, &terms, config, party, dump);
        }
        return Ok(None);
    }
    for (id, score) in pairs_of(&tags.rare, only).iter() {
        pool.add("lex_anchor", id, *score);
    }
    pool.fuse_tier("lex_anchor", &tags.rare, r.lex_anchor_weight, dump)?;
    pool.uncopied = only.is_some().then_some(tags);
    Ok(Some(pool))
}

// -- Links between candidates -----------------------------------------------

/// Candidates linked to each other lift each other, up to three links each.
/// Skipped for a pool that needs more values than one statement may bind.
pub fn harmonic_tier(
    reader: &Reader<'_>,
    pool: &mut Pool,
    config: &Config,
    dump: Option<&mut StageDump>,
) -> Result<(), StoreError> {
    if pool.is_large() {
        return Ok(());
    }
    let weight = config.retrieval.harmonic_weight;
    let mut lifted: IndexMap<String, f64> = IndexMap::new();
    // Python creates the table when it opens a store without one.
    if reader.features().has_table("harmonic_links") {
        let sql = format!(
            "SELECT gene_id_a, gene_id_b FROM harmonic_links WHERE gene_id_a IN ({}) {} \
             ORDER BY gene_id_a, gene_id_b",
            placeholders(pool.scores.len()),
            reader.which_links()
        );
        let mut statement = reader.connection().prepare(&sql)?;
        let mut rows = statement.query(params_from_iter(pool.scores.keys()))?;
        while let Some(row) = rows.next()? {
            let (a, b): (String, String) = (row.get(0)?, row.get(1)?);
            if pool.scores.contains_key(&b) {
                for id in [a, b] {
                    let bonus = lifted.entry(id).or_insert(0.0);
                    *bonus = (*bonus + weight).min(3.0 * weight);
                }
            }
        }
    }
    for (id, bonus) in &lifted {
        pool.add("harmonic", id, *bonus);
    }
    pool.fuse("harmonic", lifted.into_iter().collect(), weight, dump)
}

// -- Filenames --------------------------------------------------------------

/// Documents whose file name is one of the terms, once per name.
fn filename_hits(
    reader: &Reader<'_>,
    terms: &[String],
    party: &PartyScope,
) -> Result<Vec<String>, StoreError> {
    let names: IndexSet<String> = terms
        .iter()
        .filter(|t| pytext::char_len(t) >= 2)
        .map(|t| pytext::lower(t))
        .collect();
    let names: Vec<_> = names.into_iter().take(64).collect();
    if names.is_empty() || !reader.features().has_table("filename_index") {
        return Ok(Vec::new());
    }
    let sql = format!(
        "SELECT fi.gene_id FROM filename_index fi JOIN genes g ON fi.gene_id = g.gene_id \
         WHERE fi.filename_stem IN ({}) AND g.chromatin < 2 {}",
        placeholders(names.len()),
        party.clause()
    );
    let params = names.into_iter().map(Sql::Text).chain(party.params());
    let mut statement = reader.connection().prepare(&sql)?;
    let rows = statement.query_map(params_from_iter(params), |r| r.get(0))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

// -- Tags -------------------------------------------------------------------

/// Searches the tags the fastest way the store allows; all give the same.
fn tag_tiers(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
    party: &PartyScope,
    corpus: usize,
) -> Result<TagTiers, StoreError> {
    // Neither shortcut knows about parties.
    if !party.filters {
        let index = sidecars::tag_index(reader, config)?;
        if index.is_none() && terms.tags.iter().all(|t| *t == pytext::lower(t)) {
            if let Some(excluded) = sidecars::unchecked(reader)? {
                return scan_tags(reader, terms, config, &excluded, corpus);
            }
        }
        if let Some(index) = &index {
            return Ok(TagTiers::new(
                exact_tags(reader, terms, config, party, Some(index), corpus)?,
                prefix_tags(reader, terms, config, party, Some(index))?,
            ));
        }
    }
    Ok(TagTiers::new(
        exact_tags(reader, terms, config, party, None, corpus)?,
        prefix_tags(reader, terms, config, party, None)?,
    ))
}

/// Both tag searches in one pass over the tags that start with a term: the
/// term itself is the first of them. Only for a store whose tags all belong
/// to documents that may be found, but for the `excluded`.
fn scan_tags(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
    excluded: &[String],
    corpus: usize,
) -> Result<TagTiers, StoreError> {
    let r = &config.retrieval;
    let mut unique: Vec<&str> = terms.tags.iter().map(String::as_str).collect();
    unique.sort_unstable();
    unique.dedup();
    let asked: Vec<usize> = terms
        .tags
        .iter()
        .map(|t| unique.binary_search(&t.as_str()).expect("made from these"))
        .collect();
    // A term asked for twice counts twice, as in SQL.
    let mut times = vec![0u32; unique.len()];
    asked.iter().for_each(|term| times[*term] += 1);

    // Documents get numbers as they are met, and then by the order of their ids.
    let mut met: IndexSet<String, FxBuildHasher> = IndexSet::default();
    let mut matches: Vec<u32> = Vec::new();
    let mut postings: Vec<Vec<u32>> = vec![Vec::new(); unique.len()];
    let mut statement = reader.connection().prepare_cached(
        "SELECT tag_value, gene_id FROM promoter_index WHERE tag_value >= ? AND tag_value < ?",
    )?;
    for (term, tag) in unique.iter().enumerate() {
        let (low, high) = prefix_range(tag);
        let mut rows = statement.query([low, high])?;
        while let Some(row) = rows.next()? {
            let ValueRef::Text(id) = row.get_ref(1)? else {
                continue;
            };
            let id = std::str::from_utf8(id).map_err(rusqlite::Error::Utf8Error)?;
            let number = met.get_index_of(id).unwrap_or_else(|| {
                matches.push(0);
                met.insert_full(id.to_string()).0
            });
            matches[number] += times[term];
            if row.get_ref(0)? == ValueRef::Text(tag.as_bytes()) {
                postings[term].push(number as u32);
            }
        }
    }

    let mut ids: Vec<(String, u32)> = met.into_iter().zip(0..).collect();
    ids.sort_unstable();
    let mut place = vec![0u32; ids.len()];
    let mut in_order = Vec::with_capacity(ids.len());
    for (at, (_, number)) in ids.iter().enumerate() {
        place[*number as usize] = at as u32;
        in_order.push(matches[*number as usize]);
    }
    let ids: Vec<String> = ids.into_iter().map(|(id, _)| id).collect();
    let mut valid = vec![true; ids.len()];
    for id in excluded {
        if let Ok(at) = ids.binary_search(id) {
            valid[at] = false;
        }
    }
    let mut common = Vec::with_capacity(unique.len());
    for documents in &mut postings {
        documents.iter_mut().for_each(|d| *d = place[*d as usize]);
        documents.sort_unstable();
        common.push(documents.chunk_by(|a, b| a == b).count());
    }
    let numbers: Vec<u32> = (0..ids.len() as u32).collect();
    let (exact, rare) = tags::score_exact_and_lex(
        &valid,
        &numbers,
        &postings,
        &common,
        &asked,
        unique.len(),
        ids.len(),
        0,
        r.tag_exact_weight,
        r.lex_anchor_weight,
        corpus,
        false,
        0.0,
    );
    let prefix = numbers
        .iter()
        .zip(in_order)
        .filter(|(n, _)| valid[**n as usize]);
    let prefix: Vec<(u32, f64)> = prefix
        .map(|(n, count)| (*n, f64::from(count) * r.tag_prefix_weight))
        .collect();

    let ids = Arc::new(ids);
    let tier = |pairs| Tier::Pos {
        ids: ids.clone(),
        pairs: Arc::new(pairs),
    };
    Ok(TagTiers {
        // Whatever has the term itself also has a tag that starts with it.
        count: prefix.len(),
        exact: tier(exact),
        prefix: tier(prefix),
        rare: tier(rare),
    })
}

/// The exact-tag tier, and the rare-tag boosts that come from the same rows.
fn exact_tags(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
    party: &PartyScope,
    index: Option<&TagIndex>,
    corpus: usize,
) -> Result<(Tier, Tier), StoreError> {
    let r = &config.retrieval;
    if let Some(TagIndex { index, excluded }) = index {
        let (exact, rare) = index.exact_and_lex_ord(
            &terms.tags,
            r.tag_exact_weight,
            r.lex_anchor_weight,
            corpus,
            false,
            0.0,
            excluded,
        );
        return Ok((numbered(index, exact), numbered(index, rare)));
    }

    let mut unique: Vec<&str> = terms.tags.iter().map(String::as_str).collect();
    unique.sort_unstable();
    unique.dedup();
    if unique.is_empty() {
        return Ok((named(Vec::new()), named(Vec::new())));
    }
    let conn = reader.connection();
    let marks = placeholders(unique.len());
    let position: HashMap<&str, usize> = unique.iter().copied().zip(0..).collect();

    // Every document with one of the tags, whether or not it may be found:
    // how common a tag is counts all of them.
    let mut tagged: Vec<(usize, String)> = Vec::new();
    {
        let sql =
            format!("SELECT tag_value, gene_id FROM promoter_index WHERE tag_value IN ({marks})");
        let mut statement = conn.prepare(&sql)?;
        let mut rows = statement.query(params_from_iter(&unique))?;
        while let Some(row) = rows.next()? {
            let tag = row.get_ref(0)?.as_str().map_err(rusqlite::Error::from)?;
            if let (Some(tag), Some(id)) = (position.get(tag), row.get(1)?) {
                tagged.push((*tag, id));
            }
        }
    }
    let findable: HashSet<String> = {
        let sql = format!(
            "SELECT g.gene_id FROM (SELECT DISTINCT gene_id FROM promoter_index \
             WHERE tag_value IN ({marks})) v CROSS JOIN genes g ON g.gene_id = v.gene_id \
             WHERE g.chromatin < 2 {}",
            party.clause()
        );
        let tags = unique.iter().map(|t| Sql::Text(t.to_string()));
        let mut statement = conn.prepare(&sql)?;
        let rows =
            statement.query_map(params_from_iter(tags.chain(party.params())), |r| r.get(0))?;
        rows.collect::<rusqlite::Result<_>>()?
    };

    let mut ids: Vec<String> = tagged.iter().map(|(_, id)| id.clone()).collect();
    ids.sort_unstable();
    ids.dedup();
    let mut postings: Vec<Vec<u32>> = vec![Vec::new(); unique.len()];
    for (tag, id) in &tagged {
        let at = ids.binary_search(id).expect("collected above");
        postings[*tag].push(at as u32);
    }
    let common: Vec<usize> = postings
        .iter_mut()
        .map(|documents| {
            documents.sort_unstable();
            documents.chunk_by(|a, b| a == b).count()
        })
        .collect();
    let valid: Vec<bool> = ids.iter().map(|id| findable.contains(id)).collect();
    let asked: Vec<usize> = terms.tags.iter().map(|t| position[t.as_str()]).collect();
    let (exact, rare) = tags::score_exact_and_lex(
        &valid,
        &ids,
        &postings,
        &common,
        &asked,
        unique.len(),
        ids.len(),
        0,
        r.tag_exact_weight,
        r.lex_anchor_weight,
        corpus,
        false,
        0.0,
    );
    Ok((named(exact), named(rare)))
}

/// Tags that start with a term: how many a document has, times the weight.
fn prefix_tags(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
    party: &PartyScope,
    index: Option<&TagIndex>,
) -> Result<Tier, StoreError> {
    let weight = config.retrieval.tag_prefix_weight;
    let ranges: Vec<(String, String)> = terms.tags.iter().map(|t| prefix_range(t)).collect();
    if let Some(TagIndex { index, excluded }) = index {
        return Ok(numbered(index, index.prefix_ord(&ranges, weight, excluded)));
    }
    if ranges.is_empty() {
        return Ok(named(Vec::new()));
    }
    // One index range per term, never LIKE. A document counts once for every
    // term and tag that match.
    let one =
        "SELECT gene_id, tag_value FROM promoter_index WHERE tag_value >= ? AND tag_value < ?";
    let mut branches = vec![one.to_string(); ranges.len()];
    while branches.len() > COMPOUND_SELECT_LIMIT {
        branches = branches
            .chunks(COMPOUND_SELECT_LIMIT)
            .map(|part| {
                format!(
                    "SELECT gene_id, tag_value FROM ({})",
                    part.join(" UNION ALL ")
                )
            })
            .collect();
    }
    let sql = format!(
        "SELECT g.gene_id, p.match_count FROM (SELECT gene_id, COUNT(tag_value) AS match_count \
         FROM ({}) GROUP BY gene_id) p CROSS JOIN genes g ON g.gene_id = p.gene_id \
         WHERE g.chromatin < 2 {}",
        branches.join(" UNION ALL "),
        party.clause()
    );
    let bounds = ranges.into_iter().flat_map(|(low, high)| [low, high]);
    let params: Vec<Sql> = bounds.map(Sql::Text).chain(party.params()).collect();
    let found = tags::run_prefix(reader.connection(), &sql, &params, weight)?;
    Ok(named(found))
}

fn named(pairs: Pairs) -> Tier {
    Tier::Str(Arc::new(pairs))
}

fn numbered(index: &Arc<TagIdx>, pairs: Vec<(u32, f64)>) -> Tier {
    Tier::Ord {
        idx: index.clone(),
        pairs: Arc::new(pairs),
    }
}

/// The tags from `term` up to, not including, the first that does not start
/// with it: `term` with its last character raised by one.
fn prefix_range(term: &str) -> (String, String) {
    let low = pytext::lower(term);
    let Some(last) = low.chars().next_back() else {
        return (low, "\u{ffff}".into());
    };
    // There is no character between U+D7FF and U+E000.
    let next = match last {
        '\u{d7ff}' => '\u{e000}',
        last => char::from_u32(last as u32 + 1).unwrap_or(char::MAX),
    };
    let high = format!("{}{next}", &low[..low.len() - last.len_utf8()]);
    (low, high)
}

// -- Full text --------------------------------------------------------------

struct TextHits {
    /// Positive scores, best first. `None` when nothing matched at all.
    hits: Option<Pairs>,
    shortlist: Option<Pairs>,
}

/// How many hits count for the text tier itself.
fn text_depth(terms: &QueryTerms, config: &Config) -> usize {
    let depth = match config.retrieval.fts5_candidate_depth {
        0 => terms.max_genes * 4,
        set => set.max(0) as usize,
    };
    // Tags would bring in the rest of the shortlist.
    let shortlist = shortlist_size(config).filter(|_| terms.text_only);
    depth.max(shortlist.unwrap_or(0))
}

fn shortlist_size(config: &Config) -> Option<usize> {
    let r = &config.retrieval;
    (r.bm25_shortlist_enabled && r.bm25_shortlist_size > 0)
        .then_some(r.bm25_shortlist_size as usize)
}

/// The index to search for these terms, or `None` for SQLite.
pub(crate) fn index_for(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
) -> Result<Option<TextIndex>, StoreError> {
    let r = &config.retrieval;
    // Opt-in: very long queries read SQLite even when the index is there.
    let is_long =
        r.long_query_fts5_min_terms > 0 && terms.text.len() as i64 >= r.long_query_fts5_min_terms;
    if terms.text.is_empty() || (r.long_query_fts5_fallback && is_long) {
        return Ok(None);
    }
    sidecars::text_index(reader, config)
}

/// What the tiers need from the index. Reads no database, so it can run
/// beside them.
pub(crate) fn hits_for(
    index: &TextIndex,
    terms: &QueryTerms,
    config: &Config,
) -> Result<Pairs, String> {
    let fetch = text_depth(terms, config).max(shortlist_size(config).unwrap_or(0));
    indexed_hits(index, terms, config, fetch)
}

fn full_text(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
    party: &PartyScope,
    pending: Option<Pending<'_>>,
) -> Result<TextHits, StoreError> {
    let depth = text_depth(terms, config);
    let shortlist = shortlist_size(config);
    let fetch = depth.max(shortlist.unwrap_or(0));

    let hits = match pending {
        Some(wait) => Some(wait()),
        None => index_for(reader, terms, config)?
            .map(|index| indexed_hits(&index, terms, config, fetch)),
    };
    let mut found = None;
    match hits {
        Some(Ok(hits)) => found = Some(hits),
        Some(Err(e)) => log::warn!("full-text index failed, searching with SQLite: {e}"),
        None => {}
    }
    let all = match found {
        Some(hits) => hits,
        None => sqlite_hits(reader, terms, config, fetch)?,
    };

    let shortlist = shortlist.map(|size| all.iter().take(size).cloned().collect());
    let first = &all[..all.len().min(depth)];
    if first.is_empty() {
        return Ok(TextHits {
            hits: None,
            shortlist,
        });
    }
    let sql = format!(
        "SELECT g.gene_id FROM genes g WHERE g.gene_id IN ({}) AND g.chromatin < 2 {}",
        placeholders(first.len()),
        party.clause()
    );
    let ids = first.iter().map(|(id, _)| Sql::Text(id.clone()));
    let mut statement = reader.connection().prepare(&sql)?;
    let findable: HashSet<String> = statement
        .query_map(params_from_iter(ids.chain(party.params())), |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let hits = first
        .iter()
        .filter(|(id, _)| findable.contains(id))
        .map(|(id, rank)| (id.clone(), -rank))
        .collect();
    Ok(TextHits {
        hits: Some(hits),
        shortlist,
    })
}

fn indexed_hits(
    index: &TextIndex,
    terms: &QueryTerms,
    config: &Config,
    fetch: usize,
) -> Result<Pairs, String> {
    if terms.title.is_empty() {
        return index.search(&terms.text, fetch, config);
    }
    let deep = fetch.max(TITLE_FETCH_DEPTH);
    let hits = index.search(&terms.text, deep, config)?;
    let title = index.search(&terms.title, deep, config)?;
    Ok(with_title(hits, title, config, fetch))
}

fn sqlite_hits(
    reader: &Reader<'_>,
    terms: &QueryTerms,
    config: &Config,
    fetch: usize,
) -> Result<Pairs, StoreError> {
    let mut statement = reader.connection().prepare_cached(
        "SELECT gene_id, rank FROM genes_fts WHERE genes_fts MATCH ? ORDER BY rank LIMIT ?",
    )?;
    let mut search = |words: &[String], limit: usize| -> rusqlite::Result<Pairs> {
        // Not escaped, as in Python: a term with a quote makes this invalid.
        let quoted: Vec<_> = words.iter().map(|w| format!("\"{w}\"")).collect();
        statement
            .query_map((quoted.join(" OR "), limit as i64), |r| {
                Ok((r.get(0)?, r.get(1)?))
            })?
            .collect()
    };
    if terms.title.is_empty() {
        return Ok(search(&terms.text, fetch)?);
    }
    let deep = fetch.max(TITLE_FETCH_DEPTH);
    let hits = search(&terms.text, deep)?;
    let title = search(&terms.title, deep)?;
    Ok(with_title(hits, title, config, fetch))
}

/// `query_title.fuse_title_hits`: the title's own score on top. Lower is
/// better here.
fn with_title(hits: Pairs, title: Pairs, config: &Config, limit: usize) -> Pairs {
    let mut total: IndexMap<String, f64> = hits.into_iter().collect();
    for (id, score) in title {
        *total.entry(id).or_insert(0.0) += config.retrieval.query_title_weight * score;
    }
    let mut ranked: Pairs = total.into_iter().collect();
    ranked.sort_by(|a, b| a.1.total_cmp(&b.1).then_with(|| a.0.cmp(&b.0)));
    ranked.truncate(limit);
    ranked
}
