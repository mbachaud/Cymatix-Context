//! `cymatix.toml` and the environment, loaded with Python's rules.
//!
//! Section and field names are Python's (`cymatix_context/config.py`), so the
//! two can be compared field by field. Sections that only later phases read
//! (`[telemetry]`, `[vault]` and so on) are recognised but not kept.

use std::borrow::Cow;
use std::fmt;
use std::path::Path;
use std::time::Duration;

use indexmap::IndexMap;
use serde::Serialize;
use toml::{Table, Value};

use crate::know_own::Own;
use crate::{pytext, schema, signals};

pub mod reference;

type Env<'a> = &'a dyn Fn(&str) -> Option<String>;

#[derive(Debug, Clone, PartialEq)]
pub enum ConfigError {
    /// Python refuses this value too.
    Invalid(String),
    /// Python has these switches; this version does not have them yet.
    Unsupported(Vec<String>),
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(message) => f.write_str(message),
            Self::Unsupported(keys) => write!(
                f,
                "this version of Cymatix does not have these, so turn them off: {}",
                keys.join(", ")
            ),
        }
    }
}

impl std::error::Error for ConfigError {}

/// A request named a profile that cannot be used.
#[derive(Debug, Clone, PartialEq)]
pub struct ProfileError {
    message: String,
    /// The names that would have worked, sorted.
    pub allowed: Vec<String>,
}

impl fmt::Display for ProfileError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ProfileError {}

// -- Reading values ---------------------------------------------------------

/// Name, type and meaning of each key of a section.
pub(crate) type About = &'static [(&'static str, &'static str, &'static str)];

/// How one field reads its TOML value.
trait Field: Sized {
    /// What it is called in the reference of the settings.
    const NAME: &'static str;

    /// As the section loaders do: `bool(x)`, `int(x)`, `float(x)`, `str(x)`.
    fn convert(value: &Value) -> Result<Self, String>;

    /// As retrieval profiles do: the value must already have the right type.
    fn exact(value: &Value) -> Result<Self, String>;
}

fn wrong(expected: &str, value: &Value) -> String {
    format!("must be {expected}, got {value}")
}

impl Field for bool {
    const NAME: &'static str = "on or off";

    fn convert(value: &Value) -> Result<Self, String> {
        Ok(match value {
            Value::Boolean(b) => *b,
            Value::Integer(i) => *i != 0,
            Value::Float(x) => *x != 0.0,
            Value::String(s) => !s.is_empty(),
            Value::Array(items) => !items.is_empty(),
            Value::Table(table) => !table.is_empty(),
            Value::Datetime(_) => true,
        })
    }
    fn exact(value: &Value) -> Result<Self, String> {
        value.as_bool().ok_or_else(|| wrong("a bool", value))
    }
}

impl Field for i64 {
    const NAME: &'static str = "whole number";

    fn convert(value: &Value) -> Result<Self, String> {
        match value {
            Value::Boolean(b) => Some(*b as i64),
            Value::Integer(i) => Some(*i),
            Value::Float(x) if x.is_finite() => Some(x.trunc() as i64),
            Value::String(s) => pytext::parse_int(s),
            _ => None,
        }
        .ok_or_else(|| wrong("a whole number", value))
    }
    fn exact(value: &Value) -> Result<Self, String> {
        value.as_integer().ok_or_else(|| wrong("an int", value))
    }
}

impl Field for f64 {
    const NAME: &'static str = "number";

    fn convert(value: &Value) -> Result<Self, String> {
        match value {
            Value::Boolean(b) => Some(*b as u8 as f64),
            Value::Integer(i) => Some(*i as f64),
            Value::Float(x) => Some(*x),
            Value::String(s) => pytext::parse_float(s),
            _ => None,
        }
        .ok_or_else(|| wrong("a number", value))
    }
    fn exact(value: &Value) -> Result<Self, String> {
        match value {
            Value::Integer(i) => Ok(*i as f64),
            Value::Float(x) => Ok(*x),
            _ => Err(wrong("a number", value)),
        }
    }
}

impl Field for String {
    const NAME: &'static str = "text";

    fn convert(value: &Value) -> Result<Self, String> {
        Ok(match value {
            Value::String(s) => s.clone(),
            Value::Boolean(true) => "True".into(),
            Value::Boolean(false) => "False".into(),
            Value::Float(x) if x.is_finite() => pytext::repr_f64(*x),
            other => other.to_string(),
        })
    }
    fn exact(value: &Value) -> Result<Self, String> {
        value
            .as_str()
            .map(str::to_string)
            .ok_or_else(|| wrong("a string", value))
    }
}

impl<T: Field> Field for Vec<T> {
    const NAME: &'static str = "list";

    fn convert(value: &Value) -> Result<Self, String> {
        let items = value.as_array().ok_or_else(|| wrong("a list", value))?;
        items.iter().map(T::convert).collect()
    }
    fn exact(value: &Value) -> Result<Self, String> {
        Self::convert(value)
    }
}

/// The values of a map are never converted: Python checks them as they are.
impl<T: Field> Field for IndexMap<String, T> {
    const NAME: &'static str = "table";

    fn convert(value: &Value) -> Result<Self, String> {
        let table = value.as_table().ok_or_else(|| wrong("a table", value))?;
        table
            .iter()
            .map(|(k, v)| match T::exact(v) {
                Ok(v) => Ok((k.clone(), v)),
                Err(e) => Err(format!("[{k}] {e}")),
            })
            .collect()
    }
    fn exact(value: &Value) -> Result<Self, String> {
        Self::convert(value)
    }
}

impl Field for Option<f64> {
    const NAME: &'static str = "number";

    fn convert(value: &Value) -> Result<Self, String> {
        f64::convert(value).map(Some)
    }
    fn exact(value: &Value) -> Result<Self, String> {
        f64::exact(value).map(Some)
    }
}

/// Declares a section: its fields, their types and their defaults.
macro_rules! section {
    ($(#[$doc:meta])* $name:ident { $($(#[doc = $about:literal])* $field:ident: $type:ty = $default:expr,)* }) => {
        $(#[$doc])*
        #[derive(Debug, Clone, PartialEq, Serialize)]
        pub struct $name { $($(#[doc = $about])* pub $field: $type,)* }

        impl Default for $name {
            fn default() -> Self {
                Self { $($field: $default,)* }
            }
        }

        impl $name {
            const KEYS: &'static [&'static str] = &[$(stringify!($field)),*];
            const ABOUT: About = &[$((stringify!($field), <$type as Field>::NAME, concat!($($about),*))),*];

            /// Takes every key the table has; the others keep their default.
            fn read(section: &str, table: &Table, warnings: &mut Vec<String>) -> Result<Self, ConfigError> {
                warn_unknown(section, table, Self::KEYS, warnings);
                let mut out = Self::default();
                $(if let Some(value) = table.get(stringify!($field)) {
                    out.$field = <$type as Field>::convert(value).map_err(|e| {
                        ConfigError::Invalid(format!("[{section}] {} {e}", stringify!($field)))
                    })?;
                })*
                Ok(out)
            }

            #[allow(dead_code)] // only the two sections profiles can change
            fn set_exact(&mut self, key: &str, value: &Value) -> Result<(), String> {
                match key {
                    $(stringify!($field) => self.$field = <$type as Field>::exact(value)?,)*
                    _ => return Err("is unknown".into()),
                }
                Ok(())
            }
        }
    };
}

fn warn_unknown(section: &str, table: &Table, known: &[&str], warnings: &mut Vec<String>) {
    let mut extra: Vec<_> = table
        .keys()
        .filter(|k| !known.contains(&k.as_str()))
        .cloned()
        .collect();
    if !extra.is_empty() {
        extra.sort();
        warnings.push(format!("Unknown keys in [{section}]: {}", extra.join(", ")));
    }
}

fn strings<const N: usize>(items: [&str; N]) -> Vec<String> {
    items.map(String::from).to_vec()
}

// -- Sections ---------------------------------------------------------------

section!(Ribosome {
    /// Rewriting of documents by a language model. Not in this version: `true` is refused.
    enabled: bool = false,
    /// No effect while `enabled` is off, like the rest of this section.
    model: String = "gemma4:e2b".into(),
    /// No effect.
    base_url: String = "http://localhost:11434".into(),
    /// No effect.
    timeout: f64 = 120.0,
    /// No effect.
    keep_alive: String = "30m".into(),
    /// No effect.
    warmup: bool = false,
    /// No effect.
    backend: String = "none".into(),
    /// No effect.
    claude_model: String = "claude-haiku-4-5-20251001".into(),
    /// No effect.
    claude_base_url: String = String::new(),
    /// No effect.
    litellm_model: String = "gemini/gemini-2.5-flash".into(),
    /// No effect.
    rerank_model_path: String = "training/models/rerank".into(),
    /// No effect.
    splice_model_path: String = "training/models/splice".into(),
    /// No effect.
    splice_threshold: f64 = 0.5,
    /// No effect.
    nli_model_path: String = "training/models/nli".into(),
    /// No effect.
    nli_splice_bonus: f64 = 0.15,
    /// No effect.
    nli_splice_penalty: f64 = 0.15,
    /// No effect.
    device: String = "auto".into(),
    /// No effect.
    query_expansion_enabled: bool = false,
    /// No effect.
    query_decomposition_enabled: bool = false,
});

section!(Budget {
    /// Tokens set aside for the instructions that come with the context.
    ribosome_tokens: i64 = 3000,
    /// Tokens the documents of one answer may take.
    expression_tokens: i64 = 7000,
    /// Give whole documents and neighbouring parts of the same file instead of trimmed ones.
    full_text_delivery: bool = false,
    /// Put each file together again and give the parts of it that match the question, in `/context`. `full_text_delivery` switches it off.
    matching_parts: bool = true,
    /// With `full_text_delivery`: how many more parts of the same file to add.
    companion_chunks: i64 = 4,
    /// With `full_text_delivery`: the most characters of one answer.
    context_max_chars: i64 = 100_000,
    /// The most documents of one answer.
    max_genes_per_turn: i64 = 12,
    /// The most entries `/fingerprint` gives when the caller names no number.
    max_fingerprints_per_turn: i64 = 40,
    /// Width of the spectrum's peaks while `[cymatics] peak_width` is unset.
    splice_aggressiveness: f64 = 0.3,
    /// How long the instructions to the model are: `full`, `condensed`, `minimal` or `none`.
    decoder_mode: String = "condensed".into(),
    /// Names in answers: `legacy` (gene, genome) or `canonical` (document, knowledge store).
    wire_format: String = "legacy".into(),
    /// Part of a model's name to `moe`, `small` or `large`, where the built-in list is wrong.
    decoder_mode_overrides: IndexMap<String, String> = IndexMap::new(),
    /// A line above each document that says how it was found.
    legibility_enabled: bool = true,
    /// The most characters of the short list of facts for small models.
    slate_char_budget: i64 = 1500,
    /// Give a document only once per session, and a pointer after that.
    session_delivery_enabled: bool = true,
    /// Escape Cymatix's own tags where a document contains them, so that none can be forged.
    neutralize_control_tags: bool = true,
    /// At least so many documents are given if they were found. 0 leaves the number to the class of the question.
    min_delivered_docs: i64 = 12,
    /// `min_delivered_docs` also holds when one result stands out.
    tier_seat_floor_enabled: bool = true,
    /// One or two documents when they answer the question for sure. Not in this version: `true` is refused.
    tight_packet_enabled: bool = false,
    /// Characters given when one result stands out clearly. 0 means three documents.
    tier_tight_chars: i64 = 0,
    /// Characters given when some results stand out. 0 means six documents.
    tier_focused_chars: i64 = 0,
    /// Characters that count as one document in the limit of a question's class. 0 counts documents.
    classifier_cap_ref_chars: i64 = 0,
    /// Say that nothing was found instead of giving weak results.
    abstain_enabled: bool = true,
    /// Trim later documents more than earlier ones. Not in this version: `true` is refused.
    foveated_enabled: bool = false,
    /// No effect.
    foveated_alpha: f64 = 1.0,
    /// No effect.
    foveated_c_min: f64 = 0.15,
    /// No effect.
    foveated_base_chars: i64 = 1000,
    /// Characters a document is trimmed to. 0 shares out the budget.
    splice_target_chars: i64 = 0,
    /// Best score over the mean from which one result stands out clearly.
    tier_tight_ratio: f64 = 3.0,
    /// Best score over the mean from which some results stand out.
    tier_focused_ratio: f64 = 1.8,
    /// Results below this part of the best score are dropped.
    tier_hard_floor_frac: f64 = 0.15,
    /// A dropped result comes back if its own score is at least this part of the lowest that was kept.
    tier_lagrange_frac: f64 = 0.7,
});

section!(Genome {
    /// The knowledge store. `CYMATIX_STORE_PATH` goes before it.
    path: String = "genomes/main/genome.db".into(),
    /// Seconds between looks for source files that have changed.
    compact_interval: f64 = 3600.0,
    /// With fewer documents a chat keeps its whole history.
    cold_start_threshold: i64 = 10,
    /// No effect.
    replicas: Vec<String> = Vec::new(),
    /// No effect.
    replica_sync_interval: i64 = 100,
    /// How safely SQLite writes: `OFF`, `NORMAL`, `FULL` or `EXTRA`.
    synchronous: String = "NORMAL".into(),
    /// Build two missing indexes in the background on a store of 50,000 documents or more.
    cover_index_autobuild: bool = true,
});

section!(Server {
    /// Address to listen on.
    host: String = "127.0.0.1".into(),
    /// Port to listen on.
    port: i64 = 11437,
    /// The model server that `/v1/chat/completions` passes chats on to.
    upstream: String = "http://localhost:11434".into(),
    /// The launcher also runs a server for benchmarks, as the lane `bench`.
    bench_enabled: bool = false,
    /// Port of that server.
    bench_port: i64 = 11439,
    /// Knowledge store of that server.
    bench_genome_path: String = "genomes/bench/bench.genome.db".into(),
    /// Seconds to wait for the model server.
    upstream_timeout: f64 = 180.0,
    /// Password for changes: `/admin`, `/ingest` and `/consolidate`. Empty asks for none.
    admin_token: String = String::new(),
    /// Folders whose stores `/admin/swap-db` may open. Empty allows all.
    swap_db_roots: Vec<String> = Vec::new(),
    /// Every request but `/health` has to sign in.
    require_auth: bool = false,
    /// The largest request. 0 sets no limit.
    max_request_bytes: i64 = 0,
    /// Requests per minute for each caller. 0 sets no limit.
    rate_limit_rpm: i64 = 0,
    /// Web pages that may ask this server.
    cors_allowed_origins: Vec<String> = Vec::new(),
    /// Names under which the server may be asked. Empty allows all.
    trusted_hosts: Vec<String> = Vec::new(),
    /// Believe the headers of a proxy in front of the server.
    trust_proxy_headers: bool = false,
});

section!(Ingestion {
    /// Who tags documents: `cpu` or `hybrid`, which is the same here.
    backend: String = "cpu".into(),
    /// `rules`. With `spacy`, which only Python had, it still tags by rules and says so.
    tagger_impl: String = "rules".into(),
    /// Build most indexes at the end of a long ingest.
    defer_indexes: bool = true,
    /// Build the search indexes beside the store after an ingest.
    build_sidecars_on_ingest: bool = true,
    /// The server renews search indexes after so many seconds without a change. 0 never does.
    sidecar_refresh_quiet_s: f64 = 30.0,
    /// How many files are read at once. 0 goes by the computer.
    ingest_workers: i64 = 0,
    /// Store tables with one space beside each cell, without the spaces that line up the columns. For text from PDF tools.
    squeeze_tables: bool = false,
    /// Removed; `true` is ignored.
    splade_enabled: bool = false,
    /// No effect.
    rerank_model: String = "cross-encoder/ms-marco-MiniLM-L-6-v2".into(),
    /// Link documents that name the same things.
    entity_graph: bool = true,
    /// A name in more documents than this links none of them. 0 sets no limit.
    entity_autolink_hub_cutoff: i64 = 200,
    /// Removed; `true` is ignored.
    dense_embed_on_ingest: bool = false,
    /// Removed; `true` is ignored.
    sema_embed_on_ingest: bool = false,
    /// Link uses of a function to where it is defined. Not in this version: `true` is refused.
    symbol_graph: bool = false,
    /// Folders after which a path is short enough to show.
    citation_path_anchors: Vec<String> = strings(["sources", "Projects"]),
    /// Patterns of more paths that are kept but not searched.
    deny_list_extra: Vec<String> = Vec::new(),
    /// Translations in `locale` folders are kept but not searched.
    locale_demotion_enabled: bool = true,
});

section!(SyncSettings {
    /// Follow changes in these folders.
    enabled: bool = false,
    /// The folders, with all below them.
    roots: Vec<String> = Vec::new(),
    /// Endings of the files to read.
    include: Vec<String> = strings([
        ".txt", ".md", ".rst", ".py", ".ts", ".js", ".json", ".toml", ".yml", ".yaml",
    ]),
    /// Names of folders to leave out.
    exclude: Vec<String> = strings([
        ".git", "node_modules", ".venv", "venv", "__pycache__", "genomes", ".claude", "dist",
        "build",
    ]),
    /// Seconds between looks at the folders.
    interval_s: f64 = 30.0,
    /// If more than this part of the files is gone at once, nothing is deleted.
    max_delete_fraction: f64 = 0.2,
    /// The most files read in one look; the rest waits for the next.
    max_files_per_pass: i64 = 200,
    /// Larger files are left out.
    max_file_bytes: i64 = 2_000_000,
});

section!(Context {
    /// Removed; `true` is ignored.
    cold_tier_enabled: bool = false,
    /// Profile of `/fingerprint` when the caller names none: `fast`, `balanced` or `quality`.
    fingerprint_mode_profile: String = "balanced".into(),
    /// What makes a document old: `clock` goes by its age, `source` by whether its file has changed.
    freshness_basis: String = "clock".into(),
});

section!(Cymatics {
    /// Compare documents by their spectrum.
    /// Sort questions into classes, which decide how many documents are given.
    enabled: bool = true,
    /// Width of a peak in the spectrum. Unset goes by `[budget] splice_aggressiveness`.
    peak_width: Option<f64> = None,
    /// Remember which documents are given together.
    harmonic_links: bool = true,
    /// `cosine`. The other one, `w1`, is not in this version and refused.
    distance_metric: String = "cosine".into(),
});

section!(Retrieval {
    /// Not in this version: `true` is refused.
    sr_enabled: bool = false,
    /// How far `/context/expand` spreads over links, 0 to 1.
    sr_gamma: f64 = 0.85,
    /// How many steps `/context/expand` takes.
    sr_k_steps: i64 = 4,
    /// No effect.
    sr_weight: f64 = 1.5,
    /// No effect.
    sr_cap: f64 = 3.0,
    /// Not in this version: `true` is refused.
    ray_trace_theta: bool = false,
    /// No effect.
    theta_weight: f64 = 1.0,
    /// Not in this version: `true` is refused.
    seeded_edges_enabled: bool = false,
    /// The most definitions added for a store that has links between functions. 0 adds none.
    symbol_expansion_cap: i64 = 8,
    /// A file whose name is in the question counts more.
    filename_anchor_enabled: bool = true,
    /// How much more.
    filename_anchor_weight: f64 = 4.0,
    /// Keep only what the text search ranks high.
    bm25_shortlist_enabled: bool = true,
    /// How many of it.
    bm25_shortlist_size: i64 = 50,
    /// Not in this version: `true` is refused.
    bm25_prefilter_enabled: bool = false,
    /// No effect.
    bm25_prefilter_size: i64 = 200,
    /// How many results of the text search are looked at. 0 goes by the number of documents wanted.
    fts5_candidate_depth: i64 = 0,
    /// Not in this version: `true` is refused.
    entity_graph_retrieval_enabled: bool = false,
    /// Removed; `true` is ignored.
    dense_embedding_enabled: bool = false,
    /// `rrf`. The other one, `additive`, was removed and is ignored.
    fusion_mode: String = "rrf".into(),
    /// How rankings are merged: a smaller number favours the top of each.
    rrf_k: i64 = 20,
    /// Not in this version: `true` is refused.
    rrf_gate_enabled: bool = false,
    /// No effect.
    rrf_gate_top_m: i64 = 0,
    /// No effect.
    rrf_gate_min_score: f64 = 0.0,
    /// Removed; `true` is ignored.
    cover_walk_enabled: bool = false,
    /// How reranking changes the order: `additive`, `fused_tier`, `eps_band`, `eps_band_coverage` or `off`.
    rerank_combinator: String = "additive".into(),
    /// `eps_band`: results this close to the best count as equal.
    rerank_band_delta: f64 = 0.05,
    /// `fused_tier`: how much reranking counts.
    rerank_tier_weight: f64 = 1.0,
    /// `rerank_combinator` for each class of question.
    rerank_combinator_by_class: IndexMap<String, String> = QUERY_CLASSES
        .iter()
        .map(|class| (class.to_string(), "eps_band".to_string()))
        .collect(),
    /// `scale_relative` or `off`.
    blend_mode: String = "scale_relative".into(),
    /// How much the text search counts.
    fts5_weight: f64 = 12.0,
    /// How much a tag counts that is in the question.
    tag_exact_weight: f64 = 1.0,
    /// How much a tag counts that begins like a word of the question.
    tag_prefix_weight: f64 = 0.5,
    /// Not in this version: `true` is refused.
    tag_idf_enabled: bool = false,
    /// Not in this version: anything but 0 is refused.
    tag_df_cap: f64 = 0.0,
    /// How much rare words of the question count.
    lex_anchor_weight: f64 = 0.75,
    /// How much links between results count.
    harmonic_weight: f64 = 1.0,
    /// Not in this version: `true` is refused.
    harmonic_batching_enabled: bool = false,
    /// No effect.
    entity_graph_weight: f64 = 0.5,
    /// Removed; `true` is ignored.
    pki_enabled: bool = false,
    /// No effect.
    shard_fetch_multiplier: f64 = 2.0,
    /// No effect.
    shard_fetch_scale_with_shards: bool = false,
    /// No effect.
    coact_reserved_slots: i64 = 0,
    /// No effect.
    coact_link_boost: f64 = 0.5,
    /// No effect.
    doc_type_boost_mode: String = "additive".into(),
    /// Not in this version: `true` is refused.
    authority_path_selectivity: bool = false,
    /// Reorder the first results by how much of the question they cover.
    rerank_enabled: bool = true,
    /// How many results are reordered.
    rerank_depth: i64 = 50,
    /// `coverage`. A model's name is refused.
    rerank_model: String = "coverage".into(),
    /// Not in this version: anything but `[]` is refused.
    rerank_cascade_depths: Vec<i64> = Vec::new(),
    /// No effect.
    rerank_cascade_tau: f64 = 3.6,
    /// No effect.
    rerank_pair_text: String = "summary".into(),
    /// Not in this version: `true` is refused.
    filing_scope_enabled: bool = false,
    /// From how many words a question is long for `long_query_fts5_fallback`.
    long_query_fts5_min_terms: i64 = 10,
    /// Ask SQLite instead of the search index for long questions. Slower.
    long_query_fts5_fallback: bool = false,
    /// How much the first line of a long text counts on top. 0 is off.
    query_title_weight: f64 = 3.0,
    /// From how many different words a text is long for `query_title_weight`.
    query_title_min_terms: i64 = 24,
    /// Also search for `2018` when a question says `FY2018`, `FY'18` or `FY18`.
    fiscal_year_terms: bool = false,
    /// How packets are ranked: `eps_band`, `additive` (the order up to 0.15.0), or empty for that of `rerank_combinator`.
    packet_combinator: String = "eps_band".into(),
    /// Look inside the report a question names by owner and year.
    filing_search_enabled: bool = false,
    /// A question marks the documents it found as used and links them, which changes later answers.
    learn_from_questions: bool = false,
    /// Form of the search index: `v2`, or `v1` for that of older versions. Counts when it is built.
    tantivy_schema: String = "v2".into(),
    /// How much a word counts as it is written.
    tantivy_exact_boost: f64 = 1.0,
    /// How much another form of the word counts.
    tantivy_stem_boost: f64 = 1.0,
    /// How much a word in the path counts.
    tantivy_meta_boost: f64 = 1.0,
    /// `rerank_enabled` for each class of question.
    rerank_enabled_by_class: IndexMap<String, bool> = IndexMap::new(),
});

section!(AbstainFloors {
    /// Below this best score nothing was found.
    abstain_top: f64 = 2.5,
    /// From this score on some results can stand out.
    focused_top: f64 = 2.5,
    /// From this score on one result can stand out clearly.
    tight_top: f64 = 5.0,
    /// No effect.
    foveated_alpha: f64 = 1.0,
});

section!(Session {
    /// Whose documents a caller sees who does not say who it is.
    default_party_id: String = "default".into(),
    /// Requests of one caller within so many seconds are one session.
    synthetic_session_window_s: i64 = 300,
    /// Give callers a session who name none.
    synthetic_session_enabled: bool = true,
});

section!(SystemOne {
    /// Not in this version: `true` is refused.
    enabled: bool = false,
    /// No effect.
    url: String = "https://api.typesafe.ai/v1/systemone".into(),
    /// No effect.
    model: String = "jev-latest".into(),
    /// No effect.
    api_key_env: String = "TYPESAFE_API_KEY".into(),
    /// No effect.
    timeout_s: f64 = 30.0,
    /// No effect.
    min_interval_s: f64 = 0.3,
    /// No effect.
    know_threshold: f64 = 0.5,
    /// No effect.
    rerank_items: bool = false,
    /// No effect.
    max_item_chars: i64 = 8000,
});

section!(
    /// Numbers for a collector. `CYMATIX_OTEL_*` wins over these where they
    /// are used, as in Python. The last four are about traces and logs, which
    /// this version does not send.
    Telemetry {
        /// Send numbers to a collector. `CYMATIX_OTEL_ENABLED` goes before it.
        enabled: bool = false,
        /// Address of the collector. `CYMATIX_OTEL_ENDPOINT` goes before it.
        endpoint: String = "localhost:4317".into(),
        /// The collector takes them without encryption.
        insecure: bool = true,
        /// No effect: this version sends no traces.
        sampler_ratio: f64 = 1.0,
        /// No effect: this version sends no traces.
        redact_query: bool = true,
        /// No effect: this version sends no logs.
        logs_enabled: bool = true,
        /// No effect: this version sends no logs.
        logs_level: String = "INFO".into(),
    }
);

section!(
    /// One more server of the launcher: an entry of `[[lanes]]`.
    Lane {
        /// Its name: small letters, digits, `-` and `_`. `stable` is the usual server.
        name: String = String::new(),
        /// Its port, which no other server has.
        port: i64 = 0,
        /// Its knowledge store, in a folder of its own.
        genome_path: String = String::new(),
        /// What it is for. Only shown.
        role: String = "custom".into(),
        /// Only for lanes that run a Python version of Cymatix: which Python.
        python_executable: String = String::new(),
        /// Only for lanes that run a Python version of Cymatix: the folder of its source.
        engine_path: String = String::new(),
        /// Another `cymatix` for this lane, such as an older or newer one. Empty means this one.
        program: String = String::new(),
        /// Its settings. Empty means `cymatix.toml` in the working folder.
        config_path: String = String::new(),
        /// Start it with the launcher.
        autostart: bool = true,
        /// `snapshot:NAME` begins with a copy of that lane's store. Empty uses the store as it is.
        genome_source: String = String::new(),
    }
);

section!(Trace {
    /// Write down for each answer how it came about, on this computer only.
    /// Sort questions into classes, which decide how many documents are given.
    enabled: bool = true,
    /// `metadata` keeps hashes and ids, `full` also texts, `off` nothing.
    level: String = "metadata".into(),
    /// The folder. Empty means `traces` beside the store.
    path: String = String::new(),
    /// Each record holds the hash of the one before, so that a change shows.
    hash_chain: bool = false,
    /// Part of the requests that is recorded, 0 to 1.
    sampler_ratio: f64 = 1.0,
    /// Begin a new file after so many bytes.
    rotate_bytes: i64 = 64 * 1024 * 1024,
});

section!(Plugins {
    /// Load plugins.
    /// Sort questions into classes, which decide how many documents are given.
    enabled: bool = true,
    /// Names of plugins to leave out.
    disabled: Vec<String> = Vec::new(),
    /// The server does not start without these.
    required: Vec<String> = Vec::new(),
    /// The folder of the plugins. Empty means the usual one.
    dir: String = String::new(),
    /// Where the Plugins page of the launcher signs in and finds plugins.
    account_base: String = "https://cymatix.tech".into(),
});

section!(Classifier {
    /// Sort questions into classes, which decide how many documents are given.
    enabled: bool = true,
});

section!(EncoderDaemon {
    /// A server that reranks with a model. Not in this version: an address is refused.
    url: String = String::new(),
});

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Abstain {
    pub mode: String,
    pub ratio_threshold: f64,
    pub ratio_threshold_rrf_norm: f64,
    pub per_class: IndexMap<String, AbstainFloors>,
}

impl Abstain {
    const ABOUT: About = &[
        (
            "mode",
            "text",
            "`global`, or `per_classifier` for the scores in `[abstain.per_class]`.",
        ),
        (
            "ratio_threshold",
            "number",
            "No effect: it belongs to `fusion_mode = \"additive\"`, which was removed.",
        ),
        (
            "ratio_threshold_rrf_norm",
            "number",
            "Best score over the others below which nothing was found.",
        ),
        (
            "per_class",
            "table",
            "A table like the one below for each class of question.",
        ),
    ];
}

impl Default for Abstain {
    fn default() -> Self {
        Self {
            mode: "global".into(),
            ratio_threshold: 1.8,
            ratio_threshold_rrf_norm: 1.5,
            per_class: IndexMap::new(),
        }
    }
}

/// `[know]`, without the "lanes" model, which is refused.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Know {
    pub emit_floor: f64,
    pub s_ref: f64,
    pub g_ref: f64,
    pub betas: Vec<f64>,
    pub calibrated_at: Option<String>,
    pub calibrated_on_n: Option<i64>,
    pub stale_after_days: i64,
    pub neutral: Option<Vec<f64>>,
    pub fitted_inputs: Option<Vec<String>>,
    pub model: String,
    /// The store finds out by itself when a match can be trusted.
    pub self_calibrate: bool,
    /// Only answers that people marked decide when it can be ([`crate::marks`]).
    pub require_marks: bool,
    /// What it found out.
    #[serde(skip)]
    pub own: Own,
}

impl Know {
    /// Whether the store itself rates its answers.
    pub fn judges_itself(&self) -> bool {
        self.self_calibrate || self.require_marks
    }
}

impl Know {
    const ABOUT: About = &[
        (
            "emit_floor",
            "number",
            "From this confidence on an answer says \"know\".",
        ),
        ("s_ref", "number", "Scale of the best score."),
        ("g_ref", "number", "Scale of its distance to the next."),
        (
            "betas",
            "list",
            "The six numbers of the formula for the confidence.",
        ),
        ("calibrated_at", "text", "When they were fitted to a store."),
        ("calibrated_on_n", "whole number", "To how many questions."),
        (
            "stale_after_days",
            "whole number",
            "After so many days an answer says that the fit is old.",
        ),
        (
            "neutral",
            "list",
            "Five values to use for what is not known about an answer.",
        ),
        (
            "fitted_inputs",
            "list",
            "What was known when the numbers were fitted.",
        ),
        (
            "model",
            "text",
            "`legacy`. The other one, `lanes`, is not in this version and refused.",
        ),
        (
            "self_calibrate",
            "on or off",
            "The store estimates from its own questions when an answer can say \"know\". Check that before you trust it.",
        ),
        (
            "require_marks",
            "on or off",
            "\"know\" only after people marked enough answers with `cymatix marks`.",
        ),
    ];
}

impl Default for Know {
    fn default() -> Self {
        Self {
            emit_floor: 0.55,
            s_ref: 1.0,
            g_ref: 0.5,
            betas: vec![-2.0, 2.0, 1.5, 0.7, 1.8, 1.5],
            calibrated_at: None,
            calibrated_on_n: None,
            stale_after_days: 30,
            neutral: None,
            fitted_inputs: None,
            model: "legacy".into(),
            self_calibrate: false,
            require_marks: false,
            own: Own::default(),
        }
    }
}

/// Where the settings came from, as `config_source()` reports it.
#[derive(Debug, Clone, PartialEq, Default, Serialize)]
pub struct Source {
    pub path: String,
    pub requested: String,
    /// `argument`, `CYMATIX_CONFIG` or `cwd`
    pub via: &'static str,
    /// `file`, `missing` or `malformed`
    pub status: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// How connections are set up. It changes speed, never answers.
#[derive(Debug, Clone, PartialEq)]
pub struct SqliteMemory {
    /// As `PRAGMA cache_size`: pages, or KiB when negative.
    pub cache_size: i64,
    /// Bytes of the file to map.
    pub mmap_size: i64,
    /// How long a write waits while another program is writing
    /// (`knowledge_store.WRITER_BUSY_MS`).
    pub writer_wait: Duration,
}

impl Default for SqliteMemory {
    fn default() -> Self {
        Self {
            cache_size: -65_536,
            mmap_size: 2 << 30,
            writer_wait: Duration::from_secs(30),
        }
    }
}

/// Which search indexes beside the store may be read. Off is for comparing:
/// SQLite then answers.
#[derive(Debug, Clone, PartialEq)]
pub struct SidecarSwitches {
    pub tantivy: bool,
    pub tagidx: bool,
}

impl Default for SidecarSwitches {
    fn default() -> Self {
        Self {
            tantivy: true,
            tagidx: true,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Default, Serialize)]
pub struct Config {
    pub ribosome: Ribosome,
    pub budget: Budget,
    pub genome: Genome,
    pub server: Server,
    pub ingestion: Ingestion,
    pub context: Context,
    pub cymatics: Cymatics,
    pub retrieval: Retrieval,
    pub abstain: Abstain,
    pub session: Session,
    pub system_one: SystemOne,
    pub classifier: Classifier,
    pub know: Know,
    pub encoder_daemon: EncoderDaemon,
    pub plugins: Plugins,
    pub telemetry: Telemetry,
    pub trace: Trace,
    pub sync: SyncSettings,
    pub lanes: Vec<Lane>,
    pub synonym_map: IndexMap<String, Vec<String>>,
    /// The profiles as they were written, to be shown.
    pub retrieval_profiles: Table,
    /// Checked at load: name, then the keys it sets.
    #[serde(skip)]
    profiles: IndexMap<String, Table>,
    #[serde(skip)]
    pub source: Source,
    #[serde(skip)]
    pub sqlite_memory: SqliteMemory,
    #[serde(skip)]
    pub sidecars: SidecarSwitches,
    #[serde(skip)]
    pub schema: schema::Options,
}

// -- Rules ------------------------------------------------------------------

/// `query_classifier.VALID_QUERY_CLASSES`
pub const QUERY_CLASSES: [&str; 5] = [
    "arithmetic",
    "factual",
    "procedural",
    "multi_hop",
    "default",
];

/// `rerank_combinators.VALID_COMBINATORS`
pub const COMBINATORS: [&str; 5] = [
    "additive",
    "fused_tier",
    "eps_band",
    "eps_band_coverage",
    "off",
];

const KNOW_INPUTS: [&str; 5] = [
    "top_score",
    "score_gap",
    "lexical_dense_agree",
    "coordinate_confidence",
    "freshness_min",
];

/// `config._KNOWN_TOP_LEVEL_SECTIONS`
const KNOWN_SECTIONS: [&str; 26] = [
    "ribosome",
    "budget",
    "genome",
    "server",
    "encoder_daemon",
    "telemetry",
    "ingestion",
    "context",
    "cymatics",
    "retrieval",
    "abstain",
    "session",
    "plr",
    "headroom",
    "classifier",
    "know",
    "hardware",
    "vault",
    "synonyms",
    "system_one",
    "mem_sync",
    "sync",
    "plugins",
    "trace",
    "retrieval_profiles",
    "lanes",
];

const SECTION_ALIASES: [(&str, &str); 2] =
    [("compressor", "ribosome"), ("knowledge_store", "genome")];
const BUDGET_ALIASES: [(&str, &str); 2] = [
    ("retrieval_tokens", "expression_tokens"),
    ("max_docs_per_turn", "max_genes_per_turn"),
];

/// `profiles.QUERY_TIME_RETRIEVAL_KEYS`
const PROFILE_RETRIEVAL_KEYS: [&str; 28] = [
    "rrf_k",
    "fts5_weight",
    "tag_exact_weight",
    "tag_prefix_weight",
    "lex_anchor_weight",
    "harmonic_weight",
    "entity_graph_weight",
    "fts5_candidate_depth",
    "filing_scope_enabled",
    "long_query_fts5_fallback",
    "long_query_fts5_min_terms",
    "query_title_weight",
    "query_title_min_terms",
    "rerank_enabled",
    "rerank_depth",
    "rerank_model",
    "rerank_pair_text",
    "rerank_cascade_depths",
    "rerank_cascade_tau",
    "rerank_combinator",
    "rerank_band_delta",
    "rerank_tier_weight",
    "tantivy_exact_boost",
    "tantivy_stem_boost",
    "tantivy_meta_boost",
    "rerank_enabled_by_class",
    "rerank_combinator_by_class",
    // Not in Python.
    "packet_combinator",
];

/// `profiles.QUERY_TIME_BUDGET_KEYS`
const PROFILE_BUDGET_KEYS: [&str; 5] = [
    "max_genes_per_turn",
    "expression_tokens",
    "min_delivered_docs",
    "tier_seat_floor_enabled",
    "tight_packet_enabled",
];

fn check(ok: bool, message: impl FnOnce() -> String) -> Result<(), ConfigError> {
    if ok {
        Ok(())
    } else {
        Err(ConfigError::Invalid(message()))
    }
}

/// The word lists Python accepts as "on" in an environment variable.
fn is_on(value: &str) -> bool {
    matches!(
        pytext::lower(pytext::strip(value)).as_str(),
        "1" | "true" | "yes" | "on"
    )
}

fn is_off(value: &str) -> bool {
    matches!(
        pytext::lower(pytext::strip(value)).as_str(),
        "0" | "false" | "off" | "no"
    )
}

/// A variable that is set and not empty, as Python's `if os.environ.get(x)`.
fn env_text(env: Env, name: &str) -> Option<String> {
    env(name).filter(|v| !v.is_empty())
}

/// Takes a number that must be above zero out of the table when it is not.
fn drop_unless_positive(
    section: &str,
    table: &mut Table,
    keys: &[&str],
    warnings: &mut Vec<String>,
) {
    for key in keys {
        if let Some(value) = table.get(*key) {
            if !f64::convert(value).is_ok_and(|x| x > 0.0 || x.is_nan()) {
                warnings.push(format!(
                    "[{section}] {key} = {value} must be a number above 0; using the default"
                ));
                table.remove(*key);
            }
        }
    }
}

impl Budget {
    fn validate(&self) -> Result<(), ConfigError> {
        check((0..=32).contains(&self.companion_chunks), || {
            "[budget] companion_chunks must be between 0 and 32".into()
        })?;
        check(!(self.matching_parts && self.full_text_delivery), || {
            "[budget] matching_parts and full_text_delivery cannot both be on".into()
        })?;
        check(self.context_max_chars >= 1, || {
            "[budget] context_max_chars must be positive".into()
        })?;
        check(
            ["legacy", "canonical"].contains(&self.wire_format.as_str()),
            || "[budget] wire_format must be 'legacy' or 'canonical'".into(),
        )?;
        for (key, value) in [
            ("min_delivered_docs", self.min_delivered_docs),
            ("classifier_cap_ref_chars", self.classifier_cap_ref_chars),
            ("tier_tight_chars", self.tier_tight_chars),
            ("tier_focused_chars", self.tier_focused_chars),
        ] {
            check(value >= 0, || {
                format!("[budget] {key} must be >= 0, got {value}")
            })?;
        }
        Ok(())
    }
}

impl Retrieval {
    fn validate(&self) -> Result<(), ConfigError> {
        let one_of = |key: &str, value: &str, allowed: &[&str]| {
            check(allowed.contains(&value), || {
                format!(
                    "[retrieval] {key} must be one of {}, got '{value}'",
                    allowed.join(", ")
                )
            })
        };
        one_of(
            "doc_type_boost_mode",
            &self.doc_type_boost_mode,
            &["additive", "rank", "off"],
        )?;
        if !self.packet_combinator.is_empty() {
            one_of("packet_combinator", &self.packet_combinator, &COMBINATORS)?;
        }
        for (class, combinator) in &self.rerank_combinator_by_class {
            one_of("rerank_combinator_by_class", class, &QUERY_CLASSES)?;
            one_of("rerank_combinator_by_class", combinator, &COMBINATORS)?;
        }
        for class in self.rerank_enabled_by_class.keys() {
            one_of("rerank_enabled_by_class", class, &QUERY_CLASSES)?;
        }
        check(self.rerank_depth >= 1, || {
            format!(
                "[retrieval] rerank_depth must be >= 1, got {}",
                self.rerank_depth
            )
        })?;
        one_of("tantivy_schema", &self.tantivy_schema, &["v1", "v2"])?;
        for (key, value) in [
            ("tantivy_exact_boost", self.tantivy_exact_boost),
            ("tantivy_stem_boost", self.tantivy_stem_boost),
            ("tantivy_meta_boost", self.tantivy_meta_boost),
            ("query_title_weight", self.query_title_weight),
        ] {
            // NaN passes, as it does in Python.
            check(value.is_nan() || value >= 0.0, || {
                format!("[retrieval] {key} must be >= 0, got {value}")
            })?;
        }
        let depths = &self.rerank_cascade_depths;
        check(
            depths.iter().all(|d| *d >= 1) && depths.windows(2).all(|w| w[0] < w[1]),
            || {
                format!("[retrieval] rerank_cascade_depths must be rising positive numbers, got {depths:?}")
            },
        )?;
        one_of(
            "rerank_pair_text",
            &self.rerank_pair_text,
            &["summary", "query_window"],
        )?;
        one_of("fusion_mode", &self.fusion_mode, &["rrf", "additive"])
    }

    /// `[retrieval]` values Python checks when it opens the store.
    fn validate_at_start(&self) -> Result<(), ConfigError> {
        check(
            COMBINATORS.contains(&self.rerank_combinator.as_str()),
            || {
                format!(
                    "[retrieval] rerank_combinator must be one of {}, got '{}'",
                    COMBINATORS.join(", "),
                    self.rerank_combinator
                )
            },
        )?;
        check(
            ["scale_relative", "off", "legacy"].contains(&self.blend_mode.as_str()),
            || {
                format!(
                    "[retrieval] blend_mode must be scale_relative or off, got '{}'",
                    self.blend_mode
                )
            },
        )?;
        check(self.rrf_gate_top_m >= 0, || {
            "[retrieval] rrf_gate_top_m must be >= 0".into()
        })
    }
}

impl SystemOne {
    fn validate(&self) -> Result<(), ConfigError> {
        check((0.0..=1.0).contains(&self.know_threshold), || {
            "[system_one] know_threshold must be in [0, 1]".into()
        })?;
        check(self.timeout_s > 0.0, || {
            "[system_one] timeout_s must be positive".into()
        })?;
        check(self.max_item_chars >= 1, || {
            "[system_one] max_item_chars must be positive".into()
        })
    }
}

impl Abstain {
    fn read(mut table: Table, warnings: &mut Vec<String>) -> Result<Self, ConfigError> {
        let mut out = Self::default();
        if let Some(mode) = table.get("mode") {
            out.mode = String::convert(mode).map_err(ConfigError::Invalid)?;
        }
        if !["global", "per_classifier"].contains(&out.mode.as_str()) {
            warnings.push(format!(
                "[abstain] mode '{}' is invalid; using 'global'",
                out.mode
            ));
            out.mode = "global".into();
        }
        let ratios = ["ratio_threshold", "ratio_threshold_rrf_norm"];
        drop_unless_positive("abstain", &mut table, &ratios, warnings);
        let ratio = |key: &str, default: f64| {
            table
                .get(key)
                .map_or(default, |v| f64::convert(v).unwrap_or(default))
        };
        out.ratio_threshold = ratio(ratios[0], out.ratio_threshold);
        out.ratio_threshold_rrf_norm = ratio(ratios[1], out.ratio_threshold_rrf_norm);
        for (class, block) in &table {
            if let (true, Value::Table(block)) = (class != "mode", block) {
                let floors = AbstainFloors::read(&format!("abstain.{class}"), block, warnings)?;
                out.per_class.insert(class.clone(), floors);
            }
        }
        check(
            out.mode == "global" || out.per_class.contains_key("default"),
            || {
                "[abstain] mode = 'per_classifier' requires an [abstain.default] block; none found"
                    .into()
            },
        )?;
        Ok(out)
    }

    /// The floors for a query class, `AbstainConfig.floors_for`.
    pub fn floors_for(&self, class: Option<&str>) -> AbstainFloors {
        if self.mode == "global" {
            return AbstainFloors::default();
        }
        class
            .and_then(|c| self.per_class.get(c))
            .or_else(|| self.per_class.get("default"))
            .cloned()
            .unwrap_or_default()
    }
}

/// `(betas, s_ref, g_ref)` of the built-in defaults and of cymatix.toml.
const SHIPPED_CALIBRATIONS: [([f64; 6], f64, f64); 2] = [
    ([-2.0, 2.0, 1.5, 0.7, 1.8, 1.5], 1.0, 0.5),
    (
        [-2.1222, -1.1442, 0.8794, 0.9407, 0.2999, 0.7979],
        4.2503,
        0.4386,
    ),
];

impl Know {
    /// Whether these are the values every install starts with. Those were
    /// fitted on score scales that are gone, so they cannot rate a match. Any
    /// other values are a calibration somebody made for their store.
    pub fn is_shipped(&self) -> bool {
        SHIPPED_CALIBRATIONS.iter().any(|(betas, s_ref, g_ref)| {
            self.betas == betas && self.s_ref == *s_ref && self.g_ref == *g_ref
        })
    }

    /// A malformed value falls back to its default: a bad calibration must
    /// never stop the server.
    fn read(table: &Table, warnings: &mut Vec<String>) -> Result<Self, ConfigError> {
        const KEYS: [&str; 17] = [
            "self_calibrate",
            "require_marks",
            "emit_floor",
            "s_ref",
            "g_ref",
            "betas",
            "calibrated_at",
            "calibrated_on_n",
            "stale_after_days",
            "neutral",
            "fitted_inputs",
            "model",
            "lanes_intercept",
            "lanes_betas",
            "lanes_platt_a",
            "lanes_platt_b",
            "lanes_ce_model",
        ];
        warn_unknown("know", table, &KEYS, warnings);
        let mut out = Self::default();
        let mut bad = |key: &str| warnings.push(format!("[know] {key} is malformed; ignoring it"));

        for (key, field) in [
            ("emit_floor", &mut out.emit_floor),
            ("s_ref", &mut out.s_ref),
            ("g_ref", &mut out.g_ref),
        ] {
            match table.get(key).map(f64::convert) {
                Some(Ok(x)) => *field = x,
                Some(Err(_)) => bad(key),
                None => {}
            }
        }
        match table.get("betas").map(Vec::<f64>::convert) {
            Some(Ok(betas)) if betas.len() == out.betas.len() => out.betas = betas,
            Some(_) => bad("betas"),
            None => {}
        }
        match table.get("stale_after_days").map(i64::convert) {
            Some(Ok(days)) if days >= 0 => out.stale_after_days = days,
            Some(_) => bad("stale_after_days"),
            None => {}
        }
        match table.get("neutral").map(Vec::<f64>::convert) {
            Some(Ok(values)) if values.len() == KNOW_INPUTS.len() => out.neutral = Some(values),
            Some(_) => bad("neutral"),
            None => {}
        }
        match table.get("fitted_inputs").map(Vec::<String>::convert) {
            Some(Ok(names))
                if !names.is_empty() && names.iter().all(|n| KNOW_INPUTS.contains(&n.as_str())) =>
            {
                out.fitted_inputs = Some(names)
            }
            Some(_) => bad("fitted_inputs"),
            None => {}
        }
        for (name, switch) in [
            ("self_calibrate", &mut out.self_calibrate),
            ("require_marks", &mut out.require_marks),
        ] {
            match table.get(name).map(bool::convert) {
                Some(Ok(on)) => *switch = on,
                Some(Err(_)) => bad(name),
                None => {}
            }
        }
        if let Some(model) = table.get("model") {
            let model = String::convert(model).map_err(ConfigError::Invalid)?;
            let model = pytext::lower(pytext::strip(&model));
            if ["legacy", "lanes"].contains(&model.as_str()) {
                out.model = model;
            } else {
                bad("model");
            }
        }
        let invalid = |e| ConfigError::Invalid(format!("[know] {e}"));
        if let Some(value) = table.get("calibrated_at") {
            out.calibrated_at = Some(String::convert(value).map_err(invalid)?);
        }
        if let Some(value) = table.get("calibrated_on_n") {
            out.calibrated_on_n = Some(i64::convert(value).map_err(invalid)?);
        }
        Ok(out)
    }
}

// -- Loading ----------------------------------------------------------------

impl Config {
    /// The question as it is searched for.
    pub(crate) fn sought<'a>(&self, query: &'a str) -> Cow<'a, str> {
        match self.retrieval.fiscal_year_terms {
            true => signals::with_fiscal_years(query),
            false => Cow::Borrowed(query),
        }
    }

    /// Finds and loads the config, and refuses switches this version lacks.
    /// Also returns warnings to log.
    ///
    /// Without `path` it takes `CYMATIX_CONFIG`, then `cymatix.toml` in the
    /// working folder. No file means the defaults.
    /// Puts back what a running server cannot change. Returns the names of
    /// those settings that differ.
    pub fn keep_fixed(&mut self, running: &Config) -> Vec<String> {
        let sections = |config: &Config| {
            serde_json::json!({
                "server": config.server,
                "sync": config.sync,
                "plugins": config.plugins,
                "telemetry": config.telemetry,
                "knowledge_store": {"path": config.genome.path},
                "ingestion": {
                    "build_sidecars_on_ingest": config.ingestion.build_sidecars_on_ingest,
                    "sidecar_refresh_quiet_s": config.ingestion.sidecar_refresh_quiet_s,
                },
            })
        };
        let (new, old) = (sections(self), sections(running));
        let mut differ = Vec::new();
        for (section, keys) in new.as_object().into_iter().flatten() {
            for (key, value) in keys.as_object().into_iter().flatten() {
                if old[section][key] != *value {
                    differ.push(format!("{section}.{key}"));
                }
            }
        }
        self.server = running.server.clone();
        self.sync = running.sync.clone();
        self.plugins = running.plugins.clone();
        self.telemetry = running.telemetry.clone();
        self.genome.path = running.genome.path.clone();
        self.sqlite_memory = running.sqlite_memory.clone();
        let (new, old) = (&mut self.ingestion, &running.ingestion);
        new.build_sidecars_on_ingest = old.build_sidecars_on_ingest;
        new.sidecar_refresh_quiet_s = old.sidecar_refresh_quiet_s;
        differ
    }

    /// The settings as they may be shown: without the admin token and what
    /// else gives access, which is what an address holds before `@` and after
    /// `?`.
    pub fn shown(&self) -> serde_json::Value {
        let mut shown = serde_json::json!(self);
        hide_access(&mut shown);
        if !self.server.admin_token.is_empty() {
            shown["server"]["admin_token"] = HIDDEN.into();
        }
        shown
    }

    pub fn load(path: Option<&Path>, env: Env) -> Result<(Self, Vec<String>), ConfigError> {
        let (requested, via) = match (path, env("CYMATIX_CONFIG")) {
            (Some(path), _) => (path.to_path_buf(), "argument"),
            (None, Some(path)) => (path.into(), "CYMATIX_CONFIG"),
            (None, None) => ("cymatix.toml".into(), "cwd"),
        };
        let shown = std::path::absolute(&requested).unwrap_or_else(|_| requested.clone());
        let (text, missing) = if requested.exists() {
            let text = std::fs::read_to_string(&requested).map_err(|e| {
                ConfigError::Invalid(format!("cannot read {}: {e}", shown.display()))
            })?;
            (Some(text), false)
        } else {
            (None, true)
        };
        let (mut config, mut warnings) = Self::parse(text.as_deref(), env)?;
        config.source.path = shown.display().to_string();
        config.source.requested = requested.display().to_string();
        config.source.via = via;
        // Python starts with the defaults here. That would turn off
        // `require_auth`, so this version does not start.
        if let Some(error) = &config.source.error {
            return Err(ConfigError::Invalid(format!(
                "{} is not valid TOML: {error}",
                shown.display()
            )));
        }
        if missing {
            warnings.push(format!(
                "No cymatix.toml at {} (from {via}); using the built-in defaults, which differ \
                 from the shipped cymatix.toml",
                shown.display()
            ));
        }
        config.check_supported(env)?;
        Ok((config, warnings))
    }

    /// The settings Python would load from this text (`None`: no file).
    pub fn parse(text: Option<&str>, env: Env) -> Result<(Self, Vec<String>), ConfigError> {
        let mut warnings = Vec::new();
        let mut config = Self::default();
        config.source.status = if text.is_some() { "file" } else { "missing" };
        let mut raw = match text.map(str::parse::<Table>) {
            None => Table::new(),
            Some(Ok(table)) => table,
            Some(Err(e)) => {
                config.source.status = "malformed";
                let error = describe(&e, text.unwrap_or_default());
                warnings.push(format!(
                    "cymatix.toml is malformed ({error}); using defaults"
                ));
                config.source.error = Some(error);
                Table::new()
            }
        };
        // Ignoring this section would drop `require_auth` without a word.
        check(raw.get("server").is_none_or(Value::is_table), || {
            "[server] must be a table".into()
        })?;
        normalise(&mut raw, &mut warnings);
        config.read_sections(&raw, env, &mut warnings)?;
        for key in config.removed_switches() {
            warnings.push(format!(
                "{key} has been removed (issue #593) and is ignored"
            ));
        }
        Ok((config, warnings))
    }

    fn read_sections(
        &mut self,
        raw: &Table,
        env: Env,
        warnings: &mut Vec<String>,
    ) -> Result<(), ConfigError> {
        let empty = Table::new();
        // `normalise` has removed every known section that is not a table.
        let table = |name: &str| raw.get(name).and_then(Value::as_table).unwrap_or(&empty);

        self.ribosome = Ribosome::read("ribosome", table("ribosome"), warnings)?;

        let mut budget = table("budget").clone();
        let ratios = [
            "tier_tight_ratio",
            "tier_focused_ratio",
            "tier_hard_floor_frac",
            "tier_lagrange_frac",
        ];
        drop_unless_positive("budget", &mut budget, &ratios, warnings);
        self.budget = Budget::read("budget", &budget, warnings)?;
        if self.budget.full_text_delivery && !budget.contains_key("matching_parts") {
            // On by default, but whoever asks for whole documents gets those.
            self.budget.matching_parts = false;
        }
        self.budget.validate()?;

        self.genome = Genome::read("genome", table("genome"), warnings)?;
        self.server = Server::read("server", table("server"), warnings)?;
        self.encoder_daemon =
            EncoderDaemon::read("encoder_daemon", table("encoder_daemon"), warnings)?;

        self.ingestion = Ingestion::read("ingestion", table("ingestion"), warnings)?;
        let tagger = pytext::lower(pytext::strip(&self.ingestion.tagger_impl));
        self.ingestion.tagger_impl = if tagger.is_empty() {
            "rules".into()
        } else {
            tagger
        };
        check(
            ["rules", "spacy"].contains(&self.ingestion.tagger_impl.as_str()),
            || "[ingestion] tagger_impl must be 'rules' or 'spacy'".into(),
        )?;

        self.context = Context::read("context", table("context"), warnings)?;
        let context = &mut self.context;
        context.fingerprint_mode_profile = pytext::lower(&context.fingerprint_mode_profile);
        context.freshness_basis = pytext::lower(pytext::strip(&context.freshness_basis));
        if !["clock", "source"].contains(&context.freshness_basis.as_str()) {
            warnings.push(format!(
                "[context] freshness_basis '{}' is unknown; using 'clock'",
                context.freshness_basis
            ));
            context.freshness_basis = "clock".into();
        }

        self.cymatics = Cymatics::read("cymatics", table("cymatics"), warnings)?;
        self.cymatics.distance_metric = pytext::lower(&self.cymatics.distance_metric);

        self.retrieval = Retrieval::read("retrieval", table("retrieval"), warnings)?;
        self.retrieval.validate()?;

        self.abstain = Abstain::read(table("abstain").clone(), warnings)?;
        self.session = Session::read("session", table("session"), warnings)?;
        self.system_one = SystemOne::read("system_one", table("system_one"), warnings)?;
        self.system_one.validate()?;
        self.classifier = Classifier::read("classifier", table("classifier"), warnings)?;
        self.know = Know::read(table("know"), warnings)?;
        self.plugins = Plugins::read("plugins", table("plugins"), warnings)?;
        self.telemetry = Telemetry::read("telemetry", table("telemetry"), warnings)?;
        self.trace = Trace::read("trace", table("trace"), warnings)?;
        self.sync = SyncSettings::read("sync", table("sync"), warnings)?;

        let lanes = raw.get("lanes").and_then(Value::as_array);
        self.read_lanes(lanes.map_or(&[], Vec::as_slice), warnings);

        for (word, related) in table("synonyms") {
            let related = Vec::convert(related)
                .map_err(|e| ConfigError::Invalid(format!("[synonyms] {word} {e}")))?;
            self.synonym_map.insert(word.clone(), related);
        }

        self.apply_env(env, warnings);
        if !self.ribosome.enabled
            && ["ollama", "deberta", "litellm"].contains(&self.ingestion.backend.as_str())
        {
            warnings.push(format!(
                "[ingestion] backend '{}' needs [ribosome] enabled; using 'cpu'",
                self.ingestion.backend
            ));
            self.ingestion.backend = "cpu".into();
        }
        self.read_profiles(table("retrieval_profiles"))
    }

    /// `_parse_lanes`: an entry that makes no sense is left out.
    fn read_lanes(&mut self, entries: &[Value], warnings: &mut Vec<String>) {
        for (i, entry) in entries.iter().enumerate() {
            let Value::Table(entry) = entry else {
                warnings.push(format!("[[lanes]] entry {i} is not a table; ignoring it"));
                continue;
            };
            let needed = ["name", "port", "genome_path"];
            let missing = needed.into_iter().filter(|key| !entry.contains_key(*key));
            let missing: Vec<_> = missing.collect();
            if !missing.is_empty() {
                let missing = missing.join(", ");
                warnings.push(format!(
                    "[[lanes]] entry {i} is missing {missing}; ignoring it"
                ));
                continue;
            }
            match Lane::read("lanes", entry, warnings) {
                Ok(lane) => self.lanes.push(lane),
                Err(e) => warnings.push(format!("[[lanes]] entry {i} is ignored: {e}")),
            }
        }
    }

    /// The environment wins over the file.
    fn apply_env(&mut self, env: Env, warnings: &mut Vec<String>) {
        let old_name = env_text(env, "CYMATIX_GENOME_PATH");
        let new_name = env_text(env, "CYMATIX_STORE_PATH");
        if let (Some(old), Some(new)) = (&old_name, &new_name) {
            if old != new {
                warnings.push(
                    "CYMATIX_STORE_PATH ignored: CYMATIX_GENOME_PATH is also set and wins".into(),
                );
            }
        }
        if let Some(path) = old_name.or(new_name) {
            self.genome.path = path;
        }

        let party = env("CYMATIX_PARTY_ID").unwrap_or_default();
        if !pytext::strip(&party).is_empty() {
            self.session.default_party_id = pytext::strip(&party).to_string();
        }

        let mut number = |name: &str| -> Option<i64> {
            let text = env_text(env, name)?;
            let parsed = pytext::parse_int(&text);
            if parsed.is_none() {
                warnings.push(format!("{name} is not a whole number; ignoring it"));
            }
            parsed
        };
        let server = &mut self.server;
        if let Some(port) = number("CYMATIX_SERVER_PORT") {
            server.port = port;
        }
        if let Some(bytes) = number("CYMATIX_SERVER_MAX_REQUEST_BYTES") {
            server.max_request_bytes = bytes;
        }
        if let Some(limit) = number("CYMATIX_SERVER_RATE_LIMIT_RPM") {
            server.rate_limit_rpm = limit;
        }
        if let Some(size) = number("CYMATIX_SQLITE_CACHE_SIZE") {
            self.sqlite_memory.cache_size = size;
        }
        if let Some(bytes) = number("CYMATIX_SQLITE_MMAP_SIZE") {
            self.sqlite_memory.mmap_size = bytes;
        }
        if let Some(text) = env_text(env, "CYMATIX_SERVER_UPSTREAM_TIMEOUT") {
            match pytext::parse_float(&text) {
                Some(seconds) => server.upstream_timeout = seconds,
                None => warnings
                    .push("CYMATIX_SERVER_UPSTREAM_TIMEOUT is not a number; ignoring it".into()),
            }
        }
        if let Some(text) = env_text(env, "CYMATIX_INIT_DB_LOCK_WAIT_S") {
            let seconds = pytext::parse_float(&text).map(|s| s.max(0.0));
            match seconds.and_then(|s| Duration::try_from_secs_f64(s).ok()) {
                Some(wait) => self.schema.wait = wait,
                None => {
                    warnings.push("CYMATIX_INIT_DB_LOCK_WAIT_S is not a number; ignoring it".into())
                }
            }
        }
        self.schema.lean = env_text(env, "CYMATIX_LEAN_INDEXES").is_some_and(|v| is_on(&v));
        if let Some(url) = env_text(env, "CYMATIX_SERVER_UPSTREAM") {
            server.upstream = url;
        }
        if let Some(token) = env_text(env, "CYMATIX_ADMIN_TOKEN") {
            server.admin_token = token;
        }
        if let Some(value) = env_text(env, "CYMATIX_BENCH_ENABLED") {
            server.bench_enabled = is_on(&value);
        }
        if let Some(value) = env_text(env, "CYMATIX_SERVER_REQUIRE_AUTH") {
            server.require_auth = is_on(&value);
        }
        if let Some(url) = env_text(env, "CYMATIX_ENCODER_URL") {
            self.encoder_daemon.url = url;
        }

        if env_text(env, "CYMATIX_ABSTAIN_DISABLE").is_some_and(|v| is_on(&v)) {
            self.budget.abstain_enabled = false;
        }
        let switched_off = |name: &str| env_text(env, name).is_some_and(|v| is_off(&v));
        self.sidecars.tantivy = !switched_off("CYMATIX_TANTIVY");
        self.sidecars.tagidx =
            !switched_off("CYMATIX_TAGIDX") && !switched_off("CYMATIX_TAG_CLEAN_FASTPATH");

        if let Some(value) = env_text(env, "CYMATIX_TAGGER_IMPL") {
            let value = pytext::lower(pytext::strip(&value));
            if ["rules", "spacy"].contains(&value.as_str()) {
                self.ingestion.tagger_impl = value;
            } else {
                warnings.push("CYMATIX_TAGGER_IMPL must be 'rules' or 'spacy'; ignoring it".into());
            }
        }
        if let Some(value) = env_text(env, "CYMATIX_DEFER_INDEXES") {
            self.ingestion.defer_indexes = !is_off(&value);
        }
        if let Some(value) = env_text(env, "CYMATIX_BUILD_SIDECARS") {
            self.ingestion.build_sidecars_on_ingest = !is_off(&value);
        }
    }

    /// Switches that are still read but do nothing, in Python's order.
    fn removed_switches(&self) -> Vec<&'static str> {
        [
            (
                "retrieval.dense_embedding_enabled",
                self.retrieval.dense_embedding_enabled,
            ),
            (
                "ingestion.dense_embed_on_ingest",
                self.ingestion.dense_embed_on_ingest,
            ),
            ("ingestion.splade_enabled", self.ingestion.splade_enabled),
            (
                "ingestion.sema_embed_on_ingest",
                self.ingestion.sema_embed_on_ingest,
            ),
            ("context.cold_tier_enabled", self.context.cold_tier_enabled),
            (
                "retrieval.cover_walk_enabled",
                self.retrieval.cover_walk_enabled,
            ),
            ("retrieval.pki_enabled", self.retrieval.pki_enabled),
            (
                "retrieval.fusion_mode",
                self.retrieval.fusion_mode == "additive",
            ),
            (
                "retrieval.blend_mode",
                self.retrieval.blend_mode == "legacy",
            ),
        ]
        .into_iter()
        .filter_map(|(key, set)| set.then_some(key))
        .collect()
    }

    // -- Profiles -----------------------------------------------------------

    fn read_profiles(&mut self, raw: &Table) -> Result<(), ConfigError> {
        self.profiles.insert("default".into(), Table::new());
        let about = Table::from_iter([(
            "description".to_string(),
            Value::from("shipped defaults (no override)"),
        )]);
        self.retrieval_profiles
            .insert("default".into(), about.into());
        self.retrieval_profiles.extend(raw.clone());
        for (name, body) in raw {
            let fail = |e: String| ConfigError::Invalid(format!("[retrieval_profiles.{name}] {e}"));
            check(!pytext::strip(name).is_empty(), || {
                "retrieval profile names must be non-empty strings".into()
            })?;
            let Value::Table(body) = body else {
                return Err(fail("must be a table".into()));
            };
            let mut keys = body.clone();
            if let Some(description) = keys.remove("description") {
                String::exact(&description).map_err(|e| fail(format!("description {e}")))?;
            }
            if name == "default" && !keys.is_empty() {
                return Err(fail(
                    "is reserved for the shipped defaults and cannot set knobs".into(),
                ));
            }
            let overlaid = self.with_profile(&keys).map_err(&fail)?;
            for result in [
                overlaid.retrieval.validate(),
                overlaid.budget.validate(),
                check(
                    COMBINATORS.contains(&overlaid.retrieval.rerank_combinator.as_str())
                        || !keys.contains_key("rerank_combinator"),
                    || {
                        format!(
                            "rerank_combinator must be one of {}",
                            COMBINATORS.join(", ")
                        )
                    },
                ),
            ] {
                result.map_err(|e| fail(e.to_string()))?;
            }
            self.profiles.insert(name.clone(), keys);
        }
        Ok(())
    }

    fn with_profile(&self, keys: &Table) -> Result<Self, String> {
        let mut out = self.clone();
        for (key, value) in keys {
            let set = if PROFILE_RETRIEVAL_KEYS.contains(&key.as_str()) {
                out.retrieval.set_exact(key, value)
            } else if PROFILE_BUDGET_KEYS.contains(&key.as_str()) {
                out.budget.set_exact(key, value)
            } else {
                Err("is unknown or cannot change per request".into())
            };
            set.map_err(|e| format!("{key} {e}"))?;
        }
        Ok(out)
    }

    /// The config a request with this `retrieval_profile` runs with. `None`:
    /// the profile changes nothing.
    pub fn get_profile(&self, name: Option<&str>) -> Result<Option<Self>, ProfileError> {
        let name = pytext::strip(name.unwrap_or_default());
        if name.is_empty() || name == "default" {
            return Ok(None);
        }
        match self.profiles.get(name) {
            None => Err(ProfileError {
                message: format!("unknown retrieval_profile '{name}'"),
                allowed: self.profile_names(),
            }),
            Some(keys) if keys.is_empty() => Ok(None),
            Some(keys) => Ok(Some(
                self.with_profile(keys)
                    .expect("profiles are checked at load"),
            )),
        }
    }

    /// Sorted, `default` included.
    pub fn profile_names(&self) -> Vec<String> {
        let mut names: Vec<_> = self.profiles.keys().cloned().collect();
        names.sort();
        names
    }

    // -- What this version cannot do yet ------------------------------------

    /// Refuses switches that would change answers and are not built yet.
    pub fn check_supported(&self, env: Env) -> Result<(), ConfigError> {
        self.retrieval.validate_at_start()?;
        let mut found = self.unsupported_switches(env);
        for (name, keys) in &self.profiles {
            let overlaid = self
                .with_profile(keys)
                .expect("profiles are checked at load");
            for key in overlaid.unsupported_switches(env) {
                if !found.contains(&key) {
                    found.push(format!("retrieval_profiles.{name}: {key}"));
                }
            }
        }
        for (name, set) in [
            ("CYMATIX_USE_SHARDS", is_on as fn(&str) -> bool),
            ("CYMATIX_WALKING_TIEBREAK", is_on),
            ("CYMATIX_BUDGET_ZONE", is_on),
            ("CYMATIX_LAYERED_FINGERPRINTS", |v| v == "1"),
            ("CYMATIX_EXPANSION_RANK", |v| {
                pytext::lower(pytext::strip(v)) == "indegree"
            }),
            ("CYMATIX_FTS_DF_CAP", |_| true),
            ("CYMATIX_SHORTLIST_RESCUE_MIN_TERMS", |_| true),
            ("CYMATIX_SHORTLIST_RESCUE_TAG_CAP", |_| true),
            ("CYMATIX_SHORTLIST_RESCUE_FTS_DEPTH", |_| true),
            ("CYMATIX_SHORTLIST_RESCUE_FTS5_FALLBACK", |_| true),
        ] {
            if env_text(env, name).is_some_and(|v| set(&v)) {
                found.push(name.into());
            }
        }
        if found.is_empty() {
            Ok(())
        } else {
            Err(ConfigError::Unsupported(found))
        }
    }

    /// Refuses settings that would change what an ingest stores and are not
    /// built. How questions are answered does not matter to it.
    pub fn check_ingest(&self, env: Env) -> Result<(), ConfigError> {
        let by_model = !["cpu", "hybrid"].contains(&self.ingestion.backend.as_str());
        let found: Vec<String> = [
            ("ingestion.symbol_graph", self.ingestion.symbol_graph),
            ("ingestion.backend", self.ribosome.enabled && by_model),
            (
                "CYMATIX_USE_SHARDS",
                env_text(env, "CYMATIX_USE_SHARDS").is_some_and(|v| is_on(&v)),
            ),
        ]
        .into_iter()
        .filter(|(_, set)| *set)
        .map(|(name, _)| name.to_string())
        .collect();
        if self.ingestion.tagger_impl == "spacy" {
            log::warn!("[ingestion] tagger_impl = \"spacy\" is not built in; tagging by rules");
        }
        match found.is_empty() {
            true => Ok(()),
            false => Err(ConfigError::Unsupported(found)),
        }
    }

    fn unsupported_switches(&self, env: Env) -> Vec<String> {
        let r = &self.retrieval;
        let reranks = r.rerank_enabled || r.rerank_enabled_by_class.values().any(|on| *on);
        // For these two the environment decides whenever it is set at all.
        let overruled = |name: &str, key: &str, set: bool| match env_text(env, name) {
            Some(value) => (name.to_string(), is_on(&value)),
            None => (key.to_string(), set),
        };
        let switches = [
            ("ribosome.enabled", self.ribosome.enabled),
            ("retrieval.sr_enabled", r.sr_enabled),
            ("retrieval.ray_trace_theta", r.ray_trace_theta),
            ("retrieval.seeded_edges_enabled", r.seeded_edges_enabled),
            (
                "retrieval.entity_graph_retrieval_enabled",
                r.entity_graph_retrieval_enabled,
            ),
            ("retrieval.bm25_prefilter_enabled", r.bm25_prefilter_enabled),
            (
                "retrieval.harmonic_batching_enabled",
                r.harmonic_batching_enabled,
            ),
            ("retrieval.tag_idf_enabled", r.tag_idf_enabled),
            ("retrieval.tag_df_cap", r.tag_df_cap != 0.0),
            ("retrieval.rrf_gate_enabled", r.rrf_gate_enabled),
            (
                "retrieval.authority_path_selectivity",
                r.authority_path_selectivity,
            ),
            (
                "retrieval.rerank_model",
                reranks && r.rerank_model != "coverage",
            ),
            (
                "retrieval.rerank_cascade_depths",
                !r.rerank_cascade_depths.is_empty(),
            ),
            (
                "cymatics.distance_metric",
                self.cymatics.distance_metric == "w1",
            ),
            ("budget.foveated_enabled", self.budget.foveated_enabled),
            ("system_one.enabled", self.system_one.enabled),
            ("encoder_daemon.url", !self.encoder_daemon.url.is_empty()),
            ("know.model", self.know.model == "lanes"),
        ];
        switches
            .into_iter()
            .map(|(key, set)| (key.to_string(), set))
            .chain([
                overruled(
                    "CYMATIX_FILING_SCOPE",
                    "retrieval.filing_scope_enabled",
                    r.filing_scope_enabled,
                ),
                overruled(
                    "CYMATIX_TIGHT_PACKET",
                    "budget.tight_packet_enabled",
                    self.budget.tight_packet_enabled,
                ),
            ])
            .filter_map(|(key, set)| set.then_some(key))
            .collect()
    }
}

/// A TOML error without the line it quotes, which may hold a token.
fn describe(error: &toml::de::Error, text: &str) -> String {
    let at = error.span().map_or(0, |span| span.start);
    let before = text.as_bytes().get(..at).unwrap_or_default();
    let line = 1 + before.iter().filter(|b| **b == b'\n').count();
    format!("line {line}: {}", error.message())
}

const HIDDEN: &str = "<redacted>";

fn hide_access(value: &mut serde_json::Value) {
    use serde_json::Value;
    match value {
        Value::Object(fields) => fields.values_mut().for_each(hide_access),
        Value::Array(items) => items.iter_mut().for_each(hide_access),
        Value::String(text) => {
            let Some(from) = text.find("://").map(|at| at + 3) else {
                return;
            };
            let end = text[from..].find(['/', '?', '#']).map(|n| from + n);
            let place = from..end.unwrap_or(text.len());
            if let Some(at) = text[place].rfind('@') {
                text.replace_range(from..from + at, HIDDEN);
            }
            if let Some(at) = text.find('?') {
                text.replace_range(at + 1.., HIDDEN);
            }
        }
        _ => {}
    }
}

/// Drops sections of the wrong shape, then moves the newer names onto the
/// ones the loader reads. The older name wins when both are there.
fn normalise(raw: &mut Table, warnings: &mut Vec<String>) {
    let is_alias = |name: &str| SECTION_ALIASES.iter().any(|(new, _)| *new == name);
    let misshapen: Vec<String> = raw
        .iter()
        .filter(|(name, value)| match name.as_str() {
            "lanes" => !value.is_array(),
            name => (KNOWN_SECTIONS.contains(&name) || is_alias(name)) && !value.is_table(),
        })
        .map(|(name, _)| name.clone())
        .collect();
    for name in misshapen {
        warnings.push(format!("[{name}] has the wrong shape; ignoring it"));
        raw.remove(&name);
    }

    for (new, old) in SECTION_ALIASES {
        if raw.contains_key(new) && raw.contains_key(old) {
            warnings.push(format!("[{new}] ignored: [{old}] is also present and wins"));
        } else if let Some(section) = raw.remove(new) {
            raw.insert(old.into(), section);
        }
    }
    if let Some(Value::Table(budget)) = raw.get_mut("budget") {
        for (new, old) in BUDGET_ALIASES {
            if let Some(value) = budget.remove(new) {
                if budget.contains_key(old) {
                    warnings.push(format!(
                        "[budget] {new} ignored: {old} is also present and wins"
                    ));
                } else {
                    budget.insert(old.into(), value);
                }
            }
        }
    }

    let mut unknown: Vec<_> = raw
        .keys()
        .filter(|name| !KNOWN_SECTIONS.contains(&name.as_str()) && !is_alias(name))
        .cloned()
        .collect();
    unknown.sort();
    for name in unknown {
        warnings.push(format!(
            "Unknown top-level section [{name}] in cymatix.toml"
        ));
    }
}
