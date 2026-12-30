//! Several graphs that stay apart, and what one caller sees of them.
//!
//! A question names each graph with `SERVICE <urn:graph:NAME> { … }`. That part
//! runs inside the graph's own store, limited to the caller's markings before a
//! single triple is read. Only the bindings leave it, and are joined here.

use std::collections::{BTreeMap, HashMap};
use std::fmt;
use std::sync::{Arc, Mutex, PoisonError};

use oxigraph::io::RdfFormat;
use oxigraph::model::{GraphName, NamedNode, Quad, Term, Variable};
use oxigraph::sparql::{
    DefaultServiceHandler, QueryResults, QuerySolution, QuerySolutionIter, SparqlEvaluator,
};
use oxigraph::store::Store;
use oxiri::Iri;
use spargebra::algebra::GraphPattern;
use spargebra::{Query, SparqlParser};

use crate::matching::Matches;
use crate::order::settle;
use crate::policy::{Attributes, Policy};
use crate::shape::Shape;

pub const PREFIX: &str = "urn:graph:";
/// The graph of matches between the others (`matching.rs`).
pub const LINKS: &str = "urn:graph:links";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Problem(pub String);

impl fmt::Display for Problem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Problem {}

pub(crate) fn problem(what: impl fmt::Display) -> Problem {
    Problem(what.to_string())
}

/// One graph and what its words mean.
pub struct Source {
    pub store: Store,
    pub shape: Shape,
}

pub struct Graphs {
    pub(crate) sources: BTreeMap<String, Source>,
    policy: Policy,
    /// By what the caller may see. The stores do not change after they are read.
    matches: Mutex<HashMap<Seen, Arc<Matches>>>,
}

/// The graphs and the markings somebody may see.
type Seen = (Vec<String>, Vec<NamedNode>);

/// The graphs as one caller sees them.
pub struct View<'a> {
    pub(crate) graphs: &'a Graphs,
    /// In order.
    pub(crate) names: Vec<String>,
    pub(crate) markings: Vec<NamedNode>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Table {
    pub columns: Vec<String>,
    pub rows: Vec<Vec<Option<Term>>>,
}

pub type Triple = [Term; 3];

/// A triple with where it stands.
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct Citation {
    pub source: String,
    pub marking: String,
    pub subject: String,
    pub predicate: String,
    pub object: String,
}

impl Graphs {
    pub fn new(policy: Policy) -> Self {
        Self {
            sources: BTreeMap::new(),
            policy,
            matches: Mutex::default(),
        }
    }

    /// Reads N-Quads. A triple without a marking stops it: nobody has said who
    /// may see that one.
    pub fn read(&mut self, name: &str, shape: Shape, quads: &[u8]) -> Result<(), Problem> {
        let store = Store::new().map_err(problem)?;
        let mut loader = store.bulk_loader();
        loader
            .load_from_slice(RdfFormat::NQuads, quads)
            .map_err(problem)?;
        loader.commit().map_err(problem)?;
        self.add(name, shape, store)
    }

    pub fn add(&mut self, name: &str, shape: Shape, store: Store) -> Result<(), Problem> {
        let mut open =
            store.quads_for_pattern(None, None, None, Some(GraphName::DefaultGraph.as_ref()));
        if open.next().is_some() {
            return Err(Problem(format!("{name} has triples without a marking")));
        }
        if format!("{PREFIX}{name}") == LINKS || self.sources.contains_key(name) {
            return Err(Problem(format!("there is a graph {name} already")));
        }
        self.sources.insert(name.into(), Source { store, shape });
        self.matches = Mutex::default();
        Ok(())
    }

    pub fn view(&self, who: &Attributes) -> View<'_> {
        let names = self.sources.keys();
        View {
            graphs: self,
            names: names
                .filter(|name| self.policy.may_ask(name, who))
                .cloned()
                .collect(),
            markings: self.policy.markings_for(who),
        }
    }
}

impl View<'_> {
    /// Asks a question over several graphs.
    pub fn ask(&self, question: &str) -> Result<Table, Problem> {
        let query = SparqlParser::new().parse_query(question).map_err(problem)?;
        let query = settle(query).map_err(Problem)?;
        let services = Services {
            stores: self
                .names
                .iter()
                .map(|name| {
                    let iri = format!("{PREFIX}{name}");
                    (iri, self.graphs.sources[name].store.clone())
                })
                .collect(),
            links: if question.contains(LINKS) {
                Some(self.matches()?)
            } else {
                None
            },
            markings: self.markings.clone(),
            asked: Mutex::default(),
        };
        // What stands outside of SERVICE finds nothing: this store is empty.
        let nothing = Store::new().map_err(problem)?;
        let prepared = SparqlEvaluator::new()
            .with_default_service_handler(services)
            .for_query(query)
            .on_store(&nothing);
        table(prepared.execute().map_err(problem)?)
    }

    /// Asks one graph.
    pub fn ask_one(&self, name: &str, question: &str) -> Result<Table, Problem> {
        if !self.names.iter().any(|one| one == name) {
            return Err(no_such(name));
        }
        let query = SparqlParser::new().parse_query(question).map_err(problem)?;
        let query = settle(query).map_err(Problem)?;
        table(run(
            &self.graphs.sources[name].store,
            query,
            &self.markings,
        )?)
    }

    /// Which of these triples the caller may see, with their markings. A triple
    /// may stand under several.
    pub fn cite(&self, source: &str, triple: &Triple) -> Result<Vec<Citation>, Problem> {
        let (Term::NamedNode(s), Term::NamedNode(p)) = (&triple[0], &triple[1]) else {
            return Ok(Vec::new());
        };
        if !self.names.iter().any(|one| one == source) {
            return Ok(Vec::new());
        }
        let store = &self.graphs.sources[source].store;
        let mut found = Vec::new();
        for marking in &self.markings {
            let quad = Quad::new(s.clone(), p.clone(), triple[2].clone(), marking.clone());
            if store.contains(&quad).map_err(problem)? {
                found.push(Citation {
                    source: source.into(),
                    marking: marking.as_str().into(),
                    subject: s.as_str().into(),
                    predicate: p.as_str().into(),
                    object: text(&triple[2]),
                });
            }
        }
        Ok(found)
    }

    /// Who is who across the graphs, from nothing but what this caller sees.
    pub fn matches(&self) -> Result<Arc<Matches>, Problem> {
        let key = (self.names.clone(), self.markings.clone());
        let kept = || {
            self.graphs
                .matches
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
        };
        if let Some(matches) = kept().get(&key) {
            return Ok(matches.clone());
        }
        let matches = Arc::new(Matches::find(self)?);
        kept().insert(key, matches.clone());
        Ok(matches)
    }
}

/// The words of a term, without quotes or brackets.
pub fn text(term: &Term) -> String {
    match term {
        Term::NamedNode(node) => node.as_str().into(),
        Term::Literal(literal) => literal.value().into(),
        other => other.to_string(),
    }
}

fn no_such(name: &str) -> Problem {
    // The same for one that is hidden.
    Problem(format!("there is no graph {name}"))
}

/// Asks one store for what these markings hold, and nothing else.
fn run(
    store: &Store,
    query: Query,
    markings: &[NamedNode],
) -> Result<QueryResults<'static>, Problem> {
    let mut prepared = SparqlEvaluator::new().for_query(query);
    let dataset = prepared.dataset_mut();
    dataset.set_default_graph(markings.iter().cloned().map(GraphName::from).collect());
    dataset.set_available_named_graphs(markings.iter().cloned().map(Into::into).collect());
    prepared.on_store(store).execute().map_err(problem)
}

/// All rows. Those of a question without an order come sorted (`order.rs`).
fn table(results: QueryResults<'_>) -> Result<Table, Problem> {
    match results {
        QueryResults::Solutions(solutions) => {
            let variables = solutions.variables().to_vec();
            let mut rows = Vec::new();
            for solution in solutions {
                let solution = solution.map_err(problem)?;
                rows.push(variables.iter().map(|v| solution.get(v).cloned()).collect());
            }
            Ok(Table {
                columns: variables.iter().map(|v| v.as_str().into()).collect(),
                rows,
            })
        }
        QueryResults::Boolean(yes) => Ok(Table {
            columns: vec!["answer".into()],
            rows: vec![vec![Some(oxigraph::model::Literal::from(yes).into())]],
        }),
        QueryResults::Graph(_) => Err(Problem("only SELECT and ASK are supported".into())),
    }
}

type Answer = (Arc<[Variable]>, Vec<Vec<Option<Term>>>);

struct Services {
    stores: HashMap<String, Store>,
    links: Option<Arc<Matches>>,
    markings: Vec<NamedNode>,
    /// A join can ask the same thing again for every row.
    asked: Mutex<HashMap<(String, String), Arc<Answer>>>,
}

impl Services {
    fn answer(&self, name: &str, pattern: &GraphPattern) -> Result<Arc<Answer>, Problem> {
        let mut asked = self.asked.lock().unwrap_or_else(PoisonError::into_inner);
        let key = (name.to_string(), pattern.to_string());
        if let Some(answer) = asked.get(&key) {
            return Ok(answer.clone());
        }
        let query = Query::Select {
            dataset: None,
            pattern: pattern.clone(),
            base_iri: None,
        };
        let results = match (&self.links, self.stores.get(name)) {
            (Some(links), None) if name == LINKS => SparqlEvaluator::new()
                .for_query(query)
                .on_store(&links.store)
                .execute()
                .map_err(problem)?,
            (_, Some(store)) => run(store, query, &self.markings)?,
            _ => return Err(no_such(name.strip_prefix(PREFIX).unwrap_or(name))),
        };
        let QueryResults::Solutions(solutions) = results else {
            return Err(Problem("a graph gave no rows".into()));
        };
        let variables: Arc<[Variable]> = solutions.variables().into();
        let mut rows = Vec::new();
        for solution in solutions {
            let solution = solution.map_err(problem)?;
            rows.push(variables.iter().map(|v| solution.get(v).cloned()).collect());
        }
        let answer = Arc::new((variables, rows));
        asked.insert(key, answer.clone());
        Ok(answer)
    }
}

impl DefaultServiceHandler for Services {
    type Error = Problem;

    fn handle(
        &self,
        name: &NamedNode,
        pattern: &GraphPattern,
        _: Option<&Iri<String>>,
    ) -> Result<QuerySolutionIter<'static>, Problem> {
        let answer = self.answer(name.as_str(), pattern)?;
        let variables = answer.0.clone();
        let rows = (0..answer.1.len()).map({
            let variables = variables.clone();
            move |at| {
                Ok(QuerySolution::from((
                    variables.clone(),
                    answer.1[at].clone(),
                )))
            }
        });
        Ok(QuerySolutionIter::new(variables, rows))
    }
}
