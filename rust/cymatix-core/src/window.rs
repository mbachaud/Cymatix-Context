//! One question from start to finished text (`_build_context_impl`):
//! understand, retrieve, refine, size, assemble.

use indexmap::IndexMap;
use serde_json::{json, Value};

use crate::assemble::{assemble, decoder_prompt, no_match, sha256_hex, wants_slate, AssembleInput};
use crate::budget::{apply_budget, Budgeted};
use crate::config::Config;
use crate::delivery;
use crate::document::Document;
use crate::dump::StageDump;
use crate::health::Health;
use crate::learning::{harmonic_weights, Weight};
use crate::merge::new_wordings;
use crate::pytext::{self, char_len, estimate_tokens};
use crate::recent::Stages;
use crate::refine::{follow_topic, peak_width, refine};
use crate::retrieve::{retrieve_merged, RetrieveRequest};
use crate::signals;
use crate::store::{Reader, StoreError};
use crate::tcm::{topic_of, Snapshot, Topic};
use crate::tiers::{Contributions, Links};

#[derive(Default)]
pub struct WindowRequest<'a> {
    pub query: &'a str,
    /// Other wordings of it, searched for as well.
    pub rephrasings: &'a [String],
    /// The caller's open project and files.
    pub session_context: Option<&'a Value>,
    pub party: Option<&'a str>,
    /// `generic`, `small_moe` or `frontier`
    pub caller_class: &'a str,
    /// At most about this many documents, instead of the configured number.
    pub max_genes: Option<usize>,
    /// A prompt the caller asked for by name.
    pub decoder: Option<&'a str>,
    /// The model that will read the answer.
    pub model: Option<&'a str>,
    /// The store may learn from this question.
    pub learns: bool,
    /// What the session has been about so far.
    pub topic: Option<&'a Snapshot>,
    /// There is a session that will move on with this question.
    pub has_session: bool,
    /// The session whose earlier documents are left out.
    pub delivery_session: Option<&'a str>,
    /// Where the parts of the work are timed.
    pub stages: Option<&'a Stages>,
}

/// What was delivered out of how much, and what set the limit.
pub struct Delivery {
    pub pool_size: usize,
    /// `none`, `assembly_cap` or `token_budget`
    pub cap_binding: &'static str,
}

pub struct Window {
    pub text: String,
    pub decoder_prompt: String,
    pub gene_ids: Vec<String>,
    pub documents: Vec<Document>,
    pub est_tokens: i64,
    pub compression_ratio: f64,
    pub health: Health,
    pub budget_tier: &'static str,
    pub budget_tokens_est: i64,
    pub has_slate: bool,
    /// `None` when no document was chosen.
    pub delivery: Option<Delivery>,
    /// The final score of everything that was ranked.
    pub scores: IndexMap<String, f64>,
    pub contrib: Contributions,
    /// How many documents the searches found; `None` when they found none.
    pub pool_total: Option<usize>,
    /// What the store learns from; `None` when it may not, or when there is
    /// nothing to learn.
    pub lesson: Option<Lesson>,
    /// What each candidate is about, when there is a session to follow it.
    pub topics: Vec<Topic>,
    /// The documents this answer sends to its session for the first time.
    pub new_deliveries: Vec<delivery::Delivery>,
}

/// Every candidate for the answer, delivered or not, best first.
pub struct Lesson {
    pub gene_ids: Vec<String>,
    pub weights: Vec<Weight>,
}

pub fn build_window(
    reader: &Reader<'_>,
    request: &WindowRequest<'_>,
    config: &Config,
    now: f64,
    mut dump: Option<&mut StageDump>,
) -> Result<Window, StoreError> {
    let window = build(reader, request, config, now, dump.as_deref_mut())?;
    if let Some(dump) = dump {
        dump.put(
            "packet",
            json!({
                "text_sha256": sha256_hex(&window.text),
                "chars": char_len(&window.text),
                "gene_ids": window.gene_ids,
                "est_tokens": window.est_tokens,
            }),
        );
    }
    Ok(window)
}

fn build(
    reader: &Reader<'_>,
    request: &WindowRequest<'_>,
    config: &Config,
    now: f64,
    mut dump: Option<&mut StageDump>,
) -> Result<Window, StoreError> {
    let mut note = |stage: &str, value: Value| {
        if let Some(dump) = dump.as_deref_mut() {
            dump.put(stage, value);
        }
    };
    let ended = |stage: &'static str| {
        if let Some(stages) = request.stages {
            stages.done(stage);
        }
    };
    let query = request.query;
    let class = config.classifier.enabled.then(|| signals::classify(query));
    ended("classify");
    if let Some(c) = &class {
        let value = json!({"cls": c.cls, "cap": c.cap, "decoder": c.decoder});
        note("classify", value);
    }

    let canonical = config.budget.wire_format == "canonical";
    let default_prompt = decoder_prompt(&config.budget.decoder_mode, canonical)
        .or_else(|| decoder_prompt("full", canonical))
        .expect("the full prompt exists");
    let asked = request
        .decoder
        .and_then(|mode| decoder_prompt(mode, canonical));
    let by_class = class
        .as_ref()
        .and_then(|c| signals::decoder_mode(c.cls, request.caller_class))
        .and_then(|mode| decoder_prompt(mode, canonical));
    let prompt = asked.or(by_class).unwrap_or(default_prompt);

    // What is searched for. The answer still goes by the question as asked.
    let sought = config.sought(query);
    let (domains, entities) = signals::extract(&sought);
    let entities = signals::with_session_context(entities, request.session_context);
    note("signals", json!({"domains": domains, "entities": entities}));
    ended("extract");

    let r = &config.retrieval;
    let name = class.as_ref().map(|c| c.cls);
    let configured = config.budget.max_genes_per_turn.max(0) as usize;
    let max_genes = request.max_genes.unwrap_or(configured);
    let retrieval = |sought, domains, entities, name: Option<&str>| RetrieveRequest {
        query: Some(sought),
        domains,
        entities,
        max_genes,
        party: request.party,
        combinator: name
            .and_then(|c| r.rerank_combinator_by_class.get(c))
            .map(String::as_str),
        rerank: name.and_then(|c| {
            let switches = &r.rerank_enabled_by_class;
            switches.get(c).or_else(|| switches.get("default")).copied()
        }),
        links: Links::Direct,
    };
    let asked = retrieval(&sought, &domains, &entities, name);
    let mut texts = vec![query];
    texts.extend(new_wordings(query, request.rephrasings));
    let others: Vec<_> = texts[1..]
        .iter()
        .map(|text| {
            let class = config
                .classifier
                .enabled
                .then(|| signals::classify(text).cls);
            let sought = config.sought(text);
            let (domains, entities) = signals::extract(&sought);
            let entities = signals::with_session_context(entities, request.session_context);
            (sought, domains, entities, class)
        })
        .collect();
    let mut wordings = vec![asked];
    for (sought, domains, entities, class) in &others {
        wordings.push(retrieval(sought, domains, entities, *class));
    }
    let found = retrieve_merged(reader, &wordings, &texts, config, now, dump.as_deref_mut())?;
    ended("express");
    let (mut scores, contrib) = (found.scores, found.contrib);
    let pool_total = Some(found.pool_total).filter(|n| *n > 0);
    let bare = |text: String, health: Health, tier, scores, contrib| Window {
        text,
        decoder_prompt: prompt.to_string(),
        gene_ids: Vec::new(),
        documents: Vec::new(),
        est_tokens: estimate_tokens(prompt),
        compression_ratio: 1.0,
        health,
        budget_tier: tier,
        budget_tokens_est: 15_000,
        has_slate: false,
        delivery: None,
        scores,
        contrib,
        pool_total,
        lesson: None,
        topics: Vec::new(),
        new_deliveries: Vec::new(),
    };
    if found.documents.is_empty() {
        let total = reader.corpus_size()?;
        let (reason, status) = if total > 0 {
            ("denatured", "denatured")
        } else {
            ("no_promoter_match", "sparse")
        };
        let health = Health::empty(total, status);
        return Ok(bare(no_match(reason), health, "broad", scores, contrib));
    }

    let documents = refine(
        reader,
        &sought,
        found.documents,
        &mut scores,
        max_genes,
        config,
    )?;
    let documents = match request.topic {
        Some(topic) => follow_topic(documents, &scores, topic, config),
        None => documents,
    };
    ended("rerank");
    if let Some(dump) = dump.as_deref_mut() {
        let pairs = documents.iter().map(|d| {
            let score = scores.get(&d.gene_id).copied().unwrap_or(0.0);
            (d.gene_id.as_str(), score)
        });
        dump.put_pairs("refined", pairs);
    }

    let budgeted = apply_budget(
        documents,
        &scores,
        class.as_ref(),
        request.caller_class,
        config,
    );
    let kept = match budgeted {
        Budgeted::Keep(kept) => kept,
        Budgeted::Abstain { .. } => {
            if let Some(dump) = dump {
                let value = json!({"tier": "abstain", "abstain": true, "gene_ids": []});
                dump.put("budget", value);
            }
            let health = Health::empty(reader.corpus_size()?, "abstain");
            return Ok(bare(
                no_match("abstain"),
                health,
                "abstain",
                scores,
                contrib,
            ));
        }
    };
    if let Some(dump) = dump.as_deref_mut() {
        let ids: Vec<_> = kept.documents.iter().map(|d| &d.gene_id).collect();
        let value = json!({"tier": kept.tier, "abstain": false, "gene_ids": ids});
        dump.put("budget", value);
    }

    let lesson = request.learns.then(|| Lesson {
        gene_ids: kept.documents.iter().map(|d| d.gene_id.clone()).collect(),
        weights: match config.cymatics.enabled && config.cymatics.harmonic_links {
            true => harmonic_weights(&kept.documents, peak_width(config)),
            false => Vec::new(),
        },
    });
    let topics = match request.has_session {
        true => kept.documents.iter().map(topic_of).collect(),
        false => Vec::new(),
    };

    let use_slate = match request.caller_class {
        "small_moe" => true,
        "frontier" => false,
        _ => server_wants_slate(config) || request.model.is_some_and(wants_slate),
    };
    let input = AssembleInput {
        documents: kept.documents,
        query,
        domains: &domains,
        entities: &entities,
        scores: &scores,
        contrib: &contrib,
        caller_class: request.caller_class,
        prompt,
        use_slate,
        party: request.party,
        session: request.delivery_session,
        now,
        stages: request.stages,
    };
    let done = assemble(reader, input, config, dump)?;
    let count = done.documents.len();
    if let Some(stages) = request.stages {
        let delivered = [
            ("delivered_chunks".into(), count.into()),
            ("delivered_chars".into(), char_len(&done.text).into()),
        ];
        stages.done_with("assemble", delivered.into_iter().collect());
    }
    let cap_binding = if done.evicted > 0 {
        "token_budget"
    } else if kept.applied_cap == Some(count) && kept.pool_size > count {
        "assembly_cap"
    } else {
        "none"
    };
    Ok(Window {
        text: done.text,
        decoder_prompt: done.decoder_prompt,
        gene_ids: done.documents.iter().map(|d| d.gene_id.clone()).collect(),
        documents: done.documents,
        est_tokens: done.est_tokens,
        compression_ratio: done.compression_ratio,
        health: done.health,
        budget_tier: kept.tier,
        budget_tokens_est: kept.tokens_est,
        has_slate: done.has_slate,
        delivery: Some(Delivery {
            pool_size: kept.pool_size,
            cap_binding,
        }),
        scores,
        contrib,
        pool_total,
        lesson,
        topics,
        new_deliveries: done.new_deliveries,
    })
}

/// Python looks at its own LLM here. Ours is always off, under the name
/// "disabled", which `[budget] decoder_mode_overrides` can still match.
fn server_wants_slate(config: &Config) -> bool {
    let overrides = &config.budget.decoder_mode_overrides;
    let matching = overrides
        .iter()
        .find(|(part, _)| "disabled".contains(&pytext::lower(part)));
    matching.is_some_and(|(_, class)| class == "moe" || class == "small")
}
