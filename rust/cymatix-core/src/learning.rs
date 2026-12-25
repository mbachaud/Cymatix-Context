//! What a question changes in the store: which documents were used, which were
//! used together, which were sent to its session, and a row about the question
//! in each of two logs.

use rusqlite::{params, OptionalExtension, Row, Transaction};
use sha1::{Digest, Sha1};

use crate::config::Config;
use crate::delivery::{log_deliveries, Delivery};
use crate::document::{Document, Signals};
use crate::health::Health;
use crate::metrics;
use crate::refine::{likeness, spectrum_of, Spectrum};
use crate::store::StoreError;
use crate::tiers::Contributions;

/// How many documents one document remembers being used with.
const MAX_LINKS: usize = 10;
/// How many moments of use one document remembers.
const MAX_ACCESSES: usize = 100;
/// Weaker likeness than this is noise.
const MIN_WEIGHT: f64 = 0.1;

/// The two documents and how alike they are.
pub type Weight = (String, String, f64);

/// Everything one question writes. It is stored as a whole or not at all.
pub struct TailWrites {
    pub now: f64,
    pub query: String,
    /// The documents to learn from, best first. This is every candidate for
    /// the answer, not only what was delivered. `None` for a read-only question.
    pub used: Option<Vec<String>>,
    pub weights: Vec<Weight>,
    /// `None` when no document was chosen.
    pub health: Option<Health>,
    pub label: Option<Label>,
    /// The session these documents go to for the first time.
    pub deliveries: Option<(String, Vec<Delivery>)>,
}

/// A row for `cwola_log`. The "delivered N queries ago" note counts them.
pub struct Label {
    pub session: Option<String>,
    pub party: Option<String>,
    /// The sum of every retrieval tier's scores, as JSON.
    pub tier_totals: String,
    pub top_gene_id: Option<String>,
}

pub fn write_tail(tx: &Transaction<'_>, tail: &TailWrites) -> Result<(), StoreError> {
    if let Some((session, deliveries)) = &tail.deliveries {
        log_deliveries(tx, session, deliveries, tail.now)?;
    }
    if let Some(ids) = &tail.used {
        learn(tx, ids, tail.now)?;
        store_weights(tx, &tail.weights, tail.now)?;
    }
    if let Some(h) = &tail.health {
        tx.prepare_cached(
            "INSERT INTO health_log (timestamp, query, ellipticity, coverage, density, freshness, \
             genes_expressed, genes_available, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        )?
        .execute(params![
            tail.now,
            tail.query,
            h.ellipticity,
            h.coverage,
            h.density,
            h.freshness,
            h.genes_expressed as i64,
            h.genes_available,
            h.status,
        ])?;
    }
    if let Some(l) = &tail.label {
        tx.prepare_cached(
            "INSERT INTO cwola_log (ts, session_id, party_id, query, tier_features, top_gene_id) \
             VALUES (?, ?, ?, ?, ?, ?)",
        )?
        .execute(params![
            tail.now,
            l.session,
            l.party,
            tail.query,
            l.tier_totals,
            l.top_gene_id
        ])?;
        let labels = [("bucket", "pending")];
        metrics::count("cymatix_cwola_bucket_total", 1, &labels);
    }
    Ok(())
}

/// `touch_genes` and `link_coactivated`: marks the documents as used now, and
/// as used together.
pub fn learn(tx: &Transaction<'_>, ids: &[String], now: f64) -> Result<(), StoreError> {
    let mut read = tx.prepare_cached("SELECT epigenetics FROM genes WHERE gene_id = ?")?;
    let mut write =
        tx.prepare_cached("UPDATE genes SET epigenetics = ?, chromatin = 0 WHERE gene_id = ?")?;
    for id in ids {
        let text = |row: &Row<'_>| Ok(row.get_ref(0)?.as_str().ok().map(String::from));
        let stored = read.query_row([id], text).optional()?.flatten();
        let Some(stored) = stored.filter(|s| !s.is_empty()) else {
            continue;
        };
        let Some(mut signals) = Signals::parse(&stored, now) else {
            log::warn!("unreadable signals of document {id} were not updated");
            continue;
        };
        signals.last_accessed = now;
        signals.access_count += 1;
        signals.decay_score = (signals.decay_score + 0.1).min(1.0);
        signals.recent_accesses.push(now);
        let excess = signals.recent_accesses.len().saturating_sub(MAX_ACCESSES);
        signals.recent_accesses.drain(..excess);
        if ids.len() > 1 {
            // What is there stays, in its order, and new ones fill the room.
            let mut links = Vec::with_capacity(MAX_LINKS);
            let peers = ids.iter().filter(|other| *other != id);
            for link in signals.co_activated_with.iter().chain(peers) {
                if links.len() < MAX_LINKS && !links.contains(link) {
                    links.push(link.clone());
                }
            }
            signals.co_activated_with = links;
        }
        write.execute([&signals.to_json(), id])?;
    }
    Ok(())
}

/// `compute_harmonic_weights`: how alike each two documents sound.
pub fn harmonic_weights(documents: &[Document], peak_width: f64) -> Vec<Weight> {
    let spectra: Vec<Spectrum> = documents
        .iter()
        .map(|d| spectrum_of(d, peak_width))
        .collect();
    let mut weights = Vec::new();
    for (i, (a, sound)) in documents.iter().zip(&spectra).enumerate() {
        for (b, other) in documents.iter().zip(&spectra).skip(i + 1) {
            let weight = likeness(sound, other);
            if weight > MIN_WEIGHT {
                weights.push((a.gene_id.clone(), b.gene_id.clone(), weight));
            }
        }
    }
    weights
}

fn store_weights(tx: &Transaction<'_>, weights: &[Weight], now: f64) -> Result<(), StoreError> {
    let mut write = tx.prepare_cached(
        "INSERT INTO harmonic_links (gene_id_a, gene_id_b, weight, updated_at, source, created_at) \
         VALUES (?1, ?2, ?3, ?4, 'co_retrieved', ?4) \
         ON CONFLICT(gene_id_a, gene_id_b) DO UPDATE SET \
         weight = excluded.weight, updated_at = excluded.updated_at",
    )?;
    for (a, b, weight) in weights {
        write.execute(params![a, b, weight, now])?;
    }
    Ok(())
}

/// The sum of each tier's scores over all ranked documents, by tier name.
pub fn tier_totals(contributions: &Contributions) -> String {
    let mut totals = std::collections::BTreeMap::new();
    for (tier, score) in contributions.values().flatten() {
        *totals.entry(tier.to_string()).or_insert(0.0) += score;
    }
    serde_json::to_string(&totals).expect("text and numbers")
}

/// Groups questions that name no session: the same address within a few
/// minutes. Only the log uses it. It never holds back a document, or two
/// chats on one computer would miss what only the other was sent.
pub fn synthetic_session(client: &str, now: f64, config: &Config) -> Option<String> {
    if !config.session.synthetic_session_enabled {
        return None;
    }
    let window = config.session.synthetic_session_window_s.max(1);
    let start = (now / window as f64).floor() as i64 * window;
    let hash = Sha1::digest(format!("{client}:{start}"));
    let hex: String = hash.iter().take(6).map(|b| format!("{b:02x}")).collect();
    Some(format!("syn_{hex}"))
}
