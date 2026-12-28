//! `[retrieval] packet_combinator`: how packets rank, apart from every other
//! search.

mod common;

use cymatix_core::config::Config;
use cymatix_core::dump::StageDump;
use cymatix_core::inspect::{search, Search};
use cymatix_core::know::MtimeCache;
use cymatix_core::packet::{build_packet, PacketRequest};
use cymatix_core::store::Reader;
use cymatix_core::window::{build_window, WindowRequest};
use serde_json::{json, Value};

use common::{config, stages_of, Stores, NOW};

const QUERY: &str = "how does the cache eviction policy work";

fn packet(reader: &Reader<'_>, config: &Config) -> Value {
    rephrased(reader, config, &[])
}

fn rephrased(reader: &Reader<'_>, config: &Config, rephrasings: &[String]) -> Value {
    let request = PacketRequest {
        query: QUERY,
        rephrasings,
        party: None,
        task: "explain",
        max_genes: 8,
        raw: false,
        max_item_chars: None,
    };
    let mut dump = StageDump::new(None);
    let cache = MtimeCache::default();
    let packet = build_packet(reader, &request, config, NOW, &cache, Some(&mut dump)).unwrap();
    json!([packet, stages_of(&dump)])
}

/// `/context`, and what `/fingerprint` and `/debug/preview` share.
fn others(reader: &Reader<'_>, config: &Config) -> Value {
    let request = WindowRequest {
        query: QUERY,
        caller_class: "generic",
        ..WindowRequest::default()
    };
    let mut dump = StageDump::new(None);
    let window = build_window(reader, &request, config, NOW, Some(&mut dump)).unwrap();
    let found = ["fast", "balanced", "quality"].map(|profile| {
        let request = Search {
            query: QUERY,
            session_context: None,
            party: None,
            profile,
            limit: 40,
            score_floor: 0.0,
            limit_name: "max_results",
        };
        search(reader, &request, config, NOW).unwrap()
    });
    json!([window.text, window.gene_ids, stages_of(&dump), found])
}

fn with(packets: &str, all: &str) -> Config {
    let mut config = config();
    config.retrieval.packet_combinator = packets.into();
    config.retrieval.rerank_combinator = all.into();
    config
}

#[test]
fn it_ranks_packets_and_nothing_else() {
    let shipped = config();
    for variant in ["fts", "tantivy"] {
        let stores = Stores::for_variant(variant, &shipped);
        let reader = stores.get("store").reader().unwrap();
        let today = packet(&reader, &shipped);
        let banded = packet(&reader, &with("eps_band", "additive"));
        assert_ne!(banded, today, "{variant}");
        assert_eq!(banded, packet(&reader, &with("", "eps_band")), "{variant}");
        // It goes before the setting for all.
        let back = with("additive", "eps_band");
        assert_eq!(packet(&reader, &back), today, "{variant}");
        assert_eq!(
            others(&reader, &with("eps_band", "additive")),
            others(&reader, &shipped),
            "{variant}"
        );
    }
}

/// With rephrasings a packet searches as an answer does, and ranks by the
/// kind of question.
#[test]
fn packets_with_rephrasings_do_not_ask_it() {
    let shipped = config();
    let texts = ["least recently used entries are dropped".to_string()];
    for variant in ["fts", "tantivy"] {
        let stores = Stores::for_variant(variant, &shipped);
        let reader = stores.get("store").reader().unwrap();
        let banded = rephrased(&reader, &with("eps_band", "additive"), &texts);
        let added = rephrased(&reader, &with("additive", "additive"), &texts);
        assert_eq!(banded, added, "{variant}");
    }
}

#[test]
fn boosts_only_break_near_ties_in_packets_as_shipped() {
    let text = std::fs::read_to_string(common::parity_dir().join("../../cymatix.toml")).unwrap();
    let (shipped, _) = Config::parse(Some(&text), &|_| None).unwrap();
    for config in [&shipped, &Config::default()] {
        assert_eq!(config.retrieval.packet_combinator, "eps_band");
        assert_eq!(config.retrieval.rerank_combinator, "additive");
    }
}

#[test]
fn a_profile_can_rank_packets_its_own_way() {
    let text = "[retrieval_profiles.old]\npacket_combinator = \"additive\"\n";
    let (config, _) = Config::parse(Some(text), &|_| None).unwrap();
    let old = config.get_profile(Some("old")).unwrap().unwrap();
    assert_eq!(old.retrieval.packet_combinator, "additive");
}

#[test]
fn it_takes_only_known_names() {
    let load = |name: &str| {
        let text = format!("[retrieval]\npacket_combinator = \"{name}\"\n");
        Config::parse(Some(&text), &|_| None)
    };
    for name in ["", "additive", "fused_tier", "eps_band", "off"] {
        assert!(load(name).is_ok(), "{name}");
    }
    let refused = load("best").unwrap_err().to_string();
    assert!(refused.contains("packet_combinator"), "{refused}");
}
