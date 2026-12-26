//! What a verdict could go by, for every question of a file, without a server:
//!
//!     cargo run --release -p cymatix-core --example know_signals -- \
//!         <store.db> <settings.toml> <questions.json> <out.jsonl> <threads> <context|packet>
//!
//! `questions.json` is `[{"name": ..., "query": ...}, ...]`. A row holds the
//! words of the question with the number of documents that have each, and for
//! every document found which of the words it has. Right answers are not read
//! here, so nothing in a row can depend on them.

use std::collections::HashSet;
use std::io::Write;
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

use cymatix_core::config::Config;
use cymatix_core::dump::StageDump;
use cymatix_core::kernels::bm25;
use cymatix_core::know::{coordinate_confidence, coordinate_signals, MtimeCache};
use cymatix_core::know_own::{
    judged as own_signals, look_at, Calibration, Look, Rule, Way, SIGNALS,
};
use cymatix_core::packet::{build_packet, PacketRequest};
use cymatix_core::signals;
use cymatix_core::store::Store;
use cymatix_core::window::{build_window, WindowRequest};
use serde_json::{json, Value};

/// The frozen clock of the board (`build_fixture.NOW`).
const NOW: f64 = 1_798_000_000.0;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [store_path, settings, questions, out, threads, path] = args.as_slice() else {
        panic!("usage: know_signals <store> <settings> <questions> <out> <threads> <path>");
    };
    let env = |name: &str| std::env::var(name).ok();
    let (config, warnings) = Config::load(Some(Path::new(settings)), &env).expect("config");
    warnings.iter().for_each(|w| eprintln!("{w}"));
    let text = std::fs::read_to_string(questions).expect("questions");
    let questions: Vec<Value> = serde_json::from_str(&text).expect("questions");
    let store = Store::open(Path::new(store_path), &config).expect("store");
    let config = asked_to_judge(config, &store);
    let index = format!("{store_path}.tantivy");
    let file = std::fs::File::create(out).expect("out");
    let file = Mutex::new(std::io::BufWriter::new(file));
    let next = AtomicUsize::new(0);
    std::thread::scope(|scope| {
        for _ in 0..threads.parse::<usize>().expect("threads") {
            scope.spawn(|| loop {
                let at = next.fetch_add(1, Ordering::Relaxed);
                let Some(question) = questions.get(at) else {
                    break;
                };
                let row = row(&store, &config, &index, question, path == "packet");
                writeln!(file.lock().unwrap(), "{row}").expect("write");
            });
        }
    });
}

/// The settings with a calibration, so that what it would judge is read. Its
/// verdicts are not used here.
fn asked_to_judge(mut config: Config, store: &Store) -> Config {
    let look = Look {
        target: [1.0; SIGNALS],
        decoy: [0.0; SIGNALS],
        second: [0.0; SIGNALS],
    };
    let mut rule = Rule::fit(&vec![look; 100]);
    rule.cut = Some(0.0);
    let reader = store.reader().expect("reader");
    let made = Calibration::new(&reader, &config, 100, NOW, rule.clone(), rule);
    config.know.self_calibrate = true;
    config.know.own.set(made.expect("a calibration"));
    config
}

fn row(store: &Store, config: &Config, index: &str, question: &Value, is_packet: bool) -> Value {
    let query = question["query"].as_str().expect("a query");
    let texts = question["rephrasings"].as_array().into_iter().flatten();
    let rephrasings: Vec<String> = texts.filter_map(Value::as_str).map(String::from).collect();
    let reader = store.reader().expect("reader");
    let only = ["tier.fts5", "retrieved", "refined", "fts_terms", "combined"];
    let mut dump = StageDump::new(Some(only.map(String::from).to_vec()));
    let judged;
    let (delivered, status, coordinate) = if is_packet {
        let request = PacketRequest {
            query,
            rephrasings: &rephrasings,
            party: None,
            task: "explain",
            max_genes: 8,
            raw: false,
            max_item_chars: None,
        };
        let cache = MtimeCache::default();
        let packet = build_packet(&reader, &request, config, NOW, &cache, Some(&mut dump));
        let packet = packet.expect("packet");
        let way = match rephrasings.is_empty() {
            true => Way::Packet,
            false => Way::Context,
        };
        let ids = packet.delivery.as_ref().map(|d| &d.delivered_gene_ids[..]);
        let documents = reader.documents(ids.unwrap_or_default(), NOW);
        let documents = documents.expect("documents");
        let documents: Vec<_> = documents.values().collect();
        judged = own_signals(&reader, config, way, &packet.matched, &documents);
        let packet = json!(packet);
        let ids = packet["delivery"]["delivered_gene_ids"].clone();
        (ids, "aligned", packet["coordinate_confidence"].clone())
    } else {
        let request = WindowRequest {
            query,
            rephrasings: &rephrasings,
            caller_class: "generic",
            ..WindowRequest::default()
        };
        let window = build_window(&reader, &request, config, NOW, Some(&mut dump));
        let window = window.expect("window");
        let documents: Vec<_> = window.documents.iter().collect();
        let coordinate = coordinate_confidence(coordinate_signals(query, &documents));
        judged = own_signals(&reader, config, Way::Context, &window.matched, &documents);
        (
            json!(window.gene_ids),
            window.health.status,
            json!(coordinate),
        )
    };
    let way = if is_packet { Way::Packet } else { Way::Context };
    let look = look_at(&reader, config, way, query, NOW).expect("a look");
    let stages = dump.as_json()["stages"].take();
    let names = |stage: &str| -> Vec<String> {
        let items = stages[stage].as_array().into_iter().flatten();
        items.filter_map(Value::as_str).map(String::from).collect()
    };

    let mut words: Vec<String> = Vec::new();
    for word in bm25::stems(&names("fts_terms").join(" ")) {
        if !words.contains(&word) {
            words.push(word);
        }
    }
    let (counts, total) = bm25::doc_freqs(index, &words)
        .expect("counts")
        .expect("an index with stems");

    // The order of the answer first, then what was found and left out.
    let mut ids: Vec<String> = match stages["refined"].as_array() {
        Some(pairs) => pairs
            .iter()
            .map(|p| p[0].as_str().unwrap().into())
            .collect(),
        None => Vec::new(),
    };
    for id in names("retrieved") {
        if !ids.contains(&id) {
            ids.push(id);
        }
    }
    let score_in = |stage: &str, id: &str| {
        let pairs = stages[stage].as_array().into_iter().flatten();
        let mut pairs = pairs.filter(|p| p[0] == id);
        pairs.next().map(|p| p[1].clone())
    };
    let documents = reader.documents(&ids, NOW).expect("documents");
    let documents: Vec<Value> = documents
        .values()
        .map(|d| {
            let text = bm25::stems(&format!("{} {}", d.content, d.complement));
            let length = text.len();
            let text: HashSet<String> = text.into_iter().collect();
            let source = d.source_id.as_deref().unwrap_or_default();
            let name: HashSet<String> = bm25::stems(source).into_iter().collect();
            let has = |w: &String| u8::from(text.contains(w)) + 2 * u8::from(name.contains(w));
            json!({
                "id": d.gene_id, "source": source, "length": length,
                "has": words.iter().map(has).collect::<Vec<_>>(),
                "bm25": score_in("tier.fts5", &d.gene_id),
                "score": score_in("combined", &d.gene_id),
            })
        })
        .collect();
    let best = |stage: &str| -> Vec<Value> {
        let pairs = stages[stage].as_array().into_iter().flatten();
        pairs.take(25).map(|p| p[1].clone()).collect()
    };
    json!({
        "name": question["name"], "class": signals::classify(query).cls, "status": status,
        "words": words, "counts": counts, "total": total, "delivered": delivered,
        "coordinate": coordinate, "bm25": best("tier.fts5"), "scores": best("combined"),
        "documents": documents,
        // What `[know] self_calibrate` makes of it.
        "look": look, "judged": judged,
    })
}
