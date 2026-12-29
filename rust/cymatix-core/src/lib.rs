//! Cymatix store, retrieval, scoring and assembly.
//!
//! No HTTP and no async, so everything here can be tested directly. The Python
//! engine is the specification until the cutover: see
//! `docs/specs/2026-12-23-rust-phase-1-query-plan.md`.

pub mod assemble;
pub mod bed;
pub mod boosts;
pub mod budget;
pub mod build_sidecars;
pub mod bulk;
pub mod chat;
pub mod chunk;
mod chunk_code;
pub mod clock;
pub mod companions;
pub mod config;
pub mod delivery;
pub mod document;
pub mod dump;
pub mod engine;
pub mod erase;
pub mod exchange;
pub mod files;
pub mod filing;
mod filing_search;
pub mod health;
pub mod ingest;
pub mod inspect;
pub mod kernels;
pub mod know;
pub mod know_own;
pub mod lanes;
pub mod learning;
pub mod marks;
pub mod merge;
pub mod metrics;
pub mod ownership;
pub mod packet;
pub mod parts;
pub mod party;
pub mod paths;
pub mod policy;
pub mod principal;
pub mod provenance;
pub mod pyrandom;
pub mod pytext;
pub mod rank;
pub mod recent;
pub mod refine;
pub mod registry;
pub mod report;
pub mod report_full;
pub mod retrieve;
pub mod schema;
pub mod scope;
pub mod sidecars;
pub mod signals;
pub mod store;
pub mod store_settings;
pub mod successors;
pub mod symbols;
pub mod sync;
pub mod tables;
pub mod tagger;
pub mod tcm;
pub mod tiers;
pub mod trace;
pub mod trace_export;
pub mod upkeep;
pub mod upsert;
pub mod window;
pub mod wire;
pub mod writer;

/// How many values one SQL statement may bind.
///
/// SQLite builds differ here, and the harmonic tier is skipped when a pool
/// needs more, so the number changes answers. This is the value the Python
/// engine was measured with, whatever the linked library allows.
pub const SQLITE_VARIABLE_LIMIT: usize = 32_766;
