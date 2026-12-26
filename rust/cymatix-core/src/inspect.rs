//! Looking into the store without asking it for text: which documents a query
//! finds and why, what a document holds and what it is linked to, and counts
//! (`/fingerprint`, `/debug/*`, `/genes/{id}`, `/context/expand`, `/stats`).

use std::collections::BTreeMap;

use rusqlite::types::ValueRef;
use rusqlite::{Connection, OptionalExtension, Row};
use serde_json::{json, Map, Value};

use crate::assemble::decoder_prompt;
use crate::config::Config;
use crate::delivery::already_delivered;
use crate::document::{whole_document, Document};
use crate::metrics;
use crate::pytext::{char_len, char_prefix, py_sum, repr_f64, round_to};
use crate::refine::{add_peak, refine_with_notes, spectrum_keywords, BINS};
use crate::retrieve::{retrieve, RetrieveRequest};
use crate::signals;
use crate::store::{hidden_from, Reader, StoreError};
use crate::tiers::{Contributions, Links};

// -- What a query finds ------------------------------------------------------

pub const PROFILES: [&str; 3] = ["fast", "balanced", "quality"];

pub struct Search<'a> {
    pub query: &'a str,
    /// The caller's open project and files.
    pub session_context: Option<&'a Value>,
    pub party: Option<&'a str>,
    /// One of `PROFILES`. Only `quality` follows links and refines; the other
    /// two differ in Python only when a language model expands the query.
    pub profile: &'a str,
    pub limit: usize,
    pub score_floor: f64,
    /// What the caller knows the limit as.
    pub limit_name: &'static str,
}

/// The fields `/fingerprint` and `/debug/preview` share. The documents, as
/// one row each, are under `fingerprints`.
pub fn search(
    reader: &Reader<'_>,
    request: &Search<'_>,
    config: &Config,
    now: f64,
) -> Result<Map<String, Value>, StoreError> {
    let floor = request.score_floor;
    // With a floor more is looked at than asked for, as some will not pass.
    let depth = match floor > 0.0 {
        true => (request.limit.saturating_mul(3)).clamp(50, 200),
        false => request.limit,
    };
    let thorough = request.profile == "quality";
    let sought = config.sought(request.query);
    let (domains, entities) = signals::extract(&sought);
    let entities = signals::with_session_context(entities, request.session_context);
    let wanted = RetrieveRequest {
        query: Some(&sought),
        domains: &domains,
        entities: &entities,
        max_genes: depth,
        party: request.party,
        combinator: None,
        rerank: None,
        links: if thorough { Links::Far } else { Links::None },
    };
    let found = retrieve(reader, &wanted, config, now, None)?;
    let (mut documents, mut scores) = (found.documents, found.scores);
    let mut contrib = found.contrib;
    if thorough {
        documents = refine_with_notes(
            reader,
            &sought,
            documents,
            &mut scores,
            &mut contrib,
            depth,
            config,
        )?;
    }
    documents.truncate(depth);

    let evaluated = documents.len();
    let score = |d: &Document| scores.get(&d.gene_id).copied().unwrap_or(0.0);
    documents.retain(|d| score(d) >= floor);
    let above = documents.len();
    documents.truncate(request.limit);
    let returned = documents.len();
    let rows = documents.iter().enumerate();
    let rows = rows.map(|(rank, d)| row(rank, d, score(d), &contrib));

    let name = request.limit_name;
    let hint = if returned == 0 && evaluated > 0 && floor > 0.0 {
        format!(
            "All {evaluated} evaluated candidates fell below score_floor={}; consider lowering \
             it or refining the query.",
            repr_f64(floor)
        )
    } else if above > returned {
        format!(
            "{} additional candidates cleared the floor but were truncated by {name}={}; raise \
             {name} to see more.",
            above - returned,
            request.limit
        )
    } else if evaluated > above {
        format!(
            "{} evaluated candidates fell below score_floor={}.",
            evaluated - above,
            repr_f64(floor)
        )
    } else {
        "No filtering or truncation applied.".into()
    };
    let mut body = Map::new();
    body.insert("query".into(), request.query.into());
    body.insert("profile".into(), request.profile.into());
    let extracted = json!({
        "expanded_query": request.query,
        "domains": domains,
        "entities": entities,
    });
    body.insert("extracted".into(), extracted);
    body.insert("fingerprints".into(), rows.collect());
    body.insert("count".into(), returned.into());
    body.insert(name.into(), request.limit.into());
    body.insert("score_floor".into(), floor.into());
    body.insert("evaluated_total".into(), evaluated.into());
    body.insert("above_floor_total".into(), above.into());
    body.insert("returned".into(), returned.into());
    body.insert("filtered_by_floor".into(), (evaluated - above).into());
    body.insert("truncated_by_cap".into(), (above - returned).into());
    body.insert("response_hint".into(), hint.into());
    Ok(body)
}

fn row(rank: usize, document: &Document, score: f64, contrib: &Contributions) -> Value {
    let tiers = contrib.get(&document.gene_id).into_iter().flatten();
    let tiers: BTreeMap<_, _> = tiers.map(|(tier, x)| (*tier, round_to(*x, 4))).collect();
    json!({
        "rank": rank,
        "gene_id": document.gene_id,
        "score": round_to(score, 4),
        "preview": char_prefix(&document.content, 160),
        "path": document.path,
        "source": document.source_id.as_deref().unwrap_or_default(),
        "domains": document.domains,
        "entities": document.entities,
        "chromatin": document.chromatin,
        "tier_contributions": tiers,
    })
}

/// `GET /debug/resonance`: where the query's words lie among 256
/// frequencies, averaged down to `bins` numbers.
pub fn resonance(query: &str, bins: usize) -> Vec<f64> {
    let mut spectrum = [0.0; BINS];
    for word in spectrum_keywords(query) {
        add_peak(&mut spectrum, &word, 1.0, 3.0);
    }
    if BINS <= bins {
        return spectrum.iter().map(|x| round_to(*x, 4)).collect();
    }
    let step = BINS as f64 / bins as f64;
    let part = |i: usize| {
        let (from, to) = ((i as f64 * step) as usize, ((i + 1) as f64 * step) as usize);
        let part = &spectrum[from..to];
        round_to(py_sum(part.iter().copied()) / part.len() as f64, 4)
    };
    (0..bins).map(part).collect()
}

// -- One document ------------------------------------------------------------

/// `GET /genes/{id}`. `None` for a document that is not there or belongs to
/// another party; the caller is not told which.
pub fn document(
    reader: &Reader<'_>,
    id: &str,
    party: Option<&str>,
    now: f64,
) -> Result<Option<Value>, StoreError> {
    if !may_see(reader, id, party)? {
        return Ok(None);
    }
    let mut find = reader
        .connection()
        .prepare_cached("SELECT * FROM genes WHERE gene_id = ?")?;
    let found = find
        .query_row([id], |row| Ok(whole_document(row, now)))
        .optional()?;
    let mut found = found
        .transpose()
        .map_err(|e| StoreError::Unreadable(format!("document {id}: {}", e.0)))?;
    if let Some(document) = found.as_mut().filter(|_| reader.is_limited()) {
        forget_hidden(reader, document, party)?;
    }
    Ok(found)
}

/// Takes out of a document what it says about others the caller may not see,
/// and about when it was used.
fn forget_hidden(
    reader: &Reader<'_>,
    document: &mut Value,
    party: Option<&str>,
) -> Result<(), StoreError> {
    let sees = |id: &Value| match id.as_str() {
        Some(id) => may_see(reader, id, party),
        None => Ok(false),
    };
    let signals = &mut document["epigenetics"];
    for (list, name) in [
        ("co_activated_with", None),
        ("typed_co_activated", Some("gene_id")),
    ] {
        let mut kept = Vec::new();
        for item in signals[list].as_array().into_iter().flatten() {
            if sees(name.map_or(item, |name| &item[name]))? {
                kept.push(item.clone());
            }
        }
        signals[list] = kept.into();
    }
    signals["recent_accesses"] = json!([]);
    if !sees(&document["supersedes"])? {
        document["supersedes"] = Value::Null;
    }
    Ok(())
}

fn may_see(reader: &Reader<'_>, id: &str, party: Option<&str>) -> Result<bool, StoreError> {
    if !is_in_scope(reader, id)? {
        return Ok(false);
    }
    Ok(match party {
        Some(party) => hidden_from(reader, party, &[id.to_string()])?.is_empty(),
        None => true,
    })
}

fn is_in_scope(reader: &Reader<'_>, id: &str) -> Result<bool, StoreError> {
    let visible = reader.visible(&[id.to_string()])?;
    Ok(visible.is_none_or(|visible| visible.contains(id)))
}

pub const DIRECTIONS: [&str; 3] = ["forward", "backward", "sideways"];

pub struct Expand<'a> {
    pub gene_id: &'a str,
    /// One of `DIRECTIONS`.
    pub direction: &'a str,
    pub k: usize,
    /// Leaves out what this session already has.
    pub session: Option<&'a str>,
    pub party: Option<&'a str>,
}

/// `GET /context/expand`: what a document is linked to.
pub fn expand(reader: &Reader<'_>, request: &Expand<'_>, now: f64) -> Result<Value, StoreError> {
    let k = request.k;
    let id = request.gene_id;
    let mut neighbors = Vec::new();
    let mut skipped = 0;
    // An id that is not stored can still have links. Only a document that is
    // there and somebody else's ends here. With a limit on what may be seen,
    // both end here, or the links would tell which it is.
    let is_there = exists(reader, id)?;
    let is_closed = match may_see(reader, id, request.party)? {
        true => reader.is_limited() && !is_there,
        false => reader.is_limited() || is_there,
    };
    // Some will be left out, so more are read, and if documents the caller
    // may not see use those up, more again.
    let mut limit = if is_closed { 0 } else { (k * 3).max(k + 5) };
    while limit > 0 {
        neighbors.clear();
        skipped = 0;
        let mut hidden = 0;
        let links = links(reader, request, limit, now)?;
        for (other, score) in &links {
            if let Some(session) = request.session {
                if already_delivered(reader.connection(), session, other)?.is_some() {
                    skipped += 1;
                    continue;
                }
            }
            let mut found = reader.documents(std::slice::from_ref(other), now)?;
            let is_visible = may_see(reader, other, request.party)?;
            match found.shift_remove(other).filter(|_| is_visible) {
                Some(document) => neighbors.push(neighbor(&document, *score)),
                None => hidden += 1,
            }
            if neighbors.len() >= k {
                break;
            }
        }
        let is_short = hidden > 0 && neighbors.len() < k && links.len() == limit;
        limit = match request.party {
            Some(_) if is_short => limit * 4,
            _ => 0,
        };
    }
    Ok(json!({
        "gene_id": id,
        "direction": request.direction,
        "count": neighbors.len(),
        "neighbors": neighbors,
        "skipped_delivered": skipped,
    }))
}

fn exists(reader: &Reader<'_>, id: &str) -> Result<bool, StoreError> {
    let mut find = reader
        .connection()
        .prepare_cached("SELECT 1 FROM genes WHERE gene_id = ?")?;
    Ok(find.exists([id])?)
}

/// The ids on the other end of a document's links and how strong each is.
fn links(
    reader: &Reader<'_>,
    request: &Expand<'_>,
    limit: usize,
    now: f64,
) -> Result<Vec<(String, f64)>, StoreError> {
    let id = request.gene_id;
    let (other, this) = match request.direction {
        "forward" => ("gene_id_b", "gene_id_a"),
        "backward" => ("gene_id_a", "gene_id_b"),
        // These have an order and no weight, so the place becomes one.
        _ => {
            let found = reader.documents(&[id.to_string()], now)?;
            let mut linked = match found.into_values().next() {
                Some(document) => document.co_activated_with,
                None => Vec::new(),
            };
            linked.truncate(limit);
            let step = 1.0 / linked.len().max(1) as f64;
            let linked = linked.into_iter().enumerate();
            let place = |i: usize| round_to(1.0 - i as f64 * step, 3);
            return Ok(linked.map(|(i, id)| (id, place(i))).collect());
        }
    };
    if !reader.features().has_table("harmonic_links") {
        return Ok(Vec::new());
    }
    let sql = format!(
        "SELECT {other} AS gid, weight FROM harmonic_links WHERE {this} = ? \
         ORDER BY weight DESC LIMIT ?"
    );
    let mut find = reader.connection().prepare_cached(&sql)?;
    let rows = find.query_map((id, limit as i64), |row| Ok((row.get(0)?, row.get(1)?)))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

fn neighbor(document: &Document, score: f64) -> Value {
    json!({
        "gene_id": document.gene_id,
        "score": round_to(score, 3),
        "summary": char_prefix(&document.summary, 80),
        "domains": document.domains,
        "entities": document.entities,
    })
}

// -- Counts ------------------------------------------------------------------

/// `GET /stats`, without what only the running engine knows. Reads every
/// document, so a large store takes a while.
pub fn stats(reader: &Reader<'_>, config: &Config) -> Result<Map<String, Value>, StoreError> {
    let conn = reader.connection();
    let tier = counts(
        conn,
        "SELECT chromatin, COUNT(*) FROM genes GROUP BY chromatin",
    )?;
    let compression = match reader.features().has_gene_column("compression_tier") {
        true => counts(
            conn,
            "SELECT COALESCE(compression_tier, 0), COUNT(*) FROM genes \
             GROUP BY COALESCE(compression_tier, 0)",
        )?,
        false => BTreeMap::new(),
    };
    let count = |tiers: &BTreeMap<i64, i64>, tier: i64| tiers.get(&tier).copied().unwrap_or(0);
    let (total, raw, short): (i64, i64, i64) = conn.query_row(
        "SELECT COUNT(*), COALESCE(SUM(LENGTH(content)), 0), \
         COALESCE(SUM(LENGTH(complement)), 0) FROM genes",
        [],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    let budget = &config.budget;
    let canonical = budget.wire_format == "canonical";
    let prompt = decoder_prompt(&budget.decoder_mode, canonical);
    let prompt = prompt.or_else(|| decoder_prompt("full", canonical));
    let body = json!({
        "total_genes": total,
        "open": count(&tier, 0),
        "euchromatin": count(&tier, 1),
        "heterochromatin": count(&tier, 2),
        "total_chars_raw": raw,
        "total_chars_compressed": short,
        "compression_ratio": raw as f64 / short.max(1) as f64,
        "compression_tiers": {
            "open_full": count(&compression, 0),
            "euchromatin_summary": count(&compression, 1),
            "heterochromatin_cold": count(&compression, 2),
        },
        "health": health_summary(reader)?,
        "config": {
            "ribosome_budget": budget.ribosome_tokens,
            "expression_budget": budget.expression_tokens,
            "max_genes_per_turn": budget.max_genes_per_turn,
            "splice_aggressiveness": budget.splice_aggressiveness,
            "decoder_mode": budget.decoder_mode,
            "decoder_tokens": char_len(prompt.unwrap_or_default()) / 4,
            "budget_zone_enabled": false,
        },
    });
    match body {
        Value::Object(body) => Ok(body),
        _ => unreachable!("an object was written"),
    }
}

/// The same for a collector: `_emit_snapshot_values` in `telemetry/otel.py`.
pub fn report_sizes(reader: &Reader<'_>) -> Result<(), StoreError> {
    let conn = reader.connection();
    let tiers = counts(
        conn,
        "SELECT chromatin, COUNT(*) FROM genes GROUP BY chromatin",
    )?;
    for (tier, count) in tiers {
        let state = match tier {
            0 => "open",
            1 => "euchromatin",
            2 => "heterochromatin",
            _ => "unknown",
        };
        let labels = [("state", state)];
        metrics::set("cymatix_chromatin_state_total", count as f64, &labels);
    }

    let mut statement =
        conn.prepare("SELECT source, COUNT(*) FROM harmonic_links GROUP BY source")?;
    let mut rows = statement.query([])?;
    while let Some(row) = rows.next()? {
        let source: Option<String> = row.get(0)?;
        let source = source.filter(|s| !s.is_empty());
        let labels = [("source", source.as_deref().unwrap_or("unknown"))];
        metrics::set("cymatix_harmonic_edges_total", row.get(1)?, &labels);
    }

    let sql = "SELECT COALESCE(SUM(LENGTH(content)), 0), COALESCE(SUM(LENGTH(complement)), 0) \
               FROM genes WHERE chromatin=0";
    let (raw, short): (f64, f64) = conn.query_row(sql, [], |row| Ok((row.get(0)?, row.get(1)?)))?;
    metrics::set("cymatix_genome_size_bytes", raw, &[("kind", "raw")]);
    metrics::set(
        "cymatix_genome_size_bytes",
        short,
        &[("kind", "compressed")],
    );

    let sql = "SELECT COUNT(*) AS n FROM harmonic_links GROUP BY gene_id_b ORDER BY n";
    let mut statement = conn.prepare(sql)?;
    let degrees = statement.query_map([], |row| row.get(0))?;
    let degrees: Vec<f64> = degrees.collect::<Result<_, _>>()?;
    let Some(most) = degrees.last() else {
        return Ok(());
    };
    let n = degrees.len();
    let mean = |some: &[f64]| some.iter().sum::<f64>() / some.len() as f64;
    let all = mean(&degrees);
    let top = mean(&degrees[n - (n / 100).max(1)..]);
    metrics::set("cymatix_hub_concentration_ratio", top / all, &[]);
    // Python reads one place too low, and with one document from the end.
    let share = |part: f64| {
        let at = ((n as f64 * part) as usize).checked_sub(1);
        degrees[at.unwrap_or(n - 1)]
    };
    let degrees = [
        ("max", *most),
        ("p99", share(0.99)),
        ("p95", share(0.95)),
        ("p50", degrees[n / 2]),
        ("mean", all),
    ];
    for (stat, degree) in degrees {
        metrics::set("cymatix_hub_inbound_degree", degree, &[("stat", stat)]);
    }
    Ok(())
}

/// Rows of a whole number and how often it occurs. Anything else in the first
/// column is no tier.
fn counts(conn: &Connection, sql: &str) -> Result<BTreeMap<i64, i64>, StoreError> {
    let mut statement = conn.prepare(sql)?;
    let mut rows = statement.query([])?;
    let mut found = BTreeMap::new();
    while let Some(row) = rows.next()? {
        if let ValueRef::Integer(tier) = row.get_ref(0)? {
            found.insert(tier, row.get(1)?);
        }
    }
    Ok(found)
}

fn health_summary(reader: &Reader<'_>) -> Result<Value, StoreError> {
    let nothing = json!({"total_queries": 0, "avg_ellipticity": 0, "status_counts": {}});
    if !reader.features().has_table("health_log") {
        return Ok(nothing);
    }
    let conn = reader.connection();
    let average = |row: &Row<'_>, at: usize| -> rusqlite::Result<Option<f64>> {
        Ok(row.get::<_, Option<f64>>(at)?.map(|x| round_to(x, 4)))
    };
    let sql = "SELECT COUNT(*), AVG(ellipticity), AVG(coverage), AVG(density), AVG(freshness) \
               FROM health_log";
    let mut summary = conn.query_row(sql, [], |row| {
        Ok(json!({
            "total_queries": row.get::<_, i64>(0)?,
            "avg_ellipticity": average(row, 1)?,
            "avg_coverage": average(row, 2)?,
            "avg_density": average(row, 3)?,
            "avg_freshness": average(row, 4)?,
        }))
    })?;
    if summary["total_queries"] == 0 {
        return Ok(nothing);
    }
    let mut by_status =
        conn.prepare("SELECT status, COUNT(*) FROM health_log GROUP BY status ORDER BY status")?;
    let rows = by_status.query_map([], |row| {
        let status: Option<String> = row.get(0)?;
        let count: i64 = row.get(1)?;
        Ok((status.unwrap_or_else(|| "null".into()), count.into()))
    })?;
    let by_status: Map<String, Value> = rows.collect::<rusqlite::Result<_>>()?;
    summary["status_counts"] = by_status.into();
    Ok(summary)
}

/// `GET /health/history`: how well the last answers were grounded, the newest
/// first. A negative limit gives all.
pub fn health_history(reader: &Reader<'_>, limit: i64) -> Result<Value, StoreError> {
    const COLUMNS: [&str; 9] = [
        "timestamp",
        "query",
        "ellipticity",
        "coverage",
        "density",
        "freshness",
        "genes_expressed",
        "genes_available",
        "status",
    ];
    if !reader.features().has_table("health_log") {
        return Ok(json!([]));
    }
    let sql = format!(
        "SELECT {} FROM health_log ORDER BY id DESC LIMIT ?",
        COLUMNS.join(", ")
    );
    let mut statement = reader.connection().prepare_cached(&sql)?;
    let rows = statement.query_map([limit], |row| {
        let mut fields = Map::new();
        for (at, name) in COLUMNS.into_iter().enumerate() {
            let value = match row.get_ref(at)? {
                ValueRef::Integer(i) => i.into(),
                ValueRef::Real(x) => x.into(),
                ValueRef::Text(text) => String::from_utf8_lossy(text).into(),
                ValueRef::Null | ValueRef::Blob(_) => Value::Null,
            };
            fields.insert(name.into(), value);
        }
        Ok(Value::Object(fields))
    })?;
    Ok(Value::Array(rows.collect::<rusqlite::Result<_>>()?))
}
