//! Retrieval as a whole: search, boost, rank, and return the documents
//! (`KnowledgeStore.query_docs`).

use std::borrow::Cow;
use std::collections::{BTreeSet, HashMap, HashSet};

use indexmap::{IndexMap, IndexSet};
use rusqlite::params_from_iter;
use rusqlite::types::Value as Sql;
use serde_json::json;

use crate::boosts::{access_boosts, add_boosts, authority_boosts, owned_by, OWN_BOOST};
use crate::config::Config;
use crate::document::Document;
use crate::dump::StageDump;
use crate::filing_search;
use crate::know_own::Matched;
use crate::merge;
use crate::metrics::{self, timed};
use crate::pytext;
use crate::rank::{by_score, combine, coverage_order, permute_scores, Combine};
use crate::signals;
use crate::store::{placeholders, Reader, StoreError};
use crate::symbols;
use crate::tiers::{
    hits_for, index_for, party_scope, run_tiers_with, Contributions, Links, PartyScope, Pending,
    Pool, QueryTerms,
};

/// `eps_band_coverage` reads this many documents.
const COVERAGE_DEPTH: usize = 60;
/// A relation in `gene_relations`: a chunk refers to a symbol of another.
const SYMBOL_REF: i64 = 101;

pub struct RetrieveRequest<'a> {
    /// The question itself. `/context/packet` passes `None`, and then nothing
    /// is reranked.
    pub query: Option<&'a str>,
    pub domains: &'a [String],
    pub entities: &'a [String],
    /// Up to twice as many documents come back.
    pub max_genes: usize,
    pub party: Option<&'a str>,
    /// Instead of the configured combinator.
    pub combinator: Option<&'a str>,
    /// Instead of the configured rerank switch.
    pub rerank: Option<bool>,
    pub links: Links,
}

#[derive(Default)]
pub struct Retrieved {
    /// In final order. Empty when nothing matched.
    pub documents: Vec<Document>,
    /// The final score of every document that could be ranked.
    pub scores: IndexMap<String, f64>,
    /// What each tier gave, for every document that was found.
    pub contrib: Contributions,
    /// How many documents the searches found.
    pub pool_total: usize,
    /// The final order, before linked documents are added.
    pub ranked: Vec<String>,
    pub matched: Matched,
}

pub fn retrieve(
    reader: &Reader<'_>,
    request: &RetrieveRequest<'_>,
    config: &Config,
    now: f64,
    mut dump: Option<&mut StageDump>,
) -> Result<Retrieved, StoreError> {
    let party = party_scope(reader, request.party)?;
    let terms = terms_of(request, config);
    let dumped = dump.as_deref_mut();
    let found = search(reader, request, terms, None, &party, config, now, dumped)?;
    let Some(mut found) = found else {
        return Ok(Retrieved::default());
    };
    let (ranked, scores) = (
        std::mem::take(&mut found.ranked),
        std::mem::take(&mut found.scores),
    );
    let limit = request.max_genes * 2;
    let matched = Matched {
        words: found.terms.text.clone(),
        scores: std::mem::take(&mut found.pool.text_scores),
        ..Matched::default()
    };
    let searches = vec![found];
    let retrieved = deliver(
        reader, searches, ranked, scores, limit, &party, config, now, dump,
    )?;
    Ok(Retrieved {
        matched,
        ..retrieved
    })
}

/// One wording of a question and what is searched for in it.
pub(crate) struct Wording<'a> {
    sought: Cow<'a, str>,
    pub domains: Vec<String>,
    pub entities: Vec<String>,
    class: Option<&'static str>,
}

impl<'a> Wording<'a> {
    pub fn new(
        text: &'a str,
        session_context: Option<&serde_json::Value>,
        config: &Config,
    ) -> Self {
        let is_told = config.classifier.enabled;
        let sought = config.sought(text);
        let (domains, entities) = signals::extract(&sought);
        Self {
            domains,
            entities: signals::with_session_context(entities, session_context),
            class: is_told.then(|| signals::classify(text).cls),
            sought,
        }
    }

    pub fn request<'r>(
        &'r self,
        max_genes: usize,
        party: Option<&'r str>,
        config: &'r Config,
    ) -> RetrieveRequest<'r> {
        let r = &config.retrieval;
        RetrieveRequest {
            query: Some(&self.sought),
            domains: &self.domains,
            entities: &self.entities,
            max_genes,
            party,
            combinator: self
                .class
                .and_then(|c| r.rerank_combinator_by_class.get(c))
                .map(String::as_str),
            rerank: self.class.and_then(|c| {
                let switches = &r.rerank_enabled_by_class;
                switches.get(c).or_else(|| switches.get("default")).copied()
            }),
            links: Links::Direct,
        }
    }
}

/// Searches for each of several wordings of one question, the question itself
/// first, and merges what they find by rank. All ask for the same party and
/// number of documents. `texts` are the wordings as they were written. With
/// one wording, and no filing it names, this is [`retrieve`].
pub fn retrieve_merged(
    reader: &Reader<'_>,
    wordings: &[RetrieveRequest<'_>],
    texts: &[&str],
    config: &Config,
    now: f64,
    mut dump: Option<&mut StageDump>,
) -> Result<Retrieved, StoreError> {
    let Some(first) = wordings.first() else {
        return Ok(Retrieved::default());
    };
    let party = party_scope(reader, first.party)?;
    let filing = match (config.retrieval.filing_search_enabled, texts.first()) {
        (true, Some(question)) => timed("filing", || {
            filing_search::pieces(reader, question, texts, &party)
        })?,
        _ => Vec::new(),
    };
    if wordings.len() == 1 && filing.is_empty() {
        return retrieve(reader, first, config, now, dump);
    }
    let deep = merge::settings(config);
    let all_terms: Vec<QueryTerms> = wordings
        .iter()
        .enumerate()
        .map(|(at, wording)| QueryTerms {
            // Tags take most of the time of a search, and the question's own
            // are enough: a rephrasing is there for the words of the text.
            text_only: at > 0,
            ..terms_of(wording, &deep)
        })
        .collect();
    let indexes = all_terms
        .iter()
        .map(|terms| index_for(reader, terms, &deep));
    let indexes = indexes.collect::<Result<Vec<_>, _>>()?;
    let (searches, own) = std::thread::scope(|scope| {
        // The index is searched for all of them at once, while this thread
        // reads the database.
        let mut own = None;
        let mut pending: Vec<Option<Pending<'_>>> = Vec::new();
        for (index, terms) in indexes.iter().zip(&all_terms) {
            let deep = &deep;
            pending.push(index.as_ref().map(|index| {
                let looking = scope.spawn(move || hits_for(index, terms, deep));
                let crashed = |_| Err("the search crashed".to_string());
                Box::new(move || looking.join().unwrap_or_else(crashed)) as Pending<'_>
            }));
        }
        let mut searches = Vec::new();
        let asked = wordings.iter().zip(&all_terms).zip(pending);
        for (at, ((wording, terms), pending)) in asked.enumerate() {
            // The stages of a dump are those of the question.
            let dump = dump.as_deref_mut().filter(|_| at == 0);
            let terms = terms.clone();
            let found = search(reader, wording, terms, pending, &party, &deep, now, dump)?;
            if at == 0 {
                own = found.as_ref().map(Search::matched);
            }
            searches.extend(found);
        }
        Ok::<_, StoreError>((searches, own.unwrap_or_default()))
    })?;
    let matched = Matched {
        is_merged: true,
        ..own
    };
    if searches.is_empty() && filing.is_empty() {
        return Ok(Retrieved::default());
    }
    let orders: Vec<Vec<String>> = searches.iter().map(Search::order).collect();
    let lists = orders.iter().map(|order| (order.as_slice(), 1.0));
    let lists = lists.chain([(filing.as_slice(), merge::FILING)]);
    let scores: IndexMap<String, f64> = merge::weighted(lists).into_iter().collect();
    if let Some(dump) = dump.as_deref_mut() {
        dump.put_pairs("merged", scores.iter().map(|(id, s)| (id.as_str(), *s)));
    }
    let limit = first.max_genes * 2;
    let ranked = scores.keys().take(limit).cloned().collect();
    let retrieved = deliver(
        reader, searches, ranked, scores, limit, &party, &deep, now, dump,
    )?;
    Ok(Retrieved {
        matched,
        ..retrieved
    })
}

/// What one search found, before any text is read for the answer.
struct Search {
    terms: QueryTerms,
    pool: Pool,
    pool_total: usize,
    /// The only documents that could be ranked, if not all.
    shortlist: Option<HashSet<String>>,
    /// Of every document that could be ranked, best first but for the rerank.
    scores: IndexMap<String, f64>,
    /// The first documents in their final order.
    ranked: Vec<String>,
}

impl Search {
    /// What a verdict on this search alone goes by.
    fn matched(&self) -> Matched {
        let score = |id: &String| self.scores.get(id).copied().unwrap_or(0.0);
        let found = self.ranked.iter().map(|id| (id.clone(), score(id)));
        Matched {
            words: self.terms.text.clone(),
            scores: self.pool.text_scores.clone(),
            found: found.collect(),
            ..Matched::default()
        }
    }

    /// The final order, then the rest by score.
    fn order(&self) -> Vec<String> {
        let first: HashSet<&String> = self.ranked.iter().collect();
        let rest = self.scores.keys().filter(|id| !first.contains(id));
        self.ranked.iter().chain(rest).cloned().collect()
    }
}

fn terms_of(request: &RetrieveRequest<'_>, config: &Config) -> QueryTerms {
    let mut terms = QueryTerms::new(
        request.query,
        request.domains,
        request.entities,
        request.max_genes,
        config,
    );
    terms.links = request.links;
    terms
}

#[allow(clippy::too_many_arguments)]
fn search(
    reader: &Reader<'_>,
    request: &RetrieveRequest<'_>,
    terms: QueryTerms,
    pending: Option<Pending<'_>>,
    party: &PartyScope,
    config: &Config,
    now: f64,
    mut dump: Option<&mut StageDump>,
) -> Result<Option<Search>, StoreError> {
    let r = &config.retrieval;
    let mut note = |stage: &str, value: serde_json::Value| {
        if let Some(dump) = dump.as_deref_mut() {
            dump.put(stage, value);
        }
    };
    note("query_terms", json!(terms.tags));
    if terms.tags.is_empty() {
        return Ok(None);
    }
    note("fts_terms", json!(terms.text));
    note("title_terms", json!(terms.title));

    let Some(mut pool) =
        run_tiers_with(reader, &terms, config, party, pending, dump.as_deref_mut())?
    else {
        return Ok(None);
    };
    let mut pool_total = pool.size();
    let boosts = add_boosts(
        reader,
        &mut pool,
        &terms,
        party,
        config,
        now,
        dump.as_deref_mut(),
    )?;
    pool.keep_visible(reader)?;
    if reader.is_limited() {
        // How many more there are is not for them.
        pool_total = pool.size();
    }
    if pool.scores.is_empty() {
        return Ok(None);
    }
    report_tiers(&pool.contrib);

    // Only the shortlist can be ranked, unless full text found nothing.
    let shortlist = pool.shortlisted(&terms);
    let eligible: Vec<String> = pool
        .scores
        .keys()
        .filter(|id| shortlist.as_ref().is_none_or(|s| s.contains(*id)))
        .cloned()
        .collect();
    let fused = pool.fused(&eligible)?;
    let combinator = request.combinator.unwrap_or(&r.rerank_combinator);
    let coverage = if combinator == "eps_band_coverage" {
        Some(term_coverage(reader, &fused, &terms.tags)?)
    } else {
        None
    };
    let how = Combine {
        combinator,
        k: r.rrf_k as f64,
        tier_weight: r.rerank_tier_weight,
        band_delta: r.rerank_band_delta,
        coverage: coverage.as_ref(),
    };
    let (mut scores, mut ranked) = timed("rerank_combine", || {
        combine(&fused, &boosts.total, &boosts.by_class, &how)
    });
    if let Some(dump) = dump.as_deref_mut() {
        for (class, members) in &boosts.by_class {
            let mut members: Vec<_> = members.iter().map(|(id, b)| (id.as_str(), *b)).collect();
            members.sort_by_key(|(id, _)| *id);
            dump.put_pairs(&format!("add.{class}"), members);
        }
        let shortlist = shortlist.as_ref().map(|s| {
            let mut ids: Vec<_> = s.iter().collect();
            ids.sort();
            ids
        });
        dump.put("shortlist", json!(shortlist));
        dump.put_scores("fused", fused.iter().map(|(id, s)| (id.as_str(), *s)));
        dump.put_scores("combined", scores.iter().map(|(id, s)| (id.as_str(), *s)));
    }

    let limit = request.max_genes * 2;
    if let (Some(query), true) = (request.query, request.rerank.unwrap_or(r.rerank_enabled)) {
        // The rerank sees more documents than are returned, so it can bring
        // one in from below the cut.
        ranked.truncate(limit.max(r.rerank_depth as usize));
        let depth = ranked.len().min(r.rerank_depth as usize);
        timed("xenc_rerank", || {
            rerank_head(reader, query, &mut ranked[..depth], &mut scores, now)
        })?;
    }
    ranked.truncate(limit);
    if let Some(dump) = dump {
        dump.put("ranked", json!(ranked));
    }
    Ok(Some(Search {
        terms,
        pool,
        pool_total,
        shortlist,
        scores,
        ranked,
    }))
}

/// Reads the documents of `ranked` and those linked to them, at most `limit`,
/// and what `searches` gave each.
#[allow(clippy::too_many_arguments)]
fn deliver(
    reader: &Reader<'_>,
    searches: Vec<Search>,
    ranked: Vec<String>,
    scores: IndexMap<String, f64>,
    limit: usize,
    party: &PartyScope,
    config: &Config,
    now: f64,
    dump: Option<&mut StageDump>,
) -> Result<Retrieved, StoreError> {
    let found = timed("body_fetch", || reader.documents(&ranked, now))?;
    let mut documents: Vec<Document> = found.into_values().collect();
    let linked = timed("coact_expand", || {
        linked_documents(reader, &documents, party, config, now)
    })?;
    documents.extend(linked);
    documents.truncate(limit);

    let mut contrib = Contributions::new();
    let mut pool_total = 0;
    for (at, search) in searches.into_iter().enumerate() {
        let mut pool = search.pool;
        pool_total = pool_total.max(search.pool_total);
        if let Some(shortlist) = search.shortlist {
            // Boosts were only worked out for the shortlist. A linked document
            // from the rest of the pool shows its own, too.
            let mut late: Vec<String> = documents.iter().map(|d| d.gene_id.clone()).collect();
            late.retain(|id| !shortlist.contains(id));
            pool.copy_contributions(&late);
            late.retain(|id| pool.contains(id));
            let terms = &search.terms.tags;
            add_late_boosts(reader, &mut pool.contrib, &late, terms, party, now)?;
        }
        if at == 0 {
            contrib = pool.contrib;
            continue;
        }
        // The question does not say why these are here, but a rephrasing does.
        for document in &documents {
            let id = &document.gene_id;
            if let (false, Some(tiers)) = (contrib.contains_key(id), pool.contrib.get(id)) {
                contrib.insert(id.clone(), tiers.clone());
            }
        }
    }
    if let Some(dump) = dump {
        let ids: Vec<_> = documents.iter().map(|d| &d.gene_id).collect();
        dump.put("retrieved", json!(ids));
    }
    Ok(Retrieved {
        documents,
        scores,
        contrib,
        pool_total,
        ranked,
        // Whoever knows whether this is one search or several fills it in.
        matched: Matched::default(),
    })
}

/// Which searches found something, and how much each gave.
fn report_tiers(contrib: &Contributions) {
    if !metrics::is_on() {
        return;
    }
    let mut fired = BTreeSet::new();
    for tiers in contrib.values() {
        for (tier, score) in tiers {
            metrics::measure("cymatix_tier_contribution", *score, &[("tier", tier)]);
            fired.insert(*tier);
        }
    }
    for tier in fired {
        metrics::count("cymatix_tier_fired_total", 1, &[("tier", tier)]);
    }
}

/// Reorders `head` by coverage. A document that cannot be read keeps its
/// place.
fn rerank_head(
    reader: &Reader<'_>,
    query: &str,
    head: &mut [String],
    scores: &mut IndexMap<String, f64>,
    now: f64,
) -> Result<(), StoreError> {
    let found = reader.documents(head, now)?;
    let readable: Vec<&Document> = found.values().collect();
    let places = (0..head.len()).filter(|i| found.contains_key(&head[*i]));
    let places: Vec<usize> = places.collect();
    for (place, id) in places.into_iter().zip(coverage_order(query, &readable)) {
        head[place] = id;
    }
    permute_scores(scores, head);
    Ok(())
}

/// How many of the terms each of the best documents contains
/// (`_coverage_for`).
fn term_coverage(
    reader: &Reader<'_>,
    fused: &[(String, f64)],
    terms: &[String],
) -> Result<HashMap<String, f64>, StoreError> {
    let terms: HashSet<String> = terms
        .iter()
        .filter(|t| pytext::char_len(t) > 2)
        .map(|t| pytext::lower(t))
        .collect();
    let mut best = fused.to_vec();
    best.sort_by(by_score);
    best.truncate(COVERAGE_DEPTH);
    if best.is_empty() || terms.is_empty() {
        return Ok(HashMap::new());
    }
    let sql = format!(
        "SELECT gene_id, content FROM genes WHERE gene_id IN ({})",
        placeholders(best.len())
    );
    let mut statement = reader.connection().prepare(&sql)?;
    let mut rows = statement.query(params_from_iter(best.iter().map(|(id, _)| id)))?;
    let mut coverage = HashMap::new();
    while let Some(row) = rows.next()? {
        let content: Option<String> = row.get(1)?;
        let content = pytext::lower(&content.unwrap_or_default());
        let words: HashSet<&str> = content
            .split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit() || "_/-".contains(c)))
            .collect();
        let count = terms.iter().filter(|t| words.contains(t.as_str())).count();
        coverage.insert(row.get(0)?, count as f64);
    }
    Ok(coverage)
}

/// Documents used together with the ones found, and the definitions their
/// code refers to (`expand_coactivated`), without those already there and
/// without those of another party.
fn linked_documents(
    reader: &Reader<'_>,
    documents: &[Document],
    party: &PartyScope,
    config: &Config,
    now: f64,
) -> Result<Vec<Document>, StoreError> {
    let present: HashSet<&str> = documents.iter().map(|d| d.gene_id.as_str()).collect();
    let mut linked: IndexSet<String> = IndexSet::new();
    for document in documents {
        if document.typed_co_activated.is_empty() {
            linked.extend(document.co_activated_with.iter().take(3).cloned());
        } else {
            for link in document.typed_co_activated.iter().take(5) {
                // 0 to 2 say one implies the other, 3 that they exclude each
                // other; the rest count only when they are certain.
                if link.relation <= 2 || (link.relation != 3 && link.confidence > 0.7) {
                    linked.insert(link.gene_id.clone());
                }
            }
        }
    }
    linked.extend(referenced_definitions(reader, documents, config)?);
    linked.retain(|id| !present.contains(id.as_str()));
    if linked.is_empty() {
        return Ok(Vec::new());
    }
    let sql = format!(
        "SELECT g.* FROM genes g WHERE g.gene_id IN ({}) AND g.chromatin < 2 {}",
        placeholders(linked.len()),
        party.clause()
    );
    let params = linked.into_iter().map(Sql::Text).chain(party.params());
    let mut statement = reader.connection().prepare(&sql)?;
    let mut rows = statement.query(params_from_iter(params))?;
    let mut found = Vec::new();
    while let Some(row) = rows.next()? {
        if let Ok(mut document) = Document::from_row(row, now) {
            if reader.is_unlearned() {
                document.co_activated_with.clear();
            }
            found.push(document);
        }
    }
    reader.keep_visible(&mut found, |document| &document.gene_id)?;
    Ok(found)
}

fn referenced_definitions(
    reader: &Reader<'_>,
    documents: &[Document],
    config: &Config,
) -> Result<Vec<String>, StoreError> {
    let cap = config.retrieval.symbol_expansion_cap;
    if documents.is_empty() || cap == 0 || !reader.features().has_table("gene_relations") {
        return Ok(Vec::new());
    }
    let ids: Vec<String> = documents.iter().map(|d| d.gene_id.clone()).collect();
    let sql = format!(
        "SELECT gene_id_a, gene_id_b FROM gene_relations WHERE relation = ? AND gene_id_a IN ({})",
        placeholders(ids.len())
    );
    let mut statement = reader.connection().prepare(&sql)?;
    let params = std::iter::once(Sql::Integer(SYMBOL_REF));
    let params = params.chain(ids.iter().map(|id| Sql::Text(id.clone())));
    let edges: Vec<(String, String)> = statement
        .query_map(params_from_iter(params), |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    let unique: IndexSet<String> = edges
        .iter()
        .map(|(_, definition)| definition.clone())
        .filter(|id| !ids.contains(id))
        .collect();
    let mut definitions: Vec<String> = unique.into_iter().collect();
    if cap > 0 && definitions.len() > cap as usize {
        let rank = symbols::centrality(&definitions, &edges, &ids);
        definitions.sort_by(|a, b| rank[b].total_cmp(&rank[a]));
        definitions.truncate(cap as usize);
    }
    Ok(definitions)
}

/// `_backfill_scoped_contribs`: authority, the asker's own and recent use, put
/// where the full pipeline would have noted them.
fn add_late_boosts(
    reader: &Reader<'_>,
    contrib: &mut Contributions,
    ids: &[String],
    terms: &[String],
    party: &PartyScope,
    now: f64,
) -> Result<(), StoreError> {
    if ids.is_empty() {
        return Ok(());
    }
    for (id, boost) in authority_boosts(reader, ids, terms, now)? {
        let tiers = contrib.entry(id).or_default();
        let after = tiers
            .keys()
            .position(|tier| ["harmonic", "party_attr"].contains(tier))
            .unwrap_or(tiers.len());
        tiers.shift_insert(after, "authority", boost);
    }
    if let Some(party) = &party.party {
        // A document of the pool that was not copied has not got it yet.
        for id in owned_by(reader, party, ids)? {
            let tiers = contrib.entry(id).or_default();
            if !tiers.contains_key("party_attr") {
                tiers.insert("party_attr", OWN_BOOST);
            }
        }
    }
    for (id, boost) in access_boosts(reader, ids, now)? {
        contrib.entry(id).or_default().insert("access_rate", boost);
    }
    Ok(())
}
