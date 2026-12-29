//! The parts of a search that read much: scans of the tag and text indexes,
//! their scores, and how ranked lists become one.
//!
//! They were the optional Rust extension of the Python engine (#552). Where a
//! function answers `None`, it leaves the decision to the slower rule, which
//! it has to reproduce exactly.

// They moved here as they were.
#![allow(
    clippy::chunks_exact_to_as_chunks,
    clippy::manual_is_multiple_of,
    clippy::redundant_closure,
    clippy::type_complexity
)]

pub mod authority;
pub mod bm25;
pub mod coverage;
pub mod rrf;
pub mod scan;
pub mod tagidx;
pub mod tags;
pub mod tier;
