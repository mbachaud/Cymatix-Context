//! What a candidate gets beyond being found: is it about the query, does it
//! belong to the asker, was it used lately (`_apply_*_boosts`).
//!
//! These are added after the ranking is fused, so when the full-text shortlist
//! limits who can be ranked, only its members are looked at.

use std::collections::{HashMap, HashSet};

use indexmap::IndexMap;
use rusqlite::types::{Value as Sql, ValueRef};
use rusqlite::{params_from_iter, Row};

use crate::config::Config;
use crate::document;
use crate::dump::StageDump;
use crate::kernels::authority::{self, Col};
use crate::metrics::timed;
use crate::pytext;
use crate::store::{placeholders, Reader, StoreError};
use crate::successors::successor_tier;
use crate::tiers::{harmonic_tier, Links, PartyScope, Pool, QueryTerms};

/// A document this young gets the recency boost.
pub const RECENT_S: f64 = 48.0 * 3600.0;
const HOUR_S: f64 = 3600.0;
/// What a document of the asker's own gets.
pub(crate) const OWN_BOOST: f64 = 0.5;
const BATCH: usize = 500;

/// The boosts by kind, and added up.
#[derive(Default)]
pub struct Boosts {
    pub by_class: IndexMap<&'static str, IndexMap<String, f64>>,
    pub total: HashMap<String, f64>,
}

impl Boosts {
    fn add(&mut self, pool: &mut Pool, class: &'static str, id: &str, boost: f64) {
        pool.add(class, id, boost);
        *self.total.entry(id.to_string()).or_insert(0.0) += boost;
        let members = self.by_class.entry(class).or_default();
        *members.entry(id.to_string()).or_insert(0.0) += boost;
    }
}

/// Adds all boosts, with the harmonic tier at its place between them: the
/// order in which a document's contributions are noted reaches the output.
pub fn add_boosts(
    reader: &Reader<'_>,
    pool: &mut Pool,
    terms: &QueryTerms,
    party: &PartyScope,
    config: &Config,
    now: f64,
    dump: Option<&mut StageDump>,
) -> Result<Boosts, StoreError> {
    let mut boosts = Boosts::default();
    let shortlist = pool.shortlisted(terms);
    let rankable = |pool: &Pool| -> Vec<String> {
        let is_in = |id: &&String| shortlist.as_ref().is_none_or(|s| s.contains(*id));
        pool.scores.keys().filter(is_in).cloned().collect()
    };

    let ids = rankable(pool);
    let found = timed("authority", || {
        authority_boosts(reader, &ids, &terms.tags, now)
    });
    for (id, boost) in found? {
        boosts.add(pool, "authority", &id, boost);
    }
    if terms.links != Links::None {
        timed("harmonic", || harmonic_tier(reader, pool, config, dump))?;
    }
    if terms.links == Links::Far {
        successor_tier(reader, pool, party, config)?;
    }
    if let Some(party) = &party.party {
        let everyone: Vec<String> = pool.scores.keys().cloned().collect();
        for id in owned_by(reader, party, &everyone)? {
            boosts.add(pool, "party_attr", &id, OWN_BOOST);
        }
    }
    let ids = rankable(pool);
    let found = timed("access_rate", || access_boosts(reader, &ids, now));
    for (id, boost) in found? {
        boosts.add(pool, "access_rate", &id, boost);
    }
    Ok(boosts)
}

/// Rows of `genes` for these ids, in batches; `columns` follow the id.
fn for_each_row(
    reader: &Reader<'_>,
    columns: &str,
    condition: &str,
    ids: &[String],
    mut visit: impl FnMut(&Row<'_>) -> rusqlite::Result<()>,
) -> Result<(), StoreError> {
    for batch in ids.chunks(BATCH) {
        let sql = format!(
            "SELECT gene_id, {columns} FROM genes WHERE gene_id IN ({}) {condition}",
            placeholders(batch.len())
        );
        let mut statement = reader.connection().prepare_cached(&sql)?;
        let mut rows = statement.query(params_from_iter(batch))?;
        while let Some(row) = rows.next()? {
            visit(row)?;
        }
    }
    Ok(())
}

/// A text column; anything that is not text counts as missing.
fn text<'r>(row: &'r Row<'_>, column: usize) -> rusqlite::Result<Option<&'r str>> {
    Ok(match row.get_ref(column)? {
        ValueRef::Text(bytes) => std::str::from_utf8(bytes).ok(),
        _ => None,
    })
}

// -- Authority --------------------------------------------------------------

/// The positive authority boosts of these documents: a term in the source
/// path (+2), a term among the first three tags (+1.5), made in the last two
/// days (+0.5).
pub fn authority_boosts(
    reader: &Reader<'_>,
    ids: &[String],
    terms: &[String],
    now: f64,
) -> Result<Vec<(String, f64)>, StoreError> {
    let terms: Vec<String> = terms.iter().map(|t| pytext::lower(t)).collect();
    let mut found = Vec::new();
    for_each_row(reader, "source_id, promoter, epigenetics", "", ids, |row| {
        let (source, promoter, signals) = (text(row, 1)?, text(row, 2)?, text(row, 3)?);
        let boost = authority::row_boost(
            as_column(source),
            as_column(promoter),
            as_column(signals),
            &terms,
            now,
            RECENT_S,
        )
        .unwrap_or_else(|| authority_slow_path(source, promoter, signals, &terms, now));
        if boost > 0.0 {
            found.push((row.get(0)?, boost));
        }
        Ok(())
    })?;
    Ok(found)
}

fn as_column(text: Option<&str>) -> Col<'_> {
    text.map_or(Col::Missing, Col::Text)
}

/// `_authority_row_boost`, for the rows the kernel does not decide. `terms`
/// are lower case.
pub fn authority_slow_path(
    source: Option<&str>,
    promoter: Option<&str>,
    signals: Option<&str>,
    terms: &[String],
    now: f64,
) -> f64 {
    let mut boost = 0.0;
    let source = pytext::lower(source.unwrap_or_default());
    if !source.is_empty() && terms.iter().any(|t| source.contains(t.as_str())) {
        boost += 2.0;
    }
    if promoter.is_some_and(|p| is_main_subject(p, terms)) {
        boost += 1.5;
    }
    let created = signals
        .filter(|s| !s.is_empty())
        .and_then(|s| authority::created_at(s).or_else(|| document::created_at(s, now)));
    if let Some(created) = created.filter(|at| *at > 0.0) {
        let age = now - created;
        if 0.0 < age && age < RECENT_S {
            boost += 0.5;
        }
    }
    boost
}

/// Whether a term is one of the document's first three domain tags.
fn is_main_subject(promoter: &str, terms: &[String]) -> bool {
    let among_first = |domains: &[String]| {
        let mut first = domains.iter().take(3).map(|d| pytext::lower(d));
        first.any(|domain| terms.contains(&domain))
    };
    // Python looks at the text up to the first bracket before it parses the
    // whole. That look can answer "no" where the parse would say yes.
    let list = promoter
        .strip_prefix("{\"domains\":[")
        .and_then(|rest| rest.split_once(']'));
    if let Some((list, _)) = list {
        if list.is_ascii() && !list.contains('\\') {
            let lower = list.to_ascii_lowercase();
            if !terms.iter().any(|t| lower.contains(t.as_str())) {
                return false;
            }
        }
        if let Ok(domains) = serde_json::from_str::<Vec<String>>(&format!("[{list}]")) {
            return among_first(&domains);
        }
    }
    document::domains(promoter).is_some_and(|domains| among_first(&domains))
}

// -- Party ------------------------------------------------------------------

/// Which of these documents the party owns.
pub(crate) fn owned_by(
    reader: &Reader<'_>,
    party: &str,
    ids: &[String],
) -> Result<HashSet<String>, StoreError> {
    let mut owned = HashSet::new();
    for batch in ids.chunks(BATCH) {
        let sql = format!(
            "SELECT gene_id FROM gene_attribution WHERE party_id = ? AND gene_id IN ({})",
            placeholders(batch.len())
        );
        let params = std::iter::once(party).chain(batch.iter().map(String::as_str));
        let params = params.map(|p| Sql::Text(p.to_string()));
        let mut statement = reader.connection().prepare_cached(&sql)?;
        for id in statement.query_map(params_from_iter(params), |r| r.get(0))? {
            owned.insert(id?);
        }
    }
    Ok(owned)
}

// -- Recent use -------------------------------------------------------------

/// 0.05 for each use in the last hour, up to five.
pub fn access_boosts(
    reader: &Reader<'_>,
    ids: &[String],
    now: f64,
) -> Result<Vec<(String, f64)>, StoreError> {
    let used = "AND epigenetics IS NOT NULL \
                AND epigenetics NOT LIKE '%\"recent_accesses\":[]%'";
    let mut found = Vec::new();
    if reader.is_unlearned() {
        return Ok(found);
    }
    for_each_row(reader, "epigenetics", used, ids, |row| {
        let accesses = text(row, 1)?.and_then(|s| document::recent_accesses(s, now));
        let recent = accesses.unwrap_or_default();
        let count = recent.iter().filter(|at| **at > now - HOUR_S).count();
        // Per second and back, as Python does it: that can round.
        let rate = count as f64 / HOUR_S;
        if rate > 0.0 {
            found.push((row.get(0)?, 0.05 * (rate * HOUR_S).min(5.0)));
        }
        Ok(())
    })?;
    Ok(found)
}
