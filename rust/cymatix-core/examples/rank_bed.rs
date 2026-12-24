//! Compares retrieval on a whole bed with a recorded board, without a server:
//!
//!     cargo run --release -p cymatix-core --example rank_bed -- \
//!         <store.db> <cymatix.toml> <needles.json> <gold.json> <board.jsonl> [threads]
//!
//! It checks the rank of the first gold document, and that every document the
//! board delivered is among those retrieved. Prints the first differences and
//! exits 1 if there are any.

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::Instant;

use cymatix_core::config::Config;
use cymatix_core::retrieve::{retrieve, RetrieveRequest};
use cymatix_core::signals;
use cymatix_core::store::Store;
use serde_json::Value;

/// The frozen clock of the board (`build_fixture.NOW`).
const NOW: f64 = 1_798_000_000.0;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [store, config, needles, gold, board, rest @ ..] = args.as_slice() else {
        panic!("usage: rank_bed <store> <config> <needles> <gold> <board> [threads]");
    };
    let threads: usize = rest.first().map_or(1, |n| n.parse().expect("threads"));
    let read = |path: &str| std::fs::read_to_string(path).unwrap_or_else(|e| panic!("{path}: {e}"));
    let env = |name: &str| std::env::var(name).ok();
    let (config, warnings) = Config::load(Some(Path::new(config)), &env).expect("config");
    warnings.iter().for_each(|w| eprintln!("{w}"));

    let needles: Value = serde_json::from_str(&read(needles)).unwrap();
    let needles = needles["needles"].as_array().unwrap();
    let gold: HashMap<String, HashSet<String>> = serde_json::from_str(&read(gold)).unwrap();
    let board: HashMap<String, Value> = read(board)
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap())
        .map(|row| (row["needle"].as_str().unwrap().to_string(), row))
        .collect();
    assert_eq!(needles.len(), board.len(), "the board has other questions");

    let opened = Instant::now();
    let store = Store::open(Path::new(store), &config).expect("store");
    println!("opened in {:.2} s", opened.elapsed().as_secs_f64());

    let next = AtomicUsize::new(0);
    let differences = Mutex::new(Vec::new());
    let times = Mutex::new(Vec::new());
    std::thread::scope(|scope| {
        for _ in 0..threads {
            scope.spawn(|| {
                while let Some(needle) = needles.get(next.fetch_add(1, Ordering::Relaxed)) {
                    let name = needle["name"].as_str().unwrap();
                    let query = needle["query"].as_str().unwrap();
                    let started = Instant::now();
                    let (domains, entities) = signals::extract(query);
                    let class = signals::classify(query).cls;
                    let by_class = &config.retrieval.rerank_combinator_by_class;
                    let request = RetrieveRequest {
                        query: Some(query),
                        domains: &domains,
                        entities: &entities,
                        max_genes: config.budget.max_genes_per_turn as usize,
                        party: None,
                        combinator: by_class.get(class).map(String::as_str),
                        rerank: None,
                        links: Default::default(),
                    };
                    let reader = store.reader().expect("reader");
                    let found = retrieve(&reader, &request, &config, NOW, None).expect(name);
                    let ms = started.elapsed().as_secs_f64() * 1000.0;
                    times.lock().unwrap().push(ms);

                    let gold = gold.get(name);
                    let rank = found
                        .ranked
                        .iter()
                        .position(|id| gold.is_some_and(|g| g.contains(id)))
                        .map(|at| at + 1);
                    let want = &board[name];
                    let want_rank = want["final_rank_of_first_gold"].as_u64().map(|r| r as usize);
                    let retrieved: HashSet<&str> =
                        found.documents.iter().map(|d| d.gene_id.as_str()).collect();
                    let missing = want["delivered_gene_ids"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .filter(|id| !retrieved.contains(id.as_str().unwrap()))
                        .count();
                    if rank != want_rank || missing > 0 {
                        differences.lock().unwrap().push(format!(
                            "{name}: rank {rank:?}, board {want_rank:?}; {missing} delivered not retrieved"
                        ));
                    }
                }
            });
        }
    });

    let mut times = times.into_inner().unwrap();
    times.sort_by(f64::total_cmp);
    let at = |share: f64| times[((times.len() - 1) as f64 * share) as usize];
    println!("p50 {:.1} ms, p95 {:.1} ms", at(0.5), at(0.95));
    let mut differences = differences.into_inner().unwrap();
    differences.sort();
    println!("{} questions, {} differ", times.len(), differences.len());
    differences.iter().take(20).for_each(|d| println!("  {d}"));
    std::process::exit((!differences.is_empty()) as i32);
}
