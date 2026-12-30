//! How one graph says the things that all of them say in some way: who a firm
//! is, and which part comes from whom. Each graph keeps its own words.

use oxigraph::model::{NamedNode, Term};

use crate::graphs::{Problem, Table, Triple, View};

/// The triples behind one row: names of columns (`?x`) or IRIs.
pub type Pattern = [String; 3];

#[derive(Debug, Clone, Default)]
pub struct Shape {
    /// `?firm ?name`, and `?street ?place` where there are any. A place is
    /// "town, state". With the triples behind them.
    pub firms: (String, Vec<Pattern>),
    /// A critical part and who makes it: `?item ?words ?program ?firm ?depth`.
    /// Depth 1 delivers the part, 2 delivers to who does.
    pub supplies: Vec<(String, Vec<Pattern>)>,
    /// How busy a firm is: `?firm ?days`.
    pub waits: Option<(String, Vec<Pattern>)>,
}

/// One row, by the names of its columns.
pub struct Row<'a> {
    table: &'a Table,
    row: &'a [Option<Term>],
}

impl Table {
    pub fn each(&self) -> impl Iterator<Item = Row<'_>> {
        self.rows.iter().map(|row| Row { table: self, row })
    }
}

impl Row<'_> {
    pub fn get(&self, column: &str) -> Option<&Term> {
        let at = self.table.columns.iter().position(|one| one == column)?;
        self.row[at].as_ref()
    }

    pub fn text(&self, column: &str) -> String {
        self.get(column)
            .map(crate::graphs::text)
            .unwrap_or_default()
    }

    /// The triples this row came from, as they stand in the graph.
    pub fn triples(&self, patterns: &[Pattern]) -> Result<Vec<Triple>, Problem> {
        let mut found = Vec::new();
        for pattern in patterns {
            let mut parts = Vec::new();
            for part in pattern {
                parts.push(match part.strip_prefix('?') {
                    Some(column) => self.get(column).cloned(),
                    None => Some(NamedNode::new(part).map_err(crate::graphs::problem)?.into()),
                });
            }
            // An optional part that is not there leaves its triple out.
            if let [Some(s), Some(p), Some(o)] = parts.as_slice() {
                found.push([s.clone(), p.clone(), o.clone()]);
            }
        }
        Ok(found)
    }
}

impl View<'_> {
    pub(crate) fn shape(&self, name: &str) -> &Shape {
        &self.graphs.sources[name].shape
    }
}
