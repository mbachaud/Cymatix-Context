//! How long questions take with rephrasings, and with one search each,
//! without a server:
//!
//!     cargo run --release -p cymatix-core --example rephrased -- \
//!         <store.db> <settings.toml> <questions.jsonl> <callers> [seconds]
//!
//! A line of the questions is `{"query": "...", "rephrasings": ["..."]}`. Each
//! caller asks its next question as soon as it has the last answer. The arms
//! take turns, and an unmeasured round comes first.

use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use cymatix_core::config::Config;
use cymatix_core::store::Store;
use cymatix_core::window::{build_window, WindowRequest};
use serde_json::Value;

/// The frozen clock of the board (`build_fixture.NOW`).
const NOW: f64 = 1_798_000_000.0;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [store, config, questions, callers, rest @ ..] = args.as_slice() else {
        panic!("usage: rephrased <store> <settings> <questions> <callers> [seconds]");
    };
    let callers: usize = callers.parse().expect("callers");
    let seconds: u64 = rest.first().map_or(10, |s| s.parse().expect("seconds"));
    let env = |name: &str| std::env::var(name).ok();
    let (config, _) = Config::load(Some(Path::new(config)), &env).expect("config");
    let questions: Vec<(String, Vec<String>)> = std::fs::read_to_string(questions)
        .expect("questions")
        .lines()
        .map(|line| {
            let row: Value = serde_json::from_str(line).unwrap();
            let rephrasings = serde_json::from_value(row["rephrasings"].clone()).unwrap();
            (row["query"].as_str().unwrap().to_string(), rephrasings)
        })
        .collect();
    let store = Store::open(Path::new(store), &config).expect("store");

    let ask = |query: &str, rephrasings: &[String]| {
        let reader = store.reader().expect("reader");
        let request = WindowRequest {
            query,
            rephrasings,
            caller_class: "generic",
            ..WindowRequest::default()
        };
        build_window(&reader, &request, &config, NOW, None).expect("answer");
    };
    let arms: [(&str, &(dyn Fn(usize) + Sync)); 3] = [
        ("question alone", &|at| ask(&questions[at].0, &[])),
        ("with rephrasings", &|at| {
            ask(&questions[at].0, &questions[at].1)
        }),
        ("each on its own", &|at| {
            ask(&questions[at].0, &[]);
            questions[at].1.iter().for_each(|text| ask(text, &[]));
        }),
    ];
    for is_measured in [false, true] {
        for (name, arm) in &arms {
            let next = AtomicUsize::new(0);
            let times = Mutex::new(Vec::new());
            let started = Instant::now();
            let until = started + Duration::from_secs(if is_measured { seconds } else { 3 });
            std::thread::scope(|scope| {
                for _ in 0..callers {
                    scope.spawn(|| {
                        while Instant::now() < until {
                            let at = next.fetch_add(1, Ordering::Relaxed) % questions.len();
                            let asked = Instant::now();
                            arm(at);
                            let ms = asked.elapsed().as_secs_f64() * 1000.0;
                            times.lock().unwrap().push(ms);
                        }
                    });
                }
            });
            if !is_measured {
                continue;
            }
            let mut times = times.into_inner().unwrap();
            times.sort_by(f64::total_cmp);
            let at = |share: f64| times[((times.len() - 1) as f64 * share) as usize];
            println!(
                "{callers} callers, {name:16} n {:5}  p50 {:7.1} ms  p95 {:7.1} ms  {:6.1} questions/s",
                times.len(),
                at(0.5),
                at(0.95),
                times.len() as f64 / started.elapsed().as_secs_f64()
            );
        }
    }
}
