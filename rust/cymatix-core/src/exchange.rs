//! A question and its answer as a document (`learn`, and `Compressor.persist`
//! as it works without a language model).

use rusqlite::Transaction;

use crate::config::Config;
use crate::document::Tags;
use crate::pytext::char_prefix;
use crate::registry::{attribute, ensure_party, ensure_party_of, Attribution};
use crate::store::StoreError;
use crate::upsert::{gene_id, upsert, Gate, GateRules, NewDocument};

pub struct Exchange {
    pub query: String,
    pub response: String,
    /// Whose chat it was. Without one everybody may read it.
    pub party: Option<String>,
    /// The organisation of who signed in.
    pub org: Option<String>,
}

/// Marks a saved chat, as the store holds it.
pub(crate) const CODONS: &str = r#"["exchange"]"#;
const QUESTION: &str = "User query: ";
const ANSWER: &str = "\n\nAssistant response: ";

/// The question of a saved chat.
pub(crate) fn question_of(content: &str) -> Option<&str> {
    // The answer can hold the words that part the two, and so can the
    // question; what is asked for is the shortest.
    Some(content.strip_prefix(QUESTION)?.split_once(ANSWER)?.0)
}

pub fn save(
    tx: &Transaction<'_>,
    exchange: &Exchange,
    rules: &GateRules,
    config: &Config,
    now: f64,
) -> Result<(), StoreError> {
    let Exchange {
        query,
        response,
        party,
        org,
    } = exchange;
    let content = format!("{QUESTION}{query}{ANSWER}{response}");
    // From the text alone, the same exchange of two parties would be one
    // document, which the second would take from the first.
    let id = match party {
        Some(party) => gene_id(&format!("{party}\0{content}")),
        None => gene_id(&content),
    };
    if let Some(party) = party {
        match org {
            Some(org) => ensure_party_of(tx, party, org, now)?,
            None => ensure_party(tx, party, now)?,
        }
        let to = Attribution {
            party,
            org: org.as_deref(),
            ..Attribution::default()
        };
        attribute(tx, &id, &to, now)?;
    }
    let (asked, answered) = (char_prefix(query, 200), char_prefix(response, 300));
    let new = NewDocument {
        gene_id: Some(id),
        complement: format!("Q: {asked} A: {answered}"),
        codons: vec!["exchange".into()],
        tags: Tags {
            summary: char_prefix(query, 100).to_string(),
            ..Tags::default()
        },
        ..NewDocument::new(content, now)
    };
    upsert(tx, new, Gate::Apply, rules, config, now)?;
    Ok(())
}
