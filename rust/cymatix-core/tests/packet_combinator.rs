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
    let request = PacketRequest {
        query: QUERY,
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

#[test]
fn it_is_empty_and_takes_only_known_names() {
    assert_eq!(Config::default().retrieval.packet_combinator, "");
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
