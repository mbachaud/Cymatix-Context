//! Which definitions matter most to the code that was found
//! (`symbol_pagerank.py`): PageRank over "this chunk refers to that symbol",
//! started from the chunks that were found.

use std::collections::{BTreeSet, HashMap, HashSet};

use indexmap::IndexMap;

use crate::pytext::py_sum;

const DAMPING: f64 = 0.85;
const MAX_ROUNDS: usize = 50;
const SETTLED: f64 = 1.0e-6;
/// How much likelier the walk restarts at a chunk that was found.
const FOUND_WEIGHT: f64 = 11.0;

/// The rank of each `wanted` definition. An edge is `(chunk, definition)`;
/// `found` are the chunks retrieval returned.
pub fn centrality(
    wanted: &[String],
    edges: &[(String, String)],
    found: &[String],
) -> IndexMap<String, f64> {
    let nodes: BTreeSet<&str> = edges
        .iter()
        .flat_map(|(a, b)| [a.as_str(), b.as_str()])
        .chain(wanted.iter().map(String::as_str))
        .collect();
    let n = nodes.len();
    if n <= 1 {
        return wanted.iter().map(|id| (id.clone(), 0.0)).collect();
    }
    let place: HashMap<&str, usize> = nodes.iter().copied().zip(0..).collect();
    let mut links: Vec<Vec<usize>> = vec![Vec::new(); n];
    for (a, b) in edges.iter().filter(|(a, b)| a != b) {
        links[place[a.as_str()]].push(place[b.as_str()]);
    }

    let found: HashSet<&str> = found.iter().map(String::as_str).collect();
    let weights: Vec<f64> = nodes
        .iter()
        .map(|id| {
            if found.contains(id) {
                FOUND_WEIGHT
            } else {
                1.0
            }
        })
        .collect();
    let total = py_sum(weights.iter().copied());
    let restart: Vec<f64> = weights.iter().map(|w| w / total).collect();

    let mut rank = vec![1.0 / n as f64; n];
    for _ in 0..MAX_ROUNDS {
        // A node without links sends its rank back to the start.
        let stuck = py_sum((0..n).filter(|i| links[*i].is_empty()).map(|i| rank[i]));
        let mut next: Vec<f64> = restart
            .iter()
            .map(|p| (1.0 - DAMPING) * p + DAMPING * stuck * p)
            .collect();
        for (from, to) in links.iter().enumerate() {
            let share = DAMPING * rank[from] / to.len() as f64;
            for node in to {
                next[*node] += share;
            }
        }
        let change = py_sum(next.iter().zip(&rank).map(|(a, b)| (a - b).abs()));
        rank = next;
        if change < SETTLED {
            break;
        }
    }
    let sum = py_sum(rank.iter().copied());
    let sum = if sum == 0.0 { 1.0 } else { sum };
    wanted
        .iter()
        .map(|id| (id.clone(), rank[place[id.as_str()]] / sum))
        .collect()
}
