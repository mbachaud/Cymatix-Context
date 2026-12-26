//! Settings that change which documents an answer holds.

mod common;

use cymatix_core::window::{build_window, WindowRequest};

use common::{config, Stores, NOW};

#[test]
fn a_fiscal_year_changes_only_questions_with_one() {
    let shipped = config();
    let mut years = shipped.clone();
    years.retrieval.fiscal_year_terms = true;
    let stores = Stores::for_variant("fts", &shipped);
    let reader = stores.get("store").reader().unwrap();
    let answer = |config, query| {
        let request = WindowRequest {
            query,
            caller_class: "generic",
            ..WindowRequest::default()
        };
        let mut dump = cymatix_core::dump::StageDump::new(None);
        let window = build_window(&reader, &request, config, NOW, Some(&mut dump)).unwrap();
        (window.text, common::stages_of(&dump)["query_terms"].clone())
    };
    let query = "cache eviction policy";
    assert_eq!(answer(&shipped, query), answer(&years, query));
    let query = "invoice total FY'18";
    let has_year = |terms: &serde_json::Value| terms.as_array().unwrap().contains(&"2018".into());
    assert!(!has_year(&answer(&shipped, query).1));
    assert!(has_year(&answer(&years, query).1));
}
