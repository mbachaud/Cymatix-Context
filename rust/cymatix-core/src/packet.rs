//! `/context/packet`: documents labelled by how far they can be trusted
//! (`cymatix_context/context_packet.py`).

use std::cmp::Ordering;
use std::collections::HashSet;
use std::path::Path;

use indexmap::IndexMap;
use serde::Serialize;
use serde_json::json;

use crate::assemble::documents_from;
use crate::companions::rank_companions;
use crate::config::Config;
use crate::document::Document;
use crate::dump::StageDump;
use crate::engine::EngineError;
use crate::know::{
    coordinate_confidence, coordinate_signals, decide_with, revalidate_source, Basis, Freshness,
    KnowBlock, KnowInput, Known, MissBlock, MtimeCache, ScoreGap, Verdict,
};
use crate::know_own::{known, Matched, Way};
use crate::merge::new_wordings;
use crate::pytext::{self, char_len, char_prefix, estimate_tokens, fmt_fixed};
use crate::retrieve::{retrieve_merged, RetrieveRequest, Wording};
use crate::signals;
use crate::store::Reader;
use crate::tiers::Links;

const COORDINATE_FLOOR: f64 = 0.30;
const FILE_FLOOR: f64 = 0.15;
/// Tasks where acting on old text does damage.
const HIGH_RISK: [&str; 4] = ["edit", "debug", "ops", "quote"];
/// Sources that say exactly what is true, such as code.
const LITERAL_KINDS: [&str; 5] = ["code", "config", "db", "benchmark", "tool_output"];
#[rustfmt::skip]
const DOCUMENT_KINDS: [&str; 8] = [
    "doc", "log", "session_note", "html", "pdf", "office", "spreadsheet", "transcript",
];
const MEDIA_KINDS: [&str; 3] = ["image", "audio", "video"];

pub struct PacketRequest<'a> {
    pub query: &'a str,
    /// Other wordings of it, searched for as well.
    pub rephrasings: &'a [String],
    pub party: Option<&'a str>,
    /// What the caller will do with the answer: `explain`, `edit`, ...
    pub task: &'a str,
    pub max_genes: usize,
    /// Whole texts instead of summaries.
    pub raw: bool,
    pub max_item_chars: Option<i64>,
}

// -- What is sent; fields are in the order Python sends them ----------------

#[derive(Debug, Clone, Serialize)]
pub struct Item {
    pub kind: &'static str,
    pub gene_id: String,
    claim_id: Option<String>,
    pub title: String,
    pub content: String,
    pub relevance_score: f64,
    pub live_truth_score: f64,
    pub source_id: Option<String>,
    pub source_kind: Option<String>,
    document_id: Option<String>,
    volatility_class: String,
    authority_class: String,
    last_verified_at: f64,
    /// `verified`, `stale_risk` or `needs_refresh`
    pub status: &'static str,
    citations: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct RefreshTarget {
    target_kind: String,
    source_id: String,
    reason: &'static str,
    priority: f64,
}

#[derive(Debug, Clone, Serialize)]
pub struct Delivery {
    pub pool_size: usize,
    pub delivered_count: usize,
    pub delivered_gene_ids: Vec<String>,
    /// `none`, `assembly_cap` or `token_budget`
    pub cap_binding: &'static str,
}

#[derive(Debug, Clone, Serialize)]
pub struct Packet {
    task_type: String,
    query: String,
    pub verified: Vec<Item>,
    pub stale_risk: Vec<Item>,
    pub companions: Vec<Item>,
    contradictions: Vec<Item>,
    pub refresh_targets: Vec<RefreshTarget>,
    working_set_id: Option<String>,
    notes: Vec<String>,
    pub know: Option<KnowBlock>,
    pub miss: Option<MissBlock>,
    coordinate_confidence: f64,
    file_coverage: f64,
    pub delivery: Option<Delivery>,
    #[serde(skip)]
    pub matched: Matched,
}

impl Packet {
    fn items(&self) -> impl Iterator<Item = &Item> {
        let primary = self.verified.iter().chain(&self.stale_risk);
        primary.chain(&self.companions)
    }

    fn item_ids(&self) -> Vec<String> {
        self.items().map(|i| i.gene_id.clone()).collect()
    }

    fn set_verdict(&mut self, verdict: Verdict) {
        (self.know, self.miss) = match verdict {
            Verdict::Know(block) => (Some(block), None),
            Verdict::Miss(block) => (None, Some(block)),
        };
    }

    /// Whether the packet as sent, fields included, is within both limits.
    fn fits(&self, config: &Config) -> bool {
        let text = serde_json::to_string(self).expect("a packet always serialises");
        let budget = &config.budget;
        char_len(&text) as i64 <= budget.context_max_chars
            && estimate_tokens(&text) <= budget.ribosome_tokens + budget.expression_tokens
    }
}

// -- Labels ------------------------------------------------------------------

/// What decides how far a document can be trusted for a task.
pub struct Judging<'a> {
    pub task: &'a str,
    pub now: f64,
    /// How well the found paths, and the file names, fit the question.
    pub coordinate: f64,
    pub file_coverage: f64,
    /// `freshness_basis = "source"`: look at the files, not at the clock.
    pub by_source: bool,
}

/// The trust in one document.
pub struct Labels {
    status: &'static str,
    live_truth: f64,
    volatility_class: String,
    authority_class: String,
    last_verified_at: f64,
}

/// `value or default`: an empty text counts as missing.
fn or_default(value: &Option<String>, default: &str) -> String {
    let value = value.as_deref().filter(|v| !v.is_empty());
    value.unwrap_or(default).to_string()
}

impl Judging<'_> {
    fn high_risk(&self) -> bool {
        HIGH_RISK.contains(&self.task)
    }

    pub fn labels(&self, document: &Document, cache: &MtimeCache) -> Labels {
        let volatility_class = or_default(&document.volatility_class, "medium");
        let authority_class = or_default(&document.authority_class, "primary");
        let observed_at = document.observed_at.unwrap_or(document.created_at);
        let last_verified_at = document.last_verified_at.unwrap_or(observed_at);
        let freshness = if self.by_source {
            source_freshness(document, last_verified_at, self.now, cache)
        } else {
            let half_life = match volatility_class.as_str() {
                "stable" => 7.0 * 24.0 * 3600.0,
                "hot" => 15.0 * 60.0,
                _ => 12.0 * 3600.0,
            };
            let age = (self.now - last_verified_at).max(0.0);
            Some((-age / half_life).exp())
        };
        let authority = match authority_class.as_str() {
            "primary" => 1.0,
            "inferred" => 0.45,
            _ => 0.75,
        };
        Labels {
            status: self.place(self.status(freshness, authority)),
            live_truth: freshness.unwrap_or(0.0) * authority * specificity(document),
            volatility_class,
            authority_class,
            last_verified_at,
        }
    }

    /// `_status_for`; `None` is an unknown freshness.
    fn status(&self, freshness: Option<f64>, authority: f64) -> &'static str {
        let weak = if self.high_risk() {
            "needs_refresh"
        } else {
            "stale_risk"
        };
        let Some(freshness) = freshness.filter(|_| authority >= 0.55) else {
            return weak;
        };
        let (verified, usable) = match self.task {
            _ if self.high_risk() => (0.70, 0.35),
            "review" => (0.55, 0.20),
            _ => (0.35, 0.12),
        };
        if freshness >= verified {
            "verified"
        } else if freshness >= usable {
            "stale_risk"
        } else {
            "needs_refresh"
        }
    }

    /// Fresh text from the wrong place is still not to be trusted.
    fn place(&self, status: &'static str) -> &'static str {
        if self.coordinate >= COORDINATE_FLOOR && self.file_coverage >= FILE_FLOOR {
            status
        } else if self.high_risk() {
            "needs_refresh"
        } else if status == "verified" {
            "stale_risk"
        } else {
            status
        }
    }

    /// The source to read again before acting, unless the item is verified.
    pub fn refresh_target(&self, item: &Item) -> Option<RefreshTarget> {
        let source_id = item.source_id.clone().filter(|s| !s.is_empty())?;
        if item.status == "verified" {
            return None;
        }
        let risk = match self.task {
            "plan" => 0.30,
            "explain" => 0.45,
            "review" => 0.60,
            "edit" => 0.85,
            "debug" => 0.90,
            "ops" => 1.00,
            "quote" => 0.95,
            _ => 0.50,
        };
        let kind = item.source_kind.as_deref().unwrap_or_default();
        let inexact = self.high_risk() && !LITERAL_KINDS.contains(&kind);
        let penalty = if inexact { 0.15 } else { 0.0 };
        Some(RefreshTarget {
            target_kind: or_default(&item.source_kind, "source"),
            source_id,
            reason: if item.status == "needs_refresh" {
                "fresh verification required before action"
            } else {
                "relevant evidence is aging or weakly grounded"
            },
            priority: (risk * (1.0 - item.live_truth_score) + penalty).min(1.0),
        })
    }
}

/// 1 for a file that did not change, 0 for one that did, else unknown.
fn source_freshness(
    document: &Document,
    last_verified_at: f64,
    now: f64,
    cache: &MtimeCache,
) -> Option<f64> {
    let source = document.source_id.as_deref().unwrap_or_default();
    let root = document.repo_root.as_deref().unwrap_or_default();
    let is_url = char_prefix(source, 32).contains("://");
    let joined;
    let relative = !source.is_empty() && !Path::new(source).is_absolute() && !is_url;
    let source = if relative && !root.is_empty() {
        joined = Path::new(root).join(source).to_string_lossy().into_owned();
        &joined
    } else {
        source
    };
    match revalidate_source(source, Some(last_verified_at), now, cache) {
        Freshness::Fresh => Some(1.0),
        Freshness::Stale => Some(0.0),
        Freshness::Missing | Freshness::Unknown => None,
    }
}

/// How precisely a source of this kind can be quoted.
fn specificity(document: &Document) -> f64 {
    let filled = |value: &Option<String>| value.as_deref().is_some_and(|v| !v.is_empty());
    let has_source = filled(&document.source_id);
    match document.source_kind.as_deref().unwrap_or_default() {
        kind if LITERAL_KINDS.contains(&kind) && has_source => 1.0,
        _ if filled(&document.support_span) && has_source => 0.9,
        kind if DOCUMENT_KINDS.contains(&kind) && has_source => 0.75,
        kind if MEDIA_KINDS.contains(&kind) && has_source => 0.50,
        "user_assertion" => 0.45,
        _ => 0.60,
    }
}

impl Labels {
    pub fn item(
        self,
        document: &Document,
        relevance: f64,
        max_chars: i64,
        prefer_raw: bool,
    ) -> Item {
        let source = document.source_id.clone().filter(|s| !s.is_empty());
        let mut citations: Vec<String> = source.iter().cloned().collect();
        citations.push(format!("gene:{}", document.gene_id));
        Item {
            kind: "gene",
            gene_id: document.gene_id.clone(),
            claim_id: None,
            title: title(document),
            content: shortened(document, max_chars, prefer_raw),
            relevance_score: relevance,
            live_truth_score: self.live_truth,
            // An empty source stays one here, but is no identity.
            source_id: document.source_id.clone(),
            source_kind: document.source_kind.clone(),
            document_id: source,
            volatility_class: self.volatility_class,
            authority_class: self.authority_class,
            last_verified_at: self.last_verified_at,
            status: self.status,
            citations,
        }
    }
}

fn title(document: &Document) -> String {
    let source = document.source_id.as_deref().unwrap_or_default();
    if !source.is_empty() {
        file_name(source).unwrap_or(source).to_string()
    } else if !document.summary.is_empty() {
        char_prefix(&document.summary, 80).to_string()
    } else {
        document.gene_id.clone()
    }
}

/// `PurePath(source).name`, by the rules of the system this runs on.
fn file_name(source: &str) -> Option<&str> {
    let is_separator = |c: char| c == '/' || (cfg!(windows) && c == '\\');
    let mut rest = source;
    let mut skip = 0;
    if cfg!(windows) {
        let mut start = source.chars();
        let (first, second) = (start.next(), start.next());
        if second == Some(':') {
            rest = start.as_str();
        } else if first.is_some_and(is_separator) && second.is_some_and(is_separator) {
            skip = 2; // the host and the share
        }
    }
    let parts = rest.split(is_separator);
    let parts = parts.filter(|p| !p.is_empty() && *p != ".").skip(skip);
    parts.last()
}

/// The summary or the text, cut to `max_chars`.
fn shortened(document: &Document, max_chars: i64, prefer_raw: bool) -> String {
    let (first, second) = if prefer_raw {
        (&document.content, &document.complement)
    } else {
        (&document.complement, &document.content)
    };
    let text = pytext::strip(if first.is_empty() { second } else { first });
    if char_len(text) as i64 <= max_chars {
        return text.to_string();
    }
    let keep = max_chars.saturating_sub(3).max(1) as usize;
    format!("{}...", char_prefix(text, keep))
}

// -- Building ----------------------------------------------------------------

/// `build_context_packet`
pub fn build_packet(
    reader: &Reader<'_>,
    request: &PacketRequest<'_>,
    config: &Config,
    now: f64,
    cache: &MtimeCache,
    mut dump: Option<&mut StageDump>,
) -> Result<Packet, EngineError> {
    let budget = &config.budget;
    let full_text = budget.full_text_delivery && request.max_item_chars.is_none();
    let raw = request.raw || full_text;
    let max_chars = request.max_item_chars.unwrap_or(match (full_text, raw) {
        (true, _) => i64::MAX,
        (false, true) => 48_000,
        (false, false) => 280,
    });

    let (domains, entities) = signals::extract_for_packet(&config.sought(request.query));
    if let Some(dump) = dump.as_deref_mut() {
        let value = json!({"domains": domains, "entities": entities});
        dump.put("signals", value);
    }
    let mut texts = vec![request.query];
    texts.extend(new_wordings(request.query, request.rephrasings));
    // The few keywords a packet searches for are not what a rephrasing was
    // written for: with one, all are searched for as for an answer.
    let as_answer: Vec<Wording<'_>> = texts
        .iter()
        .filter(|_| texts.len() > 1)
        .map(|text| Wording::new(text, None, config))
        .collect();
    let mut wordings: Vec<_> = as_answer
        .iter()
        .map(|wording| wording.request(request.max_genes, request.party, config))
        .collect();
    if wordings.is_empty() {
        wordings.push(RetrieveRequest {
            // No query text here, so there is no rerank and no title weight.
            query: None,
            domains: &domains,
            entities: &entities,
            max_genes: request.max_genes,
            party: request.party,
            // Empty: as `rerank_combinator` says.
            combinator: Some(config.retrieval.packet_combinator.as_str()).filter(|c| !c.is_empty()),
            rerank: None,
            links: Links::Direct,
        });
    }
    let found = retrieve_merged(reader, &wordings, &texts, config, now, dump.as_deref_mut())?;
    let (documents, scores) = (found.documents, found.scores);
    // Judged by the rule for the kind of search it was.
    let way = match as_answer.is_empty() {
        true => Way::Packet,
        false => Way::Context,
    };
    let mut matched = found.matched;
    matched.read_own(reader, &config.sought(request.query), config, way, now)?;

    let seeds: Vec<&Document> = documents.iter().collect();
    let (folder, file) = coordinate_signals(request.query, &seeds);
    let coordinate = coordinate_confidence((folder, file));
    let judging = Judging {
        task: request.task,
        now,
        coordinate,
        file_coverage: file,
        by_source: config.context.freshness_basis == "source",
    };
    let mut packet = Packet {
        task_type: request.task.to_string(),
        query: request.query.to_string(),
        verified: Vec::new(),
        stale_risk: Vec::new(),
        companions: Vec::new(),
        contradictions: Vec::new(),
        refresh_targets: Vec::new(),
        working_set_id: None,
        notes: notes(folder, file, coordinate),
        know: None,
        miss: None,
        coordinate_confidence: coordinate,
        file_coverage: file,
        delivery: None,
        matched,
    };
    let label = |document: &Document, relevance: f64| {
        let labels = judging.labels(document, cache);
        let mut item = labels.item(document, relevance, max_chars, raw);
        if full_text {
            item.content = document.content.clone();
        }
        item
    };
    for document in &documents {
        let relevance = scores.get(&document.gene_id).copied().unwrap_or(0.0);
        let item = label(document, relevance);
        packet.refresh_targets.extend(judging.refresh_target(&item));
        if item.status == "verified" {
            packet.verified.push(item);
        } else {
            packet.stale_risk.push(item);
        }
    }
    // The most trusted first; among the doubtful, the worst first.
    packet.verified.sort_by(|a, b| falling(trust(b), trust(a)));
    packet.stale_risk.sort_by(|a, b| {
        let worst = |i: &Item| i.status == "needs_refresh";
        worst(b)
            .cmp(&worst(a))
            .then_with(|| falling(trust(b), trust(a)))
    });
    sort_targets(&mut packet.refresh_targets);

    if full_text && budget.companion_chunks > 0 {
        let sources = documents_from(reader, &documents, request.party, now)?;
        let max = budget.companion_chunks as usize;
        rank_companions(request.query, &seeds, sources, max, |document| {
            let item = label(document, 0.0);
            let target = judging.refresh_target(&item);
            let targets = packet.refresh_targets.len();
            packet.companions.push(item);
            packet.refresh_targets.extend(target);
            let fits = packet.fits(config);
            if !fits {
                packet.companions.pop();
                packet.refresh_targets.truncate(targets);
            }
            fits
        });
        sort_targets(&mut packet.refresh_targets);
    }

    let known = known(reader, config, way, &packet.matched, &seeds);
    let verdict = decide_for_packet(&packet, request.query, &seeds, &scores, config, known);
    packet.set_verdict(verdict);
    let ids = packet.item_ids();
    let pool_size = scores.len().max(documents.len());
    let capped = documents.len() >= request.max_genes.max(1) && pool_size > documents.len();
    packet.delivery = Some(Delivery {
        pool_size,
        delivered_count: ids.len(),
        delivered_gene_ids: ids,
        cap_binding: if capped { "assembly_cap" } else { "none" },
    });

    if budget.full_text_delivery {
        fit(&mut packet, request.query, seeds, scores, config, known)?;
    }
    let is_estimated = |know: &KnowBlock| know.basis == Some(Basis::Estimated);
    if packet.know.as_ref().is_some_and(is_estimated) {
        packet.notes.push(ESTIMATED.into());
    }
    if let Some(dump) = dump {
        let items = packet
            .items()
            .map(|i| json!([i.gene_id, i.status, i.relevance_score, i.live_truth_score]));
        dump.put("items", items.collect());
        let verdict = match (&packet.know, &packet.miss) {
            (Some(know), _) => json!(know),
            (None, miss) => json!(miss),
        };
        dump.put("know", verdict);
    }
    Ok(packet)
}

fn trust(item: &Item) -> (f64, f64) {
    (item.live_truth_score, item.relevance_score)
}

fn falling(a: (f64, f64), b: (f64, f64)) -> Ordering {
    a.partial_cmp(&b).unwrap_or(Ordering::Equal)
}

fn sort_targets(targets: &mut [RefreshTarget]) {
    targets.sort_by(|a, b| {
        let order = b.priority.partial_cmp(&a.priority);
        order.unwrap_or(Ordering::Equal)
    });
}

/// For agents that read a packet as text, or only whether something was found.
const ESTIMATED: &str = "know is this store's own estimate; nobody has checked it. Name the \
                         source, and verify what matters";

fn notes(folder: f64, file: f64, coordinate: f64) -> Vec<String> {
    let short = |x: f64| fmt_fixed(x, 2);
    let mut notes = vec!["source_index unavailable; using gene-local metadata only".to_string()];
    if coordinate < COORDINATE_FLOOR {
        notes.push(format!(
            "coordinate_confidence={} below {} floor (folder={}, file={}) — retrieval may not \
             have located the right coordinate region",
            short(coordinate),
            short(COORDINATE_FLOOR),
            short(folder),
            short(file)
        ));
    } else if file < FILE_FLOOR {
        notes.push(format!(
            "file_coverage={} below {} floor (folder={}) — delivered set is in the right folder \
             but no filenames match the queried concept",
            short(file),
            short(FILE_FLOOR),
            short(folder)
        ));
    }
    notes
}

/// Removes whole items until the packet fits: companions first, then the last
/// of the primary ones.
fn fit(
    packet: &mut Packet,
    query: &str,
    mut documents: Vec<&Document>,
    mut scores: IndexMap<String, f64>,
    config: &Config,
    known: Option<Known>,
) -> Result<(), EngineError> {
    let all = documents.len();
    while !packet.fits(config) {
        if packet.companions.pop().is_none() {
            let removed = packet.stale_risk.pop().or_else(|| packet.verified.pop());
            let removed = removed.ok_or(EngineError::PacketTooSmall)?;
            // It may be the one the verdict points at, so decide again.
            documents.retain(|d| d.gene_id != removed.gene_id);
            scores.shift_remove(&removed.gene_id);
            // Only the whole answer was rated.
            let known = known.filter(|_| documents.len() == all);
            let verdict = decide_for_packet(packet, query, &documents, &scores, config, known);
            packet.set_verdict(verdict);
        }
        let left: HashSet<String> = packet.items().filter_map(|i| i.source_id.clone()).collect();
        packet
            .refresh_targets
            .retain(|t| left.contains(&t.source_id));
        let ids = packet.item_ids();
        if let Some(delivery) = &mut packet.delivery {
            delivery.delivered_count = ids.len();
            delivery.delivered_gene_ids = ids;
            delivery.cap_binding = "token_budget";
        }
    }
    Ok(())
}

/// `_attach_know_or_miss`
fn decide_for_packet(
    packet: &Packet,
    query: &str,
    documents: &[&Document],
    scores: &IndexMap<String, f64>,
    config: &Config,
    known: Option<Known>,
) -> Verdict {
    let mut items = packet.verified.iter().chain(&packet.stale_risk).peekable();
    let any = items.peek().is_some();
    let all_old = any && items.all(|i| i.status == "needs_refresh");
    let input = KnowInput {
        query,
        status: "aligned",
        delivered: documents.len(),
        scores: ScoreGap::of(scores),
        coordinate: Some(packet.coordinate_confidence),
        freshness_min: None,
        top_source: documents.first().and_then(|d| d.source_id.as_deref()),
        freshness: if all_old {
            Freshness::Stale
        } else {
            Freshness::Unknown
        },
        successor: None,
    };
    let mut verdict = decide_with(&input, &config.know, known);
    if let Verdict::Know(know) = &mut verdict {
        if any && packet.verified.is_empty() {
            // Nothing here is known to be fresh: a pointer, not a promise.
            know.soft_stale = true;
            know.confidence = know.confidence.min(config.know.emit_floor);
        }
    }
    verdict
}
