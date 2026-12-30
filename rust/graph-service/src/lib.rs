//! Asks several separate RDF graphs one question, and shows each caller only
//! the triples they may see. See the README beside this folder.

pub mod check;
pub mod graphs;
pub mod matching;
mod order;
pub mod policy;
pub mod report;
pub mod sample;
pub mod shape;

pub use graphs::{Citation, Graphs, Problem, Table, View};
pub use policy::{Attributes, Policy};
pub use shape::Shape;
