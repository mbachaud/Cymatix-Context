//! `plugin.json`

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::signature::{is_safe, Refused};

pub const PROTOCOL: u64 = 1;

/// What a plugin can offer.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Part {
    Status,
    Menu,
    Action,
    Panels,
    Command,
    Pages,
    ServerPages,
    Authenticate,
    Authorize,
    RetrievalScope,
    IngestPolicy,
    Audit,
}

impl Part {
    pub fn name(self) -> String {
        let name = serde_json::to_value(self).expect("a part has a name");
        name.as_str().unwrap_or_default().into()
    }

    /// Without its answer nobody may pass.
    pub fn controls_access(self) -> bool {
        use Part::*;
        matches!(
            self,
            Authenticate | Authorize | RetrievalScope | IngestPolicy | Audit
        )
    }

    /// Who starts the plugin for it: the launcher or the server. A command
    /// needs neither.
    pub fn role(self) -> Option<&'static str> {
        match self {
            Self::Command => None,
            Self::ServerPages => Some("server"),
            part if part.controls_access() => Some("server"),
            _ => Some("launcher"),
        }
    }
}

#[derive(Clone, Debug)]
pub struct Manifest {
    pub name: String,
    pub version: String,
    pub publisher: String,
    pub requires_core: String,
    /// From a system such as `linux-x64` to a file of the plugin.
    pub programs: BTreeMap<String, String>,
    pub provides: BTreeSet<Part>,
    /// Every file besides the manifest and the signature, with its SHA-256.
    pub files: BTreeMap<String, String>,
}

/// This system, as `programs` names it.
pub fn system() -> String {
    let cpu = match std::env::consts::ARCH {
        "x86_64" => "x64",
        "aarch64" => "arm64",
        other => other,
    };
    format!("{}-{cpu}", std::env::consts::OS)
}

/// The name is a folder and a part of addresses.
pub fn is_good_name(name: &str) -> bool {
    let is_plain = |b: u8| b.is_ascii_lowercase() || b.is_ascii_digit();
    let bytes = name.as_bytes();
    (1..=64).contains(&bytes.len())
        && is_plain(bytes[0])
        && bytes.iter().all(|b| is_plain(*b) || *b == b'-')
}

impl Manifest {
    pub fn read(text: &[u8]) -> Result<Self, Refused> {
        let refused = |why: String| Refused(format!("plugin.json: {why}"));
        let data: Value =
            serde_json::from_slice(text).map_err(|e| refused(format!("not valid JSON: {e}")))?;
        match &data["protocol"] {
            Value::Number(n) if n.as_u64() == Some(PROTOCOL) => {}
            Value::Number(_) => return Err(Refused("needs a newer Cymatix".into())),
            // One for the Python version.
            _ => return Err(Refused("needs a new version".into())),
        }
        let text = |name: &str| match data[name].as_str() {
            Some(text) if !text.is_empty() => Ok(text.to_string()),
            _ => Err(refused(format!("'{name}' must be a text"))),
        };
        let table = |name: &str| -> Result<BTreeMap<String, String>, Refused> {
            let table = serde_json::from_value(data[name].clone());
            table.map_err(|_| refused(format!("'{name}' must be a table of texts")))
        };
        let name = text("name")?;
        if !is_good_name(&name) {
            return Err(refused(format!("{name:?} is no good name")));
        }
        let offers = data["provides"].as_array();
        let offers = offers.ok_or_else(|| refused("'provides' must be a list".into()))?;
        let provides = offers.iter().map(|offer| {
            // Passed over, one that controls access would be missed.
            let part = serde_json::from_value(offer.clone());
            part.map_err(|_| refused(format!("this version does not know {offer} in 'provides'")))
        });
        let (programs, files) = (table("programs")?, table("files")?);
        for path in programs.values().chain(files.keys()) {
            if !is_safe(path) {
                return Err(refused(format!("unsafe path {path:?}")));
            }
        }
        for (path, hash) in &files {
            let is_hex = |b: u8| b.is_ascii_digit() || (b'a'..=b'f').contains(&b);
            if hash.len() != 64 || !hash.bytes().all(is_hex) {
                return Err(refused(format!("bad sha256 for {path}")));
            }
        }
        Ok(Self {
            name,
            version: text("version")?,
            publisher: text("publisher")?,
            requires_core: text("requires_core")?,
            provides: provides.collect::<Result<_, _>>()?,
            programs,
            files,
        })
    }
}
