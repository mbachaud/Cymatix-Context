//! The config loads as it does in Python (`scripts/parity/config_vectors.py`),
//! and a switch this version does not support stops the start.

use std::collections::HashMap;

use cymatix_core::config::{Config, ConfigError};
use serde_json::{Map, Value};

/// Sections Rust reads. Python has more; they belong to later phases.
const SECTIONS: [&str; 18] = [
    "ribosome",
    "budget",
    "genome",
    "server",
    "ingestion",
    "context",
    "cymatics",
    "retrieval",
    "abstain",
    "session",
    "system_one",
    "classifier",
    "know",
    "encoder_daemon",
    "plugins",
    "telemetry",
    "trace",
    "synonym_map",
];

fn env_of(vars: &[(&str, &str)]) -> impl Fn(&str) -> Option<String> {
    let vars: HashMap<String, String> = vars
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
    move |name| vars.get(name).cloned()
}

fn parse(text: &str) -> Result<(Config, Vec<String>), ConfigError> {
    Config::parse(Some(text), &env_of(&[]))
}

fn load_with(text: &str, vars: &[(&str, &str)]) -> Result<Config, ConfigError> {
    let (config, _) = Config::parse(Some(text), &env_of(vars))?;
    config.check_supported(&env_of(vars))?;
    Ok(config)
}

fn load_str(text: &str) -> Result<Config, ConfigError> {
    load_with(text, &[])
}

/// Keys of `[know]` that only its "lanes" model reads. That model is refused.
fn belongs_to_lanes(key: &str) -> bool {
    key.starts_with("lanes_")
}

/// Settings that came after the Python version.
const NEW: [&str; 8] = [
    "fiscal_year_terms",
    "filing_search_enabled",
    "packet_combinator",
    "self_calibrate",
    "require_marks",
    "matching_parts",
    "learn_from_questions",
    "squeeze_tables",
];

fn assert_section(case: &str, section: &str, rust: &Value, python: &Value) {
    let (rust, python) = (rust.as_object().unwrap(), python.as_object().unwrap());
    for (key, want) in python {
        if !belongs_to_lanes(key) {
            assert_eq!(rust.get(key), Some(want), "{case}: {section}.{key}");
        }
    }
    for key in rust.keys() {
        assert!(
            python.contains_key(key) || NEW.contains(&key.as_str()),
            "{case}: {section}.{key} is not in Python"
        );
    }
}

#[test]
fn loads_the_same_values_as_python() {
    let rows: Vec<Map<String, Value>> =
        serde_json::from_str(include_str!("data/config_vectors.json")).unwrap();
    let (mut loaded, mut refused) = (0, 0);
    for row in &rows {
        let case = row["name"].as_str().unwrap();
        let env = |name: &str| {
            row["env"]
                .get(name)
                .map(|v| v.as_str().unwrap().to_string())
        };
        let result = Config::parse(row["text"].as_str(), &env);
        if row["expect"].is_null() {
            assert!(result.is_err(), "{case}: Python refuses this");
            refused += 1;
            continue;
        }
        let (config, _) = result.unwrap_or_else(|e| panic!("{case}: {e}"));
        let rust = serde_json::to_value(&config).unwrap();
        for section in SECTIONS {
            assert_section(case, section, &rust[section], &row["expect"][section]);
        }
        for (name, want) in row["profiles"].as_object().unwrap() {
            let case = format!("{case}, profile {name}");
            let profile = config.get_profile(Some(name)).unwrap();
            assert_eq!(profile.is_some(), want["changed"], "{case}");
            let rust = serde_json::to_value(profile.as_ref().unwrap_or(&config)).unwrap();
            assert_section(&case, "retrieval", &rust["retrieval"], &want["retrieval"]);
            assert_section(&case, "budget", &rust["budget"], &want["budget"]);
        }
        loaded += 1;
    }
    assert!(loaded >= 25 && refused >= 20, "{loaded} and {refused}");
}

#[test]
fn shipped_config_starts() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../cymatix.toml");
    let (config, warnings) = Config::load(Some(path.as_ref()), &env_of(&[])).unwrap();
    assert_eq!(config.retrieval.fts5_weight, 12.0);
    assert_eq!(config.source.status, "file");
    assert_eq!(warnings, Vec::<String>::new());
}

#[test]
fn file_is_found_like_python_finds_it() {
    let shipped = concat!(env!("CARGO_MANIFEST_DIR"), "/../../cymatix.toml");
    let (config, _) = Config::load(None, &env_of(&[("CYMATIX_CONFIG", shipped)])).unwrap();
    assert_eq!(
        (config.source.via, config.source.status),
        ("CYMATIX_CONFIG", "file")
    );

    let (config, warnings) = Config::load(None, &env_of(&[])).unwrap();
    assert_eq!(
        (config.source.via, config.source.status),
        ("cwd", "missing")
    );
    assert!(warnings[0].contains("cymatix.toml"), "{warnings:?}");
}

#[test]
fn unsupported_switch_names_the_key() {
    let toml_switches = [
        ("ribosome", "enabled = true", "ribosome.enabled"),
        ("retrieval", "sr_enabled = true", "retrieval.sr_enabled"),
        (
            "retrieval",
            "ray_trace_theta = true",
            "retrieval.ray_trace_theta",
        ),
        (
            "retrieval",
            "seeded_edges_enabled = true",
            "retrieval.seeded_edges_enabled",
        ),
        (
            "retrieval",
            "entity_graph_retrieval_enabled = true",
            "retrieval.entity_graph_retrieval_enabled",
        ),
        (
            "retrieval",
            "filing_scope_enabled = true",
            "retrieval.filing_scope_enabled",
        ),
        (
            "retrieval",
            "bm25_prefilter_enabled = true",
            "retrieval.bm25_prefilter_enabled",
        ),
        (
            "retrieval",
            "harmonic_batching_enabled = true",
            "retrieval.harmonic_batching_enabled",
        ),
        (
            "retrieval",
            "tag_idf_enabled = true",
            "retrieval.tag_idf_enabled",
        ),
        ("retrieval", "tag_df_cap = 0.5", "retrieval.tag_df_cap"),
        (
            "retrieval",
            "rrf_gate_enabled = true",
            "retrieval.rrf_gate_enabled",
        ),
        (
            "retrieval",
            "authority_path_selectivity = true",
            "retrieval.authority_path_selectivity",
        ),
        (
            "retrieval",
            "rerank_model = \"BAAI/x\"",
            "retrieval.rerank_model",
        ),
        (
            "retrieval",
            "rerank_cascade_depths = [5]",
            "retrieval.rerank_cascade_depths",
        ),
        (
            "cymatics",
            "distance_metric = \"w1\"",
            "cymatics.distance_metric",
        ),
        (
            "budget",
            "foveated_enabled = true",
            "budget.foveated_enabled",
        ),
        (
            "budget",
            "tight_packet_enabled = true",
            "budget.tight_packet_enabled",
        ),
        ("system_one", "enabled = true", "system_one.enabled"),
        (
            "encoder_daemon",
            "url = \"http://127.0.0.1:11440\"",
            "encoder_daemon.url",
        ),
        ("know", "model = \"lanes\"", "know.model"),
        (
            "retrieval_profiles.a",
            "rerank_model = \"BAAI/x\"",
            "retrieval_profiles.a: retrieval.rerank_model",
        ),
    ];
    for (section, line, key) in toml_switches {
        let message = load_str(&format!("[{section}]\n{line}\n"))
            .unwrap_err()
            .to_string();
        assert!(message.contains(key), "{line}: {message}");
    }
}

#[test]
fn unsupported_environment_switch_names_the_variable() {
    for (name, value) in [
        ("CYMATIX_TIGHT_PACKET", "1"),
        ("CYMATIX_FILING_SCOPE", "on"),
        ("CYMATIX_USE_SHARDS", "1"),
        ("CYMATIX_WALKING_TIEBREAK", "true"),
        ("CYMATIX_LAYERED_FINGERPRINTS", "1"),
        ("CYMATIX_FTS_DF_CAP", "0.2"),
        ("CYMATIX_EXPANSION_RANK", "indegree"),
        ("CYMATIX_BUDGET_ZONE", "1"),
        ("CYMATIX_SHORTLIST_RESCUE_MIN_TERMS", "4"),
        ("CYMATIX_SHORTLIST_RESCUE_TAG_CAP", "9"),
        ("CYMATIX_SHORTLIST_RESCUE_FTS_DEPTH", "9"),
        ("CYMATIX_SHORTLIST_RESCUE_FTS5_FALLBACK", "1"),
    ] {
        let message = load_with("", &[(name, value)]).unwrap_err().to_string();
        assert!(message.contains(name), "{name}: {message}");
        assert!(load_with("", &[(name, "")]).is_ok(), "{name} left empty");
    }
}

#[test]
fn every_unsupported_switch_is_named_at_once() {
    let message = load_str("[retrieval]\nsr_enabled = true\ntag_idf_enabled = true")
        .unwrap_err()
        .to_string();
    assert!(message.contains("sr_enabled") && message.contains("tag_idf_enabled"));
}

#[test]
fn a_switch_that_is_off_or_overruled_is_fine() {
    // The other model is only read while the rerank is on.
    assert!(load_str("[retrieval]\nrerank_enabled = false\nrerank_model = \"BAAI/x\"").is_ok());
    let by_class = "[retrieval]\nrerank_enabled = false\nrerank_model = \"BAAI/x\"\n\
                    rerank_enabled_by_class = { factual = true }";
    assert!(load_str(by_class).is_err());
    // The environment wins over the file, in both directions.
    let on = "[budget]\ntight_packet_enabled = true";
    assert!(load_with(on, &[("CYMATIX_TIGHT_PACKET", "0")]).is_ok());
}

#[test]
fn removed_key_warns_once_and_starts() {
    let (config, warnings) = parse("[retrieval]\npki_enabled = true").unwrap();
    assert!(config.check_supported(&env_of(&[])).is_ok());
    let about: Vec<_> = warnings
        .iter()
        .filter(|w| w.contains("retrieval.pki_enabled"))
        .collect();
    assert_eq!(about.len(), 1, "{warnings:?}");
}

#[test]
fn unknown_key_and_section_warn() {
    let (_, warnings) = parse("[budget]\nmax_gene = 1\n[nope]\n").unwrap();
    assert!(warnings.iter().any(|w| w.contains("max_gene")));
    assert!(warnings.iter().any(|w| w.contains("nope")));
}

#[test]
fn values_python_checks_later_are_checked_at_the_start() {
    for text in [
        "[retrieval]\nblend_mode = \"loud\"",
        "[retrieval]\nrerank_combinator = \"best\"",
    ] {
        assert!(load_str(text).is_err(), "{text}");
    }
}

#[test]
fn unknown_profile_lists_the_known_ones() {
    let (config, _) = parse("[retrieval_profiles.code]\nrrf_k = 5").unwrap();
    let error = config.get_profile(Some("cod")).unwrap_err();
    assert_eq!(error.to_string(), "unknown retrieval_profile 'cod'");
    assert_eq!(error.allowed, ["code", "default"]);
    for untouched in [None, Some(""), Some("  "), Some("default")] {
        assert!(config.get_profile(untouched).unwrap().is_none());
    }
    assert_eq!(
        config
            .get_profile(Some(" code "))
            .unwrap()
            .unwrap()
            .retrieval
            .rrf_k,
        5
    );
}

/// Python falls back to the defaults here, which would drop `require_auth`.
#[test]
fn a_broken_file_stops_the_start_without_quoting_it() {
    let path = std::env::temp_dir().join(format!("cymatix-broken-{}.toml", std::process::id()));
    std::fs::write(
        &path,
        "[server]\nrequire_auth = true\nadmin_token = \"hunter2\n",
    )
    .unwrap();
    let result = Config::load(Some(&path), &env_of(&[]));
    std::fs::remove_file(&path).unwrap();
    let message = result.unwrap_err().to_string();
    assert!(message.contains("line 3"), "{message}");
    assert!(!message.contains("hunter2"), "{message}");

    let (config, warnings) = parse("[server]\nadmin_token = \"hunter2\n").unwrap();
    assert!(!format!("{:?}{warnings:?}", config.source).contains("hunter2"));
}

#[test]
fn a_server_section_of_the_wrong_shape_is_refused() {
    let message = parse("server = \"hunter2\"").unwrap_err().to_string();
    assert!(message.contains("[server]") && !message.contains("hunter2"));
}
