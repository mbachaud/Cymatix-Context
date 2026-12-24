//! `[budget] wire_format = "canonical"`: the same answers with the software
//! names for fields (`cymatix_context/wire.py`). Only names change, never
//! values, and never inside data that belongs to the user.

use serde_json::{Map, Value};

#[rustfmt::skip]
const FIELD_NAMES: &[(&str, &str)] = &[
    ("gene_id", "document_id"),
    ("gene_ids", "document_ids"),
    ("gene_id_a", "document_id_a"),
    ("gene_id_b", "document_id_b"),
    ("gene_id_match", "document_id_match"),
    ("expressed_gene_ids", "expressed_document_ids"),
    ("delivered_gene_ids", "delivered_document_ids"),
    ("do_not_answer_from_genome", "do_not_answer_from_knowledge_store"),
    ("genes", "documents"),
    ("total_genes", "total_documents"),
    ("total_codons", "total_fragments"),
    ("genes_expressed", "documents_expressed"),
    ("genes_available", "documents_available"),
    ("genes_created", "documents_created"),
    ("genes_ingested", "documents_ingested"),
    ("genes_updated", "documents_updated"),
    ("genes_deleted", "documents_deleted"),
    ("genes_removed", "documents_removed"),
    ("genes_checked", "documents_checked"),
    ("genes_warmed", "documents_warmed"),
    ("genes_cooled", "documents_cooled"),
    ("genes_repacked", "documents_repacked"),
    ("gene_count", "document_count"),
    ("live_gene_count", "live_document_count"),
    ("max_genes", "max_documents"),
    ("presence_gene_id", "presence_document_id"),
    ("codon_count", "fragment_count"),
    ("codons", "fragments"),
    ("promoter", "tags"),
    ("epigenetics", "signals"),
    ("chromatin", "tier"),
    ("chromatin_state", "tier"),
    ("euchromatin", "warm"),
    ("heterochromatin", "cold"),
    ("euchromatin_summary", "warm_summary"),
    ("heterochromatin_cold", "cold_archive"),
    ("to_euchromatin", "to_warm"),
    ("to_heterochromatin", "to_cold"),
    ("chromatin_open", "open"),
    ("chromatin_eu", "warm"),
    ("chromatin_hetero", "cold"),
    ("chromatin_euchromatin", "warm"),
    ("chromatin_heterochromatin", "cold"),
    ("genome", "knowledge_store"),
    ("genome_path", "knowledge_store_path"),
    ("genome_size", "knowledge_store_size"),
    ("genome_bytes", "knowledge_store_bytes"),
    ("genome_genes", "knowledge_store_documents"),
    ("genome_error", "knowledge_store_error"),
    ("genome_ready", "knowledge_store_ready"),
    ("genome_total_genes", "knowledge_store_total_documents"),
    ("genome_hetero_count", "knowledge_store_cold_count"),
    ("ribosome", "compressor"),
    ("ribosome_prompt", "decoder_prompt"),
    ("ribosome_model", "compressor_model"),
    ("ribosome_backend", "compressor_backend"),
    ("ribosome_configured_backend", "compressor_configured_backend"),
    ("ribosome_cost_class", "compressor_cost_class"),
    ("ribosome_enabled", "compressor_enabled"),
    ("ribosome_tokens", "decoder_tokens"),
    ("harmonic_links", "coactivation_edges"),
    ("gene_attribution", "document_attribution"),
];

/// Below these fields nothing is renamed.
const OPAQUE: [&str; 9] = [
    "metadata",
    "key_values",
    "config",
    "retrieval_scores",
    "tier_contributions",
    "retrieval_tiers",
    "scores",
    "events",
    "config_drift",
];

/// A packet item already has a `document_id`, which is the source's.
const ITEM_FIELDS: [&str; 6] = [
    "gene_id",
    "document_id",
    "kind",
    "relevance_score",
    "live_truth_score",
    "citations",
];

/// Renames the fields of an answer. Two fields that would get one name with
/// different values are an error, as in Python.
pub fn to_canonical(value: Value) -> Result<Value, String> {
    let fields = match value {
        Value::Array(items) => {
            return items.into_iter().map(to_canonical).collect();
        }
        Value::Object(fields) => fields,
        other => return Ok(other),
    };
    let is_item = ITEM_FIELDS.iter().all(|name| fields.contains_key(*name));
    let mut out = Map::new();
    for (key, value) in fields {
        let name = if is_item && key == "document_id" {
            "source_document_id"
        } else {
            let known = FIELD_NAMES.iter().find(|(old, _)| *old == key);
            known.map_or(key.as_str(), |(_, new)| new)
        };
        let mut value = if OPAQUE.contains(&key.as_str()) {
            value
        } else {
            to_canonical(value)?
        };
        if is_item && key == "kind" && value == "gene" {
            value = "document".into();
        }
        if out.get(name).is_some_and(|earlier| *earlier != value) {
            return Err(format!("two values for the field '{name}'"));
        }
        out.insert(name.to_string(), value);
    }
    Ok(Value::Object(out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn renames_fields_and_leaves_user_data() {
        let answer = json!({
            "gene_ids": ["gene_id"], "metadata": {"gene_id": 1}, "other": {"genes": 2},
        });
        let want = json!({
            "document_ids": ["gene_id"], "metadata": {"gene_id": 1}, "other": {"documents": 2},
        });
        assert_eq!(to_canonical(answer), Ok(want));
    }

    #[test]
    fn a_packet_item_keeps_both_identities() {
        let item = json!({
            "kind": "gene", "gene_id": "g", "document_id": "a.md", "relevance_score": 1.0,
            "live_truth_score": 1.0, "citations": [],
        });
        let got = to_canonical(item).unwrap();
        assert_eq!(
            (&got["document_id"], &got["source_document_id"]),
            (&json!("g"), &json!("a.md"))
        );
        assert_eq!(got["kind"], "document");
    }

    #[test]
    fn a_collision_is_an_error() {
        assert!(to_canonical(json!({"chromatin": 0, "chromatin_state": 1})).is_err());
        assert!(to_canonical(json!({"chromatin": 0, "chromatin_state": 0})).is_ok());
    }
}
