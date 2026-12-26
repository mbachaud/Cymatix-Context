//! What an answer delivers under several settings, without a server:
//!
//!     cargo run --release -p cymatix-core --example delivered -- \
//!         <store.db> <needles.json> <gold_paths.json> <out.json> <threads> <NAME=settings.toml>...
//!
//! A question counts as answered when the answer holds a piece of a right
//! file. Compares every setting with the first one, question by question, and
//! takes the settings in turns, so all of them meet the same load.

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::Instant;

use cymatix_core::config::Config;
use cymatix_core::store::Store;
use cymatix_core::window::{build_window, WindowRequest};
use serde_json::{json, Value};

/// The frozen clock of the board (`build_fixture.NOW`).
const NOW: f64 = 1_798_000_000.0;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [store, needles, gold, out, threads, arms @ ..] = args.as_slice() else {
        panic!("usage: delivered <store> <needles> <gold> <out> <threads> <NAME=settings>...");
    };
    let threads: usize = threads.parse().expect("threads");
    let read = |path: &str| std::fs::read_to_string(path).unwrap_or_else(|e| panic!("{path}: {e}"));
    let env = |name: &str| std::env::var(name).ok();
    let arms: Vec<(String, Config)> = arms
        .iter()
        .map(|arm| {
            let (name, path) = arm.split_once('=').expect("NAME=settings");
            let (config, warnings) = Config::load(Some(Path::new(path)), &env).expect("config");
            warnings.iter().for_each(|w| eprintln!("{name}: {w}"));
            (name.to_string(), config)
        })
        .collect();
    let needles: Value = serde_json::from_str(&read(needles)).unwrap();
    let gold: HashMap<String, HashSet<String>> = serde_json::from_str(&read(gold)).unwrap();
    let needles: Vec<(&str, &str)> = needles["needles"]
        .as_array()
        .unwrap()
        .iter()
        .map(|n| (n["name"].as_str().unwrap(), n["query"].as_str().unwrap()))
        .filter(|(name, _)| gold.contains_key(*name))
        .collect();
    let stores: Vec<Store> = arms
        .iter()
        .map(|(_, config)| Store::open(Path::new(store), config).expect("store"))
        .collect();

    let next = AtomicUsize::new(0);
    let rows = Mutex::new(Vec::new());
    std::thread::scope(|scope| {
        for _ in 0..threads {
            scope.spawn(|| loop {
                let at = next.fetch_add(1, Ordering::Relaxed);
                let Some((name, query)) = needles.get(at) else {
                    break;
                };
                // Every setting goes first equally often. The unmeasured
                // question before them warms the cache for all alike.
                let answer = |arm: usize| {
                    let reader = stores[arm].reader().expect("reader");
                    let request = WindowRequest {
                        query,
                        caller_class: "generic",
                        ..WindowRequest::default()
                    };
                    let started = Instant::now();
                    let window = build_window(&reader, &request, &arms[arm].1, NOW, None);
                    let ms = started.elapsed().as_secs_f64() * 1000.0;
                    (window.expect(name), ms)
                };
                answer(at % arms.len());
                let mut row = serde_json::Map::new();
                for turn in 0..arms.len() {
                    let arm = (at + turn) % arms.len();
                    let (window, ms) = answer(arm);
                    let sources: Vec<&str> = window
                        .documents
                        .iter()
                        .map(|d| d.source_id.as_deref().unwrap_or(""))
                        .collect();
                    let hit = sources
                        .iter()
                        .any(|s| gold[*name].iter().any(|g| s.ends_with(&format!("/{g}"))));
                    let distinct = sources.iter().collect::<HashSet<_>>().len();
                    let right: HashSet<&String> = gold[*name]
                        .iter()
                        .filter(|g| sources.iter().any(|s| s.ends_with(&format!("/{g}"))))
                        .collect();
                    row.insert(
                        arms[arm].0.clone(),
                        json!({
                            "hit": hit, "ms": ms, "seats": sources.len(), "sources": distinct,
                            "right_files": right.len(), "chars": window.text.chars().count(),
                            "ids": window.gene_ids,
                        }),
                    );
                }
                rows.lock().unwrap().push((name.to_string(), row));
            });
        }
    });
    let mut rows = rows.into_inner().unwrap();
    rows.sort_by(|a, b| a.0.cmp(&b.0));

    println!("{} questions", rows.len());
    let first = &arms[0].0;
    for (name, _) in &arms {
        let all = |key: &str| -> Vec<f64> {
            let mut all: Vec<f64> = rows
                .iter()
                .map(|(_, r)| r[name][key].as_f64().unwrap())
                .collect();
            all.sort_by(f64::total_cmp);
            all
        };
        let mean = |key: &str| all(key).iter().sum::<f64>() / rows.len() as f64;
        let ms = all("ms");
        let hit = |r: &serde_json::Map<String, Value>, arm: &str| r[arm]["hit"] == true;
        let count = |f: &dyn Fn(&serde_json::Map<String, Value>) -> bool| {
            rows.iter().filter(|(_, r)| f(r)).count()
        };
        println!(
            "{name:12} hits {} (+{} -{}) other answers {} | seats {:.1} files {:.1} right files {:.3} chars {:.0} | p50 {:.1} ms p95 {:.1} ms",
            count(&|r| hit(r, name)),
            count(&|r| hit(r, name) && !hit(r, first)),
            count(&|r| !hit(r, name) && hit(r, first)),
            count(&|r| r[name]["ids"] != r[first]["ids"]),
            mean("seats"),
            mean("sources"),
            mean("right_files"),
            mean("chars"),
            ms[(ms.len() - 1) / 2],
            ms[(ms.len() - 1) * 95 / 100],
        );
    }
    let report: serde_json::Map<String, Value> = rows
        .into_iter()
        .map(|(n, r)| (n, Value::Object(r)))
        .collect();
    std::fs::write(out, serde_json::to_string(&report).unwrap()).expect("write");
}
