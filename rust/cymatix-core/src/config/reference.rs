//! Every setting with its type, its default and what it does, for
//! `cymatix config reference` and `docs/config-reference.md`.

use std::fmt::Write;

use serde_json::Value;

use super::*;

const INTRO: &str = "\
# Configuration reference

Every setting of `cymatix.toml`, with the value it has when the file does not name it. The `cymatix.toml` in this
repository sets some of them otherwise.

The file is the one that `CYMATIX_CONFIG` names, else `cymatix.toml` in the working folder. `cymatix config show`
prints the settings in use. A file that is not valid TOML stops the program; an unknown setting is ignored with a
warning. How the settings work together is in [the wiki](../wiki/Configuration.md).

This page is written by the program. Change the text in `rust/cymatix-core/src/config.rs`, then run
`cymatix config reference > docs/config-reference.md`.
";

const OUTRO: &str = "
## `[synonyms]`

A word and the words that are searched with it: `cache = [\"redis\", \"ttl\"]`.

## `[retrieval_profiles.NAME]`

Settings of `[retrieval]` and `[budget]` for requests that name this profile. Only settings that count when a
question is asked can be there. The name `default` is taken.

## Sections of the Python version

`[plr]`, `[headroom]`, `[hardware]`, `[vault]` and `[mem_sync]` are accepted and have no effect.
";

/// The section, another name for it, and its settings.
fn sections() -> Vec<(&'static str, Option<&'static str>, About)> {
    vec![
        ("server", None, Server::ABOUT),
        ("genome", Some("knowledge_store"), Genome::ABOUT),
        ("budget", None, Budget::ABOUT),
        ("retrieval", None, Retrieval::ABOUT),
        ("ingestion", None, Ingestion::ABOUT),
        ("sync", None, SyncSettings::ABOUT),
        ("context", None, Context::ABOUT),
        ("session", None, Session::ABOUT),
        ("classifier", None, Classifier::ABOUT),
        ("cymatics", None, Cymatics::ABOUT),
        ("abstain", None, Abstain::ABOUT),
        ("abstain.per_class.CLASS", None, AbstainFloors::ABOUT),
        ("know", None, Know::ABOUT),
        ("trace", None, Trace::ABOUT),
        ("telemetry", None, Telemetry::ABOUT),
        ("plugins", None, Plugins::ABOUT),
        ("lanes", None, Lane::ABOUT),
        ("ribosome", Some("compressor"), Ribosome::ABOUT),
        ("system_one", None, SystemOne::ABOUT),
        ("encoder_daemon", None, EncoderDaemon::ABOUT),
    ]
}

pub fn markdown() -> String {
    let all = serde_json::json!(Config::default());
    let mut out = INTRO.to_string();
    for (name, alias, about) in sections() {
        let defaults = match name {
            "lanes" => serde_json::json!(Lane::default()),
            "abstain.per_class.CLASS" => serde_json::json!(AbstainFloors::default()),
            _ => all[name].clone(),
        };
        let heading = match name {
            "lanes" => "[[lanes]]".to_string(),
            _ => format!("[{name}]"),
        };
        let or = alias.map_or(String::new(), |alias| format!(" or `[{alias}]`"));
        let _ = write!(
            out,
            "\n## `{heading}`{or}\n\n| Setting | Type | Default | What it does |\n|---|---|---|---|\n"
        );
        for (key, kind, text) in about {
            let default = match &defaults[key] {
                Value::Null => "unset".into(),
                value => format!("`{}`", toml(value)),
            };
            let _ = writeln!(out, "| `{key}` | {kind} | {default} | {} |", text.trim());
        }
    }
    out + OUTRO
}

fn toml(value: &Value) -> String {
    match value {
        Value::Object(fields) => {
            let fields: Vec<_> = fields
                .iter()
                .map(|(key, value)| format!("{key} = {}", toml(value)))
                .collect();
            format!("{{{}}}", fields.join(", "))
        }
        Value::Array(items) => {
            let items: Vec<_> = items.iter().map(toml).collect();
            format!("[{}]", items.join(", "))
        }
        value => value.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_setting_is_there_and_explained() {
        let all = serde_json::json!(Config::default());
        let sections = sections();
        for (name, value) in all.as_object().unwrap() {
            if ["lanes", "synonym_map", "retrieval_profiles"].contains(&name.as_str()) {
                continue;
            }
            let (.., about) = sections.iter().find(|(s, ..)| s == name).expect(name);
            let known: Vec<_> = about.iter().map(|(key, ..)| *key).collect();
            let keys: Vec<_> = value.as_object().unwrap().keys().collect();
            assert_eq!(known, keys, "[{name}]");
        }
        for (name, _, about) in sections {
            for (key, _, text) in about {
                assert!(text.trim().ends_with('.'), "[{name}] {key}");
                assert!(!text.contains('|'), "[{name}] {key}");
            }
        }
    }

    #[test]
    fn the_page_is_up_to_date() {
        let page = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../docs/config-reference.md"
        );
        let page = std::fs::read_to_string(page).unwrap().replace("\r\n", "\n");
        assert!(
            page == markdown(),
            "run: cymatix config reference > docs/config-reference.md"
        );
    }
}
