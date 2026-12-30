//! Which firms in the graphs are the same, without any shared number.
//!
//! Two records match by rules that can be read out: the name, the town and the
//! street. When in doubt they do not, since a wrong match blames the wrong firm.
//! It only looks at what the caller sees, so no match gives away a hidden triple.

use std::collections::{BTreeMap, BTreeSet, HashMap};

use oxigraph::model::{GraphName, NamedNode, Quad, Term};
use oxigraph::store::Store;

use crate::graphs::{problem, Problem, Triple, View};

const SAME_AS: &str = "http://www.w3.org/2002/07/owl#sameAs";

/// Forms of a firm, which say nothing about who it is.
const FORMS: [&str; 14] = [
    "inc",
    "incorporated",
    "llc",
    "llp",
    "ltd",
    "limited",
    "co",
    "company",
    "corp",
    "corporation",
    "the",
    "and",
    "of",
    "plc",
];
const SHORT: [(&str, &str); 30] = [
    ("aero", "aerospace"),
    ("ave", "avenue"),
    ("blvd", "boulevard"),
    ("cntrl", "controls"),
    ("comp", "components"),
    ("ctrl", "controls"),
    ("dr", "drive"),
    ("elec", "electronics"),
    ("eng", "engineering"),
    ("engr", "engineering"),
    ("fab", "fabrication"),
    ("hwy", "highway"),
    ("ind", "industries"),
    ("inds", "industries"),
    ("intl", "international"),
    ("ln", "lane"),
    ("mach", "machining"),
    ("matl", "materials"),
    ("mfg", "manufacturing"),
    ("mtl", "metal"),
    ("n", "north"),
    ("pkwy", "parkway"),
    ("prec", "precision"),
    ("prod", "products"),
    ("rd", "road"),
    ("s", "south"),
    ("st", "street"),
    ("sys", "systems"),
    ("tech", "technologies"),
    ("tools", "tooling"),
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Firm {
    pub source: String,
    pub iri: String,
    pub name: String,
    pub street: String,
    pub place: String,
    /// Where all this stands.
    pub triples: Vec<Triple>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Match {
    pub a: usize,
    pub b: usize,
    pub why: String,
}

pub struct Matches {
    pub firms: Vec<Firm>,
    pub pairs: Vec<Match>,
    /// For each firm, the first one of its group.
    pub group: Vec<usize>,
    at: HashMap<(String, String), usize>,
    /// `?a owl:sameAs ?b`, both ways round.
    pub(crate) store: Store,
}

struct Words {
    name: Vec<String>,
    street: Vec<String>,
    place: Vec<String>,
}

impl Matches {
    pub(crate) fn find(view: &View<'_>) -> Result<Self, Problem> {
        let mut firms: BTreeMap<(String, String), Firm> = BTreeMap::new();
        for source in &view.names {
            let (question, patterns) = &view.shape(source).firms;
            let found = view.ask_one(source, question)?;
            for row in found.each() {
                let firm = Firm {
                    source: source.clone(),
                    iri: row.text("firm"),
                    name: row.text("name"),
                    street: row.text("street"),
                    place: row.text("place"),
                    triples: Vec::new(),
                };
                // Of several names, the first in the alphabet.
                let key = (firm.source.clone(), firm.iri.clone());
                let kept = firms.entry(key).or_insert(firm);
                for triple in row.triples(patterns)? {
                    if !kept.triples.contains(&triple) {
                        kept.triples.push(triple);
                    }
                }
            }
        }
        let firms: Vec<Firm> = firms.into_values().collect();
        let pairs = pairs(&firms);
        let mut group: Vec<usize> = (0..firms.len()).collect();
        for pair in &pairs {
            let (a, b) = (root(&group, pair.a), root(&group, pair.b));
            group[a.max(b)] = a.min(b);
        }
        let group: Vec<usize> = (0..firms.len()).map(|at| root(&group, at)).collect();

        let store = Store::new().map_err(problem)?;
        let mut members: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
        for (at, first) in group.iter().enumerate() {
            members.entry(*first).or_default().push(at);
        }
        let node = |at: usize| NamedNode::new_unchecked(firms[at].iri.clone());
        for all in members.values() {
            for a in all {
                for b in all.iter().filter(|b| *b != a) {
                    let same = NamedNode::new_unchecked(SAME_AS);
                    let quad = Quad::new(node(*a), same, node(*b), GraphName::DefaultGraph);
                    store.insert(&quad).map_err(problem)?;
                }
            }
        }
        let at = firms.iter().enumerate();
        let at = at.map(|(at, firm)| ((firm.source.clone(), firm.iri.clone()), at));
        Ok(Self {
            at: at.collect(),
            pairs,
            group,
            firms,
            store,
        })
    }

    /// The group of a firm, as the place of its first member.
    pub fn group_of(&self, source: &str, firm: &Term) -> Option<usize> {
        let key = (source.to_string(), crate::graphs::text(firm));
        self.at.get(&key).map(|at| self.group[*at])
    }
}

fn root(group: &[usize], mut at: usize) -> usize {
    while group[at] != at {
        at = group[at];
    }
    at
}

fn pairs(firms: &[Firm]) -> Vec<Match> {
    let words: Vec<Words> = firms
        .iter()
        .map(|firm| Words {
            name: name_words(&firm.name),
            street: split(&firm.street),
            place: split(&firm.place),
        })
        .collect();
    // Compared are only those of one name, and in one town those that share a
    // word of the name or the street.
    let mut near: BTreeMap<(u8, Vec<String>), Vec<usize>> = BTreeMap::new();
    let mut towns_of: HashMap<&[String], BTreeSet<&[String]>> = HashMap::new();
    for (at, one) in words
        .iter()
        .enumerate()
        .filter(|(_, one)| !one.name.is_empty())
    {
        near.entry((1, one.name.clone())).or_default().push(at);
        if !one.place.is_empty() {
            let mut keys: BTreeSet<Vec<String>> = BTreeSet::new();
            keys.extend(one.name.iter().map(|word| vec![word.clone()]));
            keys.extend((!one.street.is_empty()).then(|| one.street.clone()));
            for key in keys {
                let key = [one.place.as_slice(), &["/".into()], &key].concat();
                near.entry((0, key)).or_default().push(at);
            }
            towns_of.entry(&one.name).or_default().insert(&one.place);
        }
    }
    let mut found: BTreeMap<(usize, usize), String> = BTreeMap::new();
    for all in near.values() {
        for (i, a) in all.iter().enumerate() {
            for b in &all[i + 1..] {
                if found.contains_key(&(*a.min(b), *a.max(b))) {
                    continue;
                }
                let one_town = towns_of
                    .get(words[*a].name.as_slice())
                    .is_none_or(|towns| towns.len() < 2);
                if let Some(why) = why_same(&words[*a], &words[*b], one_town) {
                    found.insert((*a.min(b), *a.max(b)), why);
                }
            }
        }
    }
    let all = found.into_iter();
    all.map(|((a, b), why)| Match { a, b, why }).collect()
}

/// Why two records are one firm, if they are. `one_town`: this name is known in
/// no more than one town.
fn why_same(a: &Words, b: &Words, one_town: bool) -> Option<String> {
    let both = |a: &[String], b: &[String]| !a.is_empty() && !b.is_empty();
    let known_places = both(&a.place, &b.place);
    if known_places && a.place != b.place {
        return None;
    }
    let same_street = both(&a.street, &b.street) && a.street == b.street;
    let other_street = both(&a.street, &b.street) && a.street != b.street;
    let alike = likeness(&a.name, &b.name);
    if alike == 100 && known_places {
        // A firm can have two buildings in one town.
        return Some("same name, same town".into());
    }
    if alike == 100 && one_town && a.name.len() > 1 {
        return Some("same name, known in one town only".into());
    }
    if !known_places {
        return None;
    }
    if same_street && alike >= 60 {
        return Some(format!("same street and town, name {alike}% alike"));
    }
    if same_street && (is_initials(&a.name, &b.name) || is_initials(&b.name, &a.name)) {
        return Some("same street and town, one name is the initials of the other".into());
    }
    if !other_street && alike >= 85 {
        return Some(format!("same town, name {alike}% alike"));
    }
    None
}

fn split(text: &str) -> Vec<String> {
    let text = text.to_lowercase().replace(['.', '\''], "");
    let words = text.split(|c: char| !c.is_alphanumeric());
    let long = |word: &str| {
        let at = SHORT.binary_search_by_key(&word, |(short, _)| short);
        at.map_or(word, |at| SHORT[at].1).to_string()
    };
    words.filter(|word| !word.is_empty()).map(long).collect()
}

fn name_words(name: &str) -> Vec<String> {
    let mut words = split(name);
    words.retain(|word| !FORMS.contains(&word.as_str()));
    words
}

/// In percent. A word with a slip in it counts for nine tenths.
fn likeness(a: &[String], b: &[String]) -> usize {
    let mut left: Vec<&String> = b.iter().collect();
    let mut shared = 0;
    for allowed in [false, true] {
        for word in a {
            // The exact ones first, each word once.
            if !allowed || !b.contains(word) {
                let hit = |other: &&String| {
                    if allowed {
                        is_slip(word, other)
                    } else {
                        word == *other
                    }
                };
                if let Some(at) = left.iter().position(hit) {
                    left.remove(at);
                    shared += if allowed { 90 } else { 100 };
                }
            }
        }
    }
    (2 * shared) / (a.len() + b.len()).max(1)
}

fn is_slip(a: &str, b: &str) -> bool {
    let long = a.chars().count().min(b.chars().count());
    let most = match long {
        0..=4 => return false,
        5..=7 => 1,
        _ => 2,
    };
    distance(a, b) <= most
}

fn distance(a: &str, b: &str) -> usize {
    let b: Vec<char> = b.chars().collect();
    let mut row: Vec<usize> = (0..=b.len()).collect();
    for (i, x) in a.chars().enumerate() {
        let mut before = row[0];
        row[0] = i + 1;
        for (j, y) in b.iter().enumerate() {
            let changed = before + usize::from(x != *y);
            before = row[j + 1];
            row[j + 1] = changed.min(row[j] + 1).min(before + 1);
        }
    }
    row[b.len()]
}

fn is_initials(short: &[String], long: &[String]) -> bool {
    let initials: String = long.iter().filter_map(|word| word.chars().next()).collect();
    short.len() == 1 && long.len() > 1 && short[0] == initials
}

#[cfg(test)]
mod tests {
    use super::*;

    fn same(a: [&str; 3], b: [&str; 3]) -> bool {
        let firm = |[name, street, place]: [&str; 3], iri: &str| Firm {
            source: "x".into(),
            iri: iri.into(),
            name: name.into(),
            street: street.into(),
            place: place.into(),
            triples: Vec::new(),
        };
        !pairs(&[firm(a, "a"), firm(b, "b")]).is_empty()
    }

    #[test]
    fn the_short_forms_are_in_order() {
        assert!(SHORT.windows(2).all(|two| two[0].0 < two[1].0));
    }

    #[test]
    fn one_firm_in_two_spellings() {
        let whole = [
            "Apex Precision Castings, Inc.",
            "12 Mill Street",
            "Dayton, OH",
        ];
        for other in [
            ["APEX PREC CASTINGS", "12 Mill St.", "DAYTON OH"],
            ["Apex Precison Castings LLC", "", "Dayton, OH"],
            ["APC", "12 Mill St", "Dayton, OH"],
            ["Apex Precision Castings", "", ""],
        ] {
            assert!(same(whole, other), "{other:?}");
        }
    }

    #[test]
    fn two_firms_that_look_alike() {
        let whole = [
            "Apex Precision Castings, Inc.",
            "12 Mill Street",
            "Dayton, OH",
        ];
        for other in [
            [
                "Apex Precision Castings, Inc.",
                "12 Mill Street",
                "Dayton, TN",
            ],
            ["Apex Precision Tooling", "40 Mill Street", "Dayton, OH"],
            ["Apex Precision", "", "Dayton, OH"],
            ["APC", "", "Dayton, OH"],
            ["", "12 Mill Street", "Dayton, OH"],
        ] {
            assert!(!same(whole, other), "{other:?}");
        }
    }
}
