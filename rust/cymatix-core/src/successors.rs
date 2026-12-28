//! Documents a few links away from the ones that were found
//! (`retrieval/sr.py`, the "successor representation").
//!
//! Every candidate starts with the same weight and passes it on along its
//! links, step by step and a little less each time. What arrives at a
//! document that no search found becomes its score.

use std::collections::{HashMap, HashSet};

use indexmap::IndexMap;
use rusqlite::params_from_iter;

use crate::config::Config;
use crate::refine::used_together;
use crate::store::{hidden_from, placeholders, Reader, StoreError};
use crate::tiers::{PartyScope, Pool};
use crate::SQLITE_VARIABLE_LIMIT;

/// Only this many documents pass on their weight in one step.
const FRONTIER_CAP: usize = 2000;

pub fn successor_tier(
    reader: &Reader<'_>,
    pool: &mut Pool,
    party: &PartyScope,
    config: &Config,
) -> Result<(), StoreError> {
    if pool.scores.is_empty() {
        return Ok(());
    }
    let r = &config.retrieval;
    let seeds: Vec<String> = pool.scores.keys().cloned().collect();
    let mut reached = spread(reader, &seeds, r.sr_gamma, r.sr_k_steps)?;
    // The links lead to documents no search has checked the owner of.
    if let Some(party) = party.party.as_deref().filter(|_| party.filters) {
        let ids: Vec<String> = reached.keys().cloned().collect();
        let hidden = hidden_from(reader, party, &ids)?;
        reached.retain(|id, _| !hidden.contains(id));
    }
    let bonus = |weight: f64| (r.sr_weight * weight).min(r.sr_cap);
    let found: Vec<(String, f64)> = reached.into_iter().map(|(id, w)| (id, bonus(w))).collect();
    for (id, bonus) in &found {
        pool.add("sr", id, *bonus);
    }
    pool.fuse("sr", found, r.sr_weight, None)
}

/// How much weight arrives at each document outside `seeds`.
fn spread(
    reader: &Reader<'_>,
    seeds: &[String],
    gamma: f64,
    steps: i64,
) -> Result<IndexMap<String, f64>, StoreError> {
    let mut links = HashMap::new();
    let start = 1.0 / seeds.len() as f64;
    let mut wave: IndexMap<String, f64> = seeds.iter().map(|id| (id.clone(), start)).collect();
    let mut total = wave.clone();
    for _ in 0..steps {
        if wave.len() > FRONTIER_CAP {
            wave.sort_by(|_, a, _, b| b.total_cmp(a));
            wave.truncate(FRONTIER_CAP);
        }
        let new: Vec<&String> = wave.keys().filter(|id| !links.contains_key(*id)).collect();
        links.extend(links_of(reader, &new)?);
        let mut next: IndexMap<String, f64> = IndexMap::new();
        for (id, weight) in &wave {
            let linked = &links[id];
            let share = gamma * weight / linked.len() as f64;
            for other in linked {
                *next.entry(other.clone()).or_insert(0.0) += share;
            }
        }
        if next.is_empty() {
            break;
        }
        for (id, weight) in &next {
            *total.entry(id.clone()).or_insert(0.0) += weight;
        }
        wave = next;
    }
    let seeds: HashSet<&String> = seeds.iter().collect();
    total.retain(|id, _| !seeds.contains(id));
    Ok(total)
}

/// The links of these documents in both directions: those they were used
/// together with, then the weighted ones. Each other document once.
fn links_of(
    reader: &Reader<'_>,
    ids: &[&String],
) -> Result<HashMap<String, Vec<String>>, StoreError> {
    let mut found: HashMap<String, Vec<String>> = HashMap::new();
    for id in ids {
        found.insert(id.to_string(), used_together(reader, id)?);
    }
    // Python's statement binds every id twice and fails above the limit; it
    // then goes on without the weighted links.
    let fits = 2 * ids.len() <= SQLITE_VARIABLE_LIMIT;
    if fits && !ids.is_empty() && reader.features().has_table("harmonic_links") {
        let marks = placeholders(ids.len());
        let sql = format!(
            "SELECT gene_id_a, gene_id_b FROM harmonic_links \
             WHERE (gene_id_a IN ({marks}) OR gene_id_b IN ({marks})) {}",
            reader.which_links()
        );
        let mut statement = reader.connection().prepare(&sql)?;
        let mut rows = statement.query(params_from_iter(ids.iter().chain(ids)))?;
        while let Some(row) = rows.next()? {
            let (a, b): (String, String) = (row.get(0)?, row.get(1)?);
            if let Some(links) = found.get_mut(&a) {
                links.push(b.clone());
            }
            if let Some(links) = found.get_mut(&b) {
                links.push(a);
            }
        }
    }
    for (id, links) in &mut found {
        let mut seen = HashSet::new();
        links.retain(|other| !other.is_empty() && other != id && seen.insert(other.clone()));
    }
    Ok(found)
}
