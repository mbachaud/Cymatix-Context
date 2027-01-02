//! Cymatix on a watch and a phone.
//!
//! Raw readings are kept in a table of their own for a while. What goes into
//! the store are texts a person could have written about one hour or one day,
//! since a search by words finds nothing in bare numbers.

pub mod home;
mod node;
mod summary;

#[cfg(target_os = "android")]
mod android;

pub use node::{Node, NodeError, Reading};
