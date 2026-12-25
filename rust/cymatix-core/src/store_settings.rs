//! Settings that belong to one store and lie beside it, in
//! `<store>.cymatix.json` (`store_settings.py`). The launcher writes them; a
//! change takes effect when the server starts again.

use std::collections::HashSet;
use std::path::Path;

use serde_json::Value;

use crate::config::SyncSettings;
use crate::pytext::{lower, strip};

const MIN_INTERVAL_S: f64 = 5.0;
const FILE_BYTES: std::ops::RangeInclusive<i64> = 1024..=500 * 1024 * 1024;

#[derive(Debug, Clone, Default, PartialEq)]
pub struct StoreSettings {
    /// What the store knows must not change.
    pub is_frozen: bool,
    /// What is `None` is left to `[sync]`.
    sync_enabled: Option<bool>,
    sync_roots: Vec<String>,
    sync_interval_s: Option<f64>,
    sync_include: Option<Vec<String>>,
    sync_exclude: Option<Vec<String>>,
    sync_max_file_bytes: Option<i64>,
}

impl StoreSettings {
    /// Without a file, or with one that cannot be read, nothing is set. A
    /// value of the wrong type counts as missing: a slip in the file must not
    /// switch anything on.
    pub fn load(store: &Path) -> Self {
        let mut path = store.as_os_str().to_owned();
        path.push(".cymatix.json");
        let path = Path::new(&path);
        let text = match std::fs::read_to_string(path) {
            Ok(text) => text,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Self::default(),
            Err(e) => return Self::unreadable(path, &e),
        };
        match serde_json::from_str(&text) {
            Ok(Value::Object(fields)) => Self::read(&Value::Object(fields)),
            Ok(_) => Self::unreadable(path, &"it holds no object"),
            Err(e) => Self::unreadable(path, &e),
        }
    }

    fn unreadable(path: &Path, why: &dyn std::fmt::Display) -> Self {
        log::warn!("ignoring the store settings {}: {why}", path.display());
        Self::default()
    }

    fn read(settings: &Value) -> Self {
        let sync = &settings["sync"];
        let texts = |name: &str| -> Option<Vec<String>> {
            let items = sync[name].as_array()?.iter();
            Some(items.filter_map(Value::as_str).map(String::from).collect())
        };
        let roots = texts("roots").unwrap_or_default();
        let bytes = sync["max_file_bytes"].as_i64();
        Self {
            is_frozen: settings["frozen"] == true,
            sync_enabled: sync["enabled"].as_bool(),
            sync_roots: roots.into_iter().filter(|r| !strip(r).is_empty()).collect(),
            sync_interval_s: sync["interval_s"].as_f64().map(|s| s.max(MIN_INTERVAL_S)),
            sync_include: texts("include").map(|endings| {
                let endings = endings.iter().map(|e| lower(strip(e)));
                let endings = endings.filter(|e| !e.is_empty() && e != ".");
                once_each(endings.map(|e| match e.starts_with('.') {
                    true => e,
                    false => format!(".{e}"),
                }))
            }),
            sync_exclude: texts("exclude").map(|names| {
                let names = names.iter().map(|name| strip(name).to_string());
                once_each(names.filter(|name| !name.is_empty()))
            }),
            sync_max_file_bytes: bytes.map(|b| b.clamp(*FILE_BYTES.start(), *FILE_BYTES.end())),
        }
    }

    /// `[sync]` as this store runs with it.
    pub fn apply_to(&self, sync: &mut SyncSettings) {
        if self.is_frozen {
            sync.enabled = false;
            return;
        }
        if let Some(enabled) = self.sync_enabled {
            sync.enabled = enabled;
            // The store's own switch brings its own folders, even none.
            sync.roots = self.sync_roots.clone();
        }
        sync.interval_s = self.sync_interval_s.unwrap_or(sync.interval_s);
        sync.max_file_bytes = self.sync_max_file_bytes.unwrap_or(sync.max_file_bytes);
        if let Some(include) = &self.sync_include {
            sync.include = include.clone();
        }
        if let Some(exclude) = &self.sync_exclude {
            sync.exclude = exclude.clone();
        }
    }
}

fn once_each(items: impl Iterator<Item = String>) -> Vec<String> {
    let mut seen = HashSet::new();
    items.filter(|item| seen.insert(item.clone())).collect()
}
