//! The list of plugins the account service offers (`plugins/catalog.py`). It
//! comes from outside, so an entry that makes no sense is left out.

use std::collections::HashSet;

use serde_json::{json, Value};

use crate::bundle::is_file_everywhere;
use crate::manifest::{is_good_name, system};
use crate::version::order;

#[derive(Clone, Debug)]
pub struct Entry {
    pub name: String,
    pub title: String,
    pub summary: String,
    /// What the account needs; `None` for one that is free.
    pub requires: Option<String>,
    pub version: String,
    pub min_core: String,
    /// The systems it has a program for. Plugins for the Python version have
    /// none.
    pub programs: Vec<String>,
}

/// What decides which button an entry gets.
#[derive(Clone, Copy)]
pub struct Shown<'a> {
    /// The version that is there.
    pub installed: Option<&'a str>,
    pub is_signed_in: bool,
    /// The service has said that this account may not have it.
    pub lacks_right: bool,
    /// The version of this program.
    pub core: &'a str,
}

fn text(value: &Value, longest: usize) -> Option<String> {
    let text: String = value.as_str()?.chars().take(longest).collect();
    Some(text).filter(|text| !text.is_empty())
}

impl Entry {
    pub fn read_all(answer: &Value) -> Result<Vec<Self>, String> {
        let all = answer["plugins"].as_array();
        let all = all.ok_or("it has no list of plugins")?;
        let mut seen = HashSet::new();
        let entries = all.iter().filter_map(Self::read);
        Ok(entries
            .filter(|one| seen.insert(one.name.clone()))
            .collect())
    }

    fn read(one: &Value) -> Option<Self> {
        let name = one["name"].as_str();
        let name = name.filter(|name| is_good_name(name) && is_file_everywhere(name))?;
        let (requires, latest) = (&one["requires"], &one["latest"]);
        if !requires.is_null() && !requires.is_string() {
            return None;
        }
        let programs = latest["programs"].as_array().into_iter().flatten();
        Some(Self {
            name: name.into(),
            title: text(&one["title"], 120).unwrap_or_else(|| name.into()),
            summary: text(&one["summary"], 500).unwrap_or_default(),
            requires: text(requires, 64),
            version: text(&latest["version"], 64)?,
            min_core: text(&latest["minCore"], 64).unwrap_or_else(|| "0".into()),
            programs: programs.filter_map(|one| text(one, 64)).take(64).collect(),
        })
    }

    pub fn fits_this_computer(&self) -> bool {
        self.programs.contains(&system())
    }

    /// The entry with the one thing the page offers for it.
    pub fn view(&self, shown: &Shown<'_>) -> Value {
        let is_newer = |a: &str, b: &str| order(a, b).is_some_and(|order| order.is_gt());
        let action = match shown.installed {
            Some(version) if !is_newer(&self.version, version) => "installed",
            _ if !self.fits_this_computer() => "no_program",
            _ if is_newer(&self.min_core, shown.core) => "needs_core",
            _ if self.requires.is_some() && !shown.is_signed_in => "sign_in",
            _ if self.requires.is_some() && shown.lacks_right => "get_pro",
            Some(_) => "update",
            None => "install",
        };
        json!({
            "name": self.name,
            "title": self.title,
            "summary": self.summary,
            "requires": self.requires,
            "version": self.version,
            "min_core": self.min_core,
            "installed_version": shown.installed,
            "action": action,
        })
    }
}
