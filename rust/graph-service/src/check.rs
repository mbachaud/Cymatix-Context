//! Reads an answer before it goes out, whoever wrote it.
//!
//! Every sentence has to name its triples, the caller has to be allowed to see
//! each of them, and every name and number has to stand in one of them. The
//! reason for a refusal never says that something hidden was hit.

use std::collections::BTreeMap;

use oxigraph::model::{GraphName, NamedNode};

use crate::graphs::{problem, Problem, View};
use crate::report::CitationOut;

/// Whose capital says nothing: they can start a sentence.
const PLAIN: [&str; 12] = [
    "a", "an", "at", "each", "for", "in", "it", "no", "only", "the", "this", "two",
];

impl View<'_> {
    /// What is wrong with an answer, one line for each. Empty if nothing is.
    pub fn check(&self, answer: &str, citations: &[CitationOut]) -> Result<Vec<String>, Problem> {
        let mut wrong = Vec::new();
        for (at, citation) in citations.iter().enumerate() {
            if !self.stands(citation)? {
                wrong.push(format!("[{}] is not a triple you can see", at + 1));
            }
        }
        for (at, line) in answer
            .lines()
            .enumerate()
            .filter(|(_, l)| !l.trim().is_empty())
        {
            let (words, cited) = parts(line);
            let cited: Option<Vec<&CitationOut>> = cited
                .iter()
                .map(|n| citations.get(n.checked_sub(1)?))
                .collect();
            let Some(cited) = cited.filter(|all| !all.is_empty()) else {
                wrong.push(format!("line {} names no triple", at + 1));
                continue;
            };
            let backed: Vec<String> = cited
                .iter()
                .flat_map(|one| [one.get("object"), one.get("subject")])
                .flatten()
                .map(|text| format!(" {} ", plain(text)))
                .collect();
            for (word, quoted) in words {
                let word = plain(&word);
                let counts = quoted || word.chars().any(|c| c.is_ascii_digit()) || !is_plain(&word);
                let hit = |text: &String| text.contains(&format!(" {word} "));
                if counts && !word.is_empty() && !backed.iter().any(hit) {
                    wrong.push(format!("line {}: its triples do not say {word:?}", at + 1));
                }
            }
        }
        Ok(wrong)
    }

    fn stands(&self, one: &BTreeMap<&'static str, String>) -> Result<bool, Problem> {
        let get = |key: &str| one.get(key).map(String::as_str).unwrap_or_default();
        let (source, marking) = (get("graph"), get("marking"));
        let seen = self.names.iter().any(|name| name == source)
            && self.markings.iter().any(|one| one.as_str() == marking);
        let nodes = (
            NamedNode::new(get("subject")),
            NamedNode::new(get("predicate")),
        );
        let (true, (Ok(subject), Ok(predicate))) = (seen, nodes) else {
            return Ok(false);
        };
        let graph = GraphName::from(NamedNode::new_unchecked(marking));
        let store = &self.graphs.sources[source].store;
        let mut quads = store.quads_for_pattern(
            Some(subject.as_ref().into()),
            Some(predicate.as_ref()),
            None,
            Some(graph.as_ref()),
        );
        let found = quads.find_map(|quad| match quad {
            Ok(quad) if crate::graphs::text(&quad.object) == get("object") => Some(Ok(true)),
            Ok(_) => None,
            Err(why) => Some(Err(problem(why))),
        });
        found.unwrap_or(Ok(false))
    }
}

fn is_plain(word: &str) -> bool {
    PLAIN.contains(&word)
}

/// In small letters, with one space for all between the words.
fn plain(text: &str) -> String {
    let text = text.to_lowercase();
    let words = text.split(|c: char| !c.is_alphanumeric());
    let words: Vec<&str> = words.filter(|word| !word.is_empty()).collect();
    words.join(" ")
}

/// The things a line claims (in quotes, with a capital or a digit) and the
/// numbers of the triples it names.
fn parts(line: &str) -> (Vec<(String, bool)>, Vec<usize>) {
    let (mut claims, mut cited) = (Vec::new(), Vec::new());
    let mut rest = String::new();
    let mut chars = line.chars();
    while let Some(c) = chars.next() {
        match c {
            '"' => {
                let mut quoted = String::new();
                while let Some(c) = chars.next() {
                    match c {
                        '\\' => quoted.extend(chars.next()),
                        '"' => break,
                        c => quoted.push(c),
                    }
                }
                claims.push((quoted, true));
                rest.push(' ');
            }
            '[' => {
                let inside: String = chars.by_ref().take_while(|c| *c != ']').collect();
                // One that is no number is a citation of nothing.
                cited.push(inside.parse().unwrap_or(0));
                rest.push(' ');
            }
            c => rest.push(c),
        }
    }
    for word in rest.split(|c: char| !c.is_alphanumeric()) {
        let stands_out = word.chars().any(|c| c.is_uppercase() || c.is_numeric());
        if stands_out {
            claims.push((word.into(), false));
        }
    }
    (claims, cited)
}
