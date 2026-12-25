//! Plugins as programs of their own: finding them, checking who made them,
//! starting them and asking them. The contract is `docs/plugins.md`.

mod folder;
mod host;
mod manifest;
mod page;
mod signature;
mod version;

pub use folder::{discover, find, folder_of, may_be_unsigned, Found, Plugin, Rules};
pub use host::{command, Belongs, Host, Problem};
pub use manifest::{Manifest, Part};
pub use page::{page_question, Page, PAGE_POLICY};
pub use signature::{verify, Key, Refused};

/// The publishers whose plugins run. Empty until there is a real key: then
/// only plugins the user allows without a signature run.
pub const TRUSTED: &[Key] = &[];
