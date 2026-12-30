//! Firms that several programs depend on alone, with the triples that show it.

use std::collections::{BTreeMap, BTreeSet};

use serde::Serialize;

use crate::graphs::{Citation, Problem, Triple, View};

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Dependence {
    pub source: String,
    pub program: String,
    pub item: String,
    pub words: String,
    /// 1 delivers the part, 2 delivers to who does.
    pub depth: String,
    /// Places in `Report::citations`.
    pub cited: Vec<usize>,
}

/// How one graph has the firm.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize)]
pub struct Record {
    pub graph: String,
    pub iri: String,
    pub name: String,
    /// Its name and address.
    pub cited: Vec<usize>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Bottleneck {
    /// As the first graph calls it.
    pub firm: String,
    pub records: Vec<Record>,
    /// Why the records were taken for one firm.
    pub because: Vec<String>,
    pub programs: BTreeSet<String>,
    pub needs: Vec<Dependence>,
    /// The longest wait on record, in days.
    pub waits: Option<u64>,
    pub waits_cited: Vec<usize>,
}

/// It holds for what the caller sees: a second maker they may not see is not
/// hinted at.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Default)]
pub struct Report {
    pub bottlenecks: Vec<Bottleneck>,
    pub citations: Vec<CitationOut>,
}

pub type CitationOut = BTreeMap<&'static str, String>;

#[derive(Default)]
struct Cited {
    at: BTreeMap<Citation, usize>,
    all: Vec<Citation>,
}

impl Cited {
    fn add(&mut self, found: Vec<Citation>, to: &mut Vec<usize>) {
        for one in found {
            let next = self.all.len();
            let at = *self.at.entry(one.clone()).or_insert(next);
            if at == next {
                self.all.push(one);
            }
            if !to.contains(&at) {
                to.push(at);
            }
        }
    }
}

/// Days, and the graph and triples that say so.
type Wait<'a> = (u64, &'a str, Vec<Triple>);

struct Need<'a> {
    source: &'a str,
    program: String,
    item: String,
    words: String,
    depth: String,
    makers: BTreeMap<usize, Vec<Triple>>,
}

impl View<'_> {
    /// Firms without which at least `programs` programs lack a critical part.
    pub fn bottlenecks(&self, programs: usize) -> Result<Report, Problem> {
        let matches = self.matches()?;
        let mut needs: BTreeMap<(&str, String, String), Need<'_>> = BTreeMap::new();
        for source in &self.names {
            for (question, patterns) in &self.shape(source).supplies {
                let rows = self.ask_one(source, question)?;
                for row in rows.each() {
                    // A maker without a name that the caller sees still counts,
                    // or another one would look like the only one.
                    let Some(firm) = row.get("firm") else {
                        continue;
                    };
                    let group = matches.group_of(source, firm).unwrap_or(usize::MAX);
                    let (item, depth) = (row.text("item"), row.text("depth"));
                    let need = needs
                        .entry((source, item.clone(), depth.clone()))
                        .or_insert_with(|| Need {
                            source,
                            program: row.text("program"),
                            item,
                            words: row.text("words"),
                            depth,
                            makers: BTreeMap::new(),
                        });
                    let triples = need.makers.entry(group).or_default();
                    triples.extend(row.triples(patterns)?);
                }
            }
        }

        let mut by_firm: BTreeMap<usize, Vec<&Need<'_>>> = BTreeMap::new();
        for need in needs.values().filter(|need| need.makers.len() == 1) {
            let group = *need.makers.keys().next().unwrap_or(&usize::MAX);
            if group != usize::MAX {
                by_firm.entry(group).or_default().push(need);
            }
        }
        let mut waits: BTreeMap<usize, Vec<Wait<'_>>> = BTreeMap::new();
        for source in &self.names {
            if let Some((question, patterns)) = &self.shape(source).waits {
                for row in self.ask_one(source, question)?.each() {
                    let group = row
                        .get("firm")
                        .and_then(|firm| matches.group_of(source, firm));
                    if let (Some(group), Ok(days)) = (group, row.text("days").parse()) {
                        let all = waits.entry(group).or_default();
                        all.push((days, source, row.triples(patterns)?));
                    }
                }
            }
        }

        let mut cited = Cited::default();
        let mut found = Vec::new();
        for (group, needs) in by_firm {
            let all: BTreeSet<String> = needs.iter().map(|need| need.program.clone()).collect();
            if all.len() < programs {
                continue;
            }
            let mut records = Vec::new();
            let members = matches.firms.iter().zip(&matches.group);
            for (firm, _) in members.filter(|(_, its)| **its == group) {
                let mut its = Vec::new();
                for triple in &firm.triples {
                    cited.add(self.cite(&firm.source, triple)?, &mut its);
                }
                records.push(Record {
                    graph: firm.source.clone(),
                    iri: firm.iri.clone(),
                    name: firm.name.clone(),
                    cited: its,
                });
            }
            let longest = waits
                .get(&group)
                .and_then(|all| all.iter().max_by_key(|one| one.0));
            let mut waits_cited = Vec::new();
            if let Some((_, source, triples)) = longest {
                for triple in triples {
                    cited.add(self.cite(source, triple)?, &mut waits_cited);
                }
            }
            let mut depends = Vec::new();
            for need in needs {
                let mut its = Vec::new();
                for triple in need.makers.values().flatten() {
                    cited.add(self.cite(need.source, triple)?, &mut its);
                }
                depends.push(Dependence {
                    source: need.source.into(),
                    program: need.program.clone(),
                    item: need.item.clone(),
                    words: need.words.clone(),
                    depth: need.depth.clone(),
                    cited: its,
                });
            }
            let because = matches
                .pairs
                .iter()
                .filter(|pair| matches.group[pair.a] == group);
            found.push(Bottleneck {
                firm: matches.firms[group].name.clone(),
                records,
                because: because
                    .map(|pair| {
                        let (a, b) = (&matches.firms[pair.a], &matches.firms[pair.b]);
                        format!(
                            "{:?} in {} and {:?} in {}: {}",
                            a.name, a.source, b.name, b.source, pair.why
                        )
                    })
                    .collect(),
                programs: all,
                needs: depends,
                waits: longest.map(|one| one.0),
                waits_cited,
            });
        }
        found.sort_by(|a, b| {
            let size = |one: &Bottleneck| (one.programs.len(), one.needs.len());
            size(b)
                .cmp(&size(a))
                .then_with(|| a.records.cmp(&b.records))
        });
        let citations = cited.all.into_iter().map(|one| {
            BTreeMap::from([
                ("graph", one.source),
                ("marking", one.marking),
                ("subject", one.subject),
                ("predicate", one.predicate),
                ("object", one.object),
            ])
        });
        Ok(Report {
            bottlenecks: found,
            citations: citations.collect(),
        })
    }
}

impl Report {
    /// In sentences, each with the triples it rests on. What stands in quotes is
    /// from the graphs, letter by letter.
    pub fn text(&self) -> String {
        let mut text = String::new();
        let marks = |cited: &[usize]| -> String {
            cited.iter().map(|at| format!("[{}]", at + 1)).collect()
        };
        for one in &self.bottlenecks {
            for need in &one.needs {
                // The record this graph has, so that the sentence shows its name.
                let its = |record: &&Record| record.graph == need.source;
                let Some(record) = one.records.iter().find(its) else {
                    continue;
                };
                let what = if need.depth == "1" {
                    "makes"
                } else {
                    "supplies the maker of"
                };
                text += &format!(
                    "Only {:?} {what} {:?} for {:?} {}{}\n",
                    record.name,
                    need.words,
                    need.program,
                    marks(&need.cited),
                    marks(&record.cited)
                );
            }
            if let (Some(days), Some(record)) = (one.waits, one.records.first()) {
                let cited = (marks(&record.cited), marks(&one.waits_cited));
                let name = &record.name;
                text += &format!(
                    "The wait at {name:?} is \"{days}\" days {}{}\n",
                    cited.0, cited.1
                );
            }
        }
        text
    }
}
