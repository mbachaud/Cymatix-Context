//! Who may see which marking. A marking is the name of the graph a triple lies
//! in, so a rule can hold for one triple, for many, or for a whole store.
//!
//! What is not allowed by name is hidden: an unknown marking, an attribute the
//! caller does not have, one of the wrong kind.

use std::collections::{BTreeMap, BTreeSet};

use oxigraph::model::NamedNode;
use serde::Deserialize;
use serde_json::{Map, Value};

/// What is known about a caller, from whoever signed them in. Never from the
/// question.
pub type Attributes = Map<String, Value>;

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Condition {
    pub attribute: String,
    /// The caller needs one of these values.
    pub any_of: BTreeSet<String>,
}

/// All conditions have to hold. An empty list lets everybody see it, so that has
/// to be written down.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    pub all: Vec<Condition>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Policy {
    /// By the IRI of the marking.
    pub markings: BTreeMap<String, Rule>,
    /// By the name of the source. One without a rule here is hidden.
    pub sources: BTreeMap<String, Rule>,
}

impl Policy {
    pub fn read(text: &str) -> Result<Self, String> {
        let policy: Self = serde_json::from_str(text).map_err(|e| format!("not a policy: {e}"))?;
        for marking in policy.markings.keys() {
            NamedNode::new(marking).map_err(|e| format!("the marking {marking:?}: {e}"))?;
        }
        Ok(policy)
    }

    /// The markings this caller may see, in order.
    pub fn markings_for(&self, who: &Attributes) -> Vec<NamedNode> {
        let allowed = self.markings.iter().filter(|(_, rule)| rule.allows(who));
        allowed
            .map(|(name, _)| NamedNode::new_unchecked(name.clone()))
            .collect()
    }

    pub fn may_ask(&self, source: &str, who: &Attributes) -> bool {
        self.sources
            .get(source)
            .is_some_and(|rule| rule.allows(who))
    }
}

impl Rule {
    fn allows(&self, who: &Attributes) -> bool {
        self.all.iter().all(|condition| condition.holds(who))
    }
}

impl Condition {
    fn holds(&self, who: &Attributes) -> bool {
        let is_one = |value: &Value| value.as_str().is_some_and(|v| self.any_of.contains(v));
        match who.get(&self.attribute) {
            // A list with something else in it was not meant for this.
            Some(Value::Array(all)) => all.iter().all(Value::is_string) && all.iter().any(is_one),
            Some(value) => is_one(value),
            None => false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn who(json: &str) -> Attributes {
        serde_json::from_str(json).unwrap()
    }

    #[test]
    fn what_is_not_allowed_is_hidden() {
        let policy = Policy::read(
            r#"{"sources": {}, "markings": {
                "urn:m:open": {"all": []},
                "urn:m:a": {"all": [{"attribute": "program", "any_of": ["a"]}]},
                "urn:m:both": {"all": [{"attribute": "program", "any_of": ["a"]},
                                       {"attribute": "citizen", "any_of": ["US"]}]},
                "urn:m:never": {"all": [{"attribute": "program", "any_of": []}]}}}"#,
        )
        .unwrap();
        let sees = |json: &str| -> Vec<String> {
            let all = policy.markings_for(&who(json));
            all.into_iter().map(|m| m.into_string()).collect()
        };
        assert_eq!(sees("{}"), ["urn:m:open"]);
        assert_eq!(sees(r#"{"program": "a"}"#), ["urn:m:a", "urn:m:open"]);
        assert_eq!(
            sees(r#"{"program": ["b", "a"], "citizen": "US"}"#),
            ["urn:m:a", "urn:m:both", "urn:m:open"]
        );
        for odd in [
            r#"{"program": null}"#,
            r#"{"program": true}"#,
            r#"{"program": {"a": 1}}"#,
            r#"{"program": ["a", 1]}"#,
            r#"{"program": "A"}"#,
            r#"{"Program": "a"}"#,
        ] {
            assert_eq!(sees(odd), ["urn:m:open"], "{odd}");
        }
        assert!(!policy.may_ask("bom", &who("{}")));
    }

    #[test]
    fn a_policy_with_a_wrong_word_is_none() {
        for text in [
            "",
            "[]",
            r#"{"markings": {}}"#,
            r#"{"sources": {}, "markings": {"urn:m:a": {}}}"#,
            r#"{"sources": {}, "markings": {"urn:m:a": {"any": []}}}"#,
            r#"{"sources": {}, "markings": {"not an iri": {"all": []}}}"#,
            r#"{"sources": {}, "markings": {}, "extra": 1}"#,
        ] {
            assert!(Policy::read(text).is_err(), "{text}");
        }
    }
}
