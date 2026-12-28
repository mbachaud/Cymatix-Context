//! What the tests share: the fixture stores, the recorded Python answers and
//! scratch folders.
#![allow(dead_code)] // each test file uses a part of this

use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use cymatix_core::config::Config;
use cymatix_core::dump::StageDump;
use cymatix_core::kernels;
use cymatix_core::retrieve::RetrieveRequest;
use cymatix_core::signals;
use cymatix_core::store::Store;
use cymatix_core::tiers::{Links, QueryTerms};
use rusqlite::Connection;
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

/// The frozen clock of every recorded answer (`build_fixture.NOW`).
pub const NOW: f64 = 1_798_000_000.0;

/// Every recorded variant (`scripts/parity/goldens.py`).
pub const VARIANTS: [&str; 5] = ["fts", "tantivy", "tight", "canonical", "fulltext"];

pub fn parity_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity")
}

/// A committed fixture store: `store` or `store-parties`.
pub fn fixture(name: &str) -> PathBuf {
    parity_dir().join(format!("{name}.db"))
}

/// The shipped settings, but with what Python lacks switched off: its order
/// of packets, and no matching parts.
pub fn config() -> Config {
    config_for("fts")
}

/// The settings a variant was recorded with.
pub fn config_for(variant: &str) -> Config {
    let path = match variant {
        "fts" | "tantivy" => parity_dir().join("../../cymatix.toml"),
        other => parity_dir().join(format!("config-{other}.toml")),
    };
    let text = std::fs::read_to_string(path).unwrap();
    let mut config = Config::parse(Some(&text), &|_| None).unwrap().0;
    config.retrieval.packet_combinator.clear();
    config.budget.matching_parts = false;
    config
}

pub fn sha256(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

// -- Recorded answers -------------------------------------------------------

/// One question and what Python answered.
pub struct Golden {
    pub id: String,
    pub store: String,
    pub endpoint: String,
    pub request: Map<String, Value>,
    pub status: i64,
    pub stages: Map<String, Value>,
    /// Without per-request values and without the dump.
    pub body: Value,
    /// Recorded with the canonical field names.
    pub canonical: bool,
}

impl Golden {
    pub fn query(&self) -> &str {
        self.request["query"].as_str().unwrap()
    }

    /// `/context` answered as itself, not as a packet and not with an error.
    pub fn is_context(&self) -> bool {
        self.stages.contains_key("classify")
    }

    /// What this request searches for, and the party it asks as.
    pub fn search(&self, config: &Config) -> (QueryTerms, Option<String>) {
        let r = self.retrieval(config);
        let query = r.query.as_deref();
        let terms = QueryTerms::new(query, &r.domains, &r.entities, r.max_genes, config);
        (terms, r.party)
    }

    /// The retrieval this request leads to.
    pub fn retrieval(&self, config: &Config) -> Retrieval {
        let query = self.query();
        // `build_fixture.CALLER` asks when the request names nobody.
        let party = self.request.get("party_id").and_then(Value::as_str);
        let party = Some(party.unwrap_or("parity-caller").trim().to_lowercase());
        if self.is_context() {
            let (domains, entities) = signals::extract(query);
            let hint = self.request.get("session_context");
            let class = signals::classify(query).cls;
            let by_class = &config.retrieval.rerank_combinator_by_class;
            return Retrieval {
                query: Some(query.to_string()),
                domains,
                entities: signals::with_session_context(entities, hint),
                max_genes: config.budget.max_genes_per_turn as usize,
                party,
                combinator: by_class.get(class).cloned(),
            };
        }
        let (domains, entities) = signals::extract_for_packet(query);
        let default = match self.endpoint.as_str() {
            "/context" => config.budget.max_genes_per_turn,
            _ => 8,
        };
        let max_genes = match self.request.get("max_genes") {
            Some(Value::String(s)) => s.parse().unwrap_or(default),
            Some(n) => n.as_i64().unwrap_or(default),
            None => default,
        };
        Retrieval {
            query: None,
            domains,
            entities,
            max_genes: max_genes.clamp(1, 32) as usize,
            party,
            combinator: None,
        }
    }
}

/// An owned [`RetrieveRequest`].
pub struct Retrieval {
    pub query: Option<String>,
    pub domains: Vec<String>,
    pub entities: Vec<String>,
    pub max_genes: usize,
    pub party: Option<String>,
    pub combinator: Option<String>,
}

impl Retrieval {
    pub fn borrow(&self) -> RetrieveRequest<'_> {
        RetrieveRequest {
            query: self.query.as_deref(),
            domains: &self.domains,
            entities: &self.entities,
            max_genes: self.max_genes,
            party: self.party.as_deref(),
            combinator: self.combinator.as_deref(),
            rerank: None,
            links: Links::Direct,
        }
    }
}

pub fn stages_of(dump: &StageDump) -> Map<String, Value> {
    dump.as_json()["stages"].as_object().unwrap().clone()
}

/// The answers to `/context` and `/context/packet`. The other addresses are
/// checked over HTTP only (`goldens.py check --rust`).
pub fn goldens(variant: &str) -> Vec<Golden> {
    let questions = std::fs::read_to_string(parity_dir().join("queries.jsonl")).unwrap();
    let questions: Map<String, Value> = questions
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap())
        .map(|q| (q["id"].as_str().unwrap().to_string(), q))
        .collect();

    let packed = std::fs::File::open(parity_dir().join(format!("goldens-{variant}.jsonl.gz")));
    let mut text = String::new();
    flate2::read::GzDecoder::new(packed.unwrap())
        .read_to_string(&mut text)
        .unwrap();
    text.lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap())
        .filter(|answer| {
            let question = &questions[answer["id"].as_str().unwrap()];
            ["/context", "/context/packet"].contains(&question["endpoint"].as_str().unwrap())
        })
        .map(|answer| {
            let id = answer["id"].as_str().unwrap().to_string();
            let question = &questions[&id];
            let (stages, body) = normalise(answer["body"].clone());
            Golden {
                store: question["store"].as_str().unwrap().into(),
                endpoint: question["endpoint"].as_str().unwrap().into(),
                request: question["body"].as_object().unwrap().clone(),
                status: answer["status"].as_i64().unwrap(),
                id,
                stages,
                body,
                canonical: variant == "canonical",
            }
        })
        .collect()
}

/// `goldens.normalise`: the stages, and the body without what differs on
/// every request.
pub fn normalise(mut body: Value) -> (Map<String, Value>, Value) {
    fn strip(value: &mut Value) {
        match value {
            Value::Object(fields) => {
                fields
                    .retain(|k, _| !["packet_id", "latency_ms", "plr_confidence"].contains(&&**k));
                fields.values_mut().for_each(strip);
            }
            Value::Array(items) => items.iter_mut().for_each(strip),
            _ => {}
        }
    }
    strip(&mut body);
    if let Value::Array(items) = &mut body {
        if items.len() == 1 {
            body = items.remove(0);
        }
    }
    let dump = body
        .as_object_mut()
        .and_then(|fields| fields.shift_remove("stage_dump"));
    let stages = match dump {
        Some(Value::Object(mut dump)) => match dump.shift_remove("stages") {
            Some(Value::Object(stages)) => stages,
            _ => Map::new(),
        },
        _ => Map::new(),
    };
    (stages, body)
}

/// `goldens._first_difference`: scores may differ by one part in 10^9,
/// nothing else may.
pub fn first_difference(want: &Value, got: &Value, path: &str) -> Option<String> {
    let differs = || Some(format!("{path}\n    expected {want}\n    actual   {got}"));
    match (want, got) {
        (Value::Number(w), Value::Number(g)) => {
            let same = if w.is_f64() || g.is_f64() {
                let (w, g) = (w.as_f64().unwrap(), g.as_f64().unwrap());
                (w - g).abs() <= (1e-9 * w.abs().max(g.abs())).max(1e-15)
            } else {
                w == g
            };
            if same {
                None
            } else {
                differs()
            }
        }
        (Value::Object(w), Value::Object(g)) => {
            let extra = g.keys().filter(|k| !w.contains_key(*k));
            w.keys().chain(extra).find_map(|key| {
                let path = format!("{path}.{key}");
                match (w.get(key), g.get(key)) {
                    (Some(w), Some(g)) => first_difference(w, g, &path),
                    (w, g) => Some(format!("{path}\n    expected {w:?}\n    actual   {g:?}")),
                }
            })
        }
        (Value::Array(w), Value::Array(g)) => {
            let mut pairs = w.iter().zip(g).enumerate();
            pairs
                .find_map(|(i, (w, g))| first_difference(w, g, &format!("{path}[{i}]")))
                .or_else(|| {
                    (w.len() != g.len())
                        .then(|| format!("{path}.length: expected {}, got {}", w.len(), g.len()))
                })
        }
        _ if want == got => None,
        _ => differs(),
    }
}

/// `actual` is what the engine recorded; `None` means the stage did not run.
#[track_caller]
pub fn assert_stage(golden: &Golden, stage: &str, actual: Option<&Value>) {
    let actual = actual.cloned().map(|value| match golden.canonical {
        true => cymatix_core::wire::to_canonical(value).unwrap(),
        false => value,
    });
    let actual = actual.as_ref();
    let found = match (golden.stages.get(stage), actual) {
        (None, None) => None,
        (Some(want), Some(got)) => first_difference(want, got, ""),
        (want, got) => Some(format!("\n    expected {want:?}\n    actual   {got:?}")),
    };
    if let Some(difference) = found {
        panic!(
            "{} [{stage}] {:?}{difference}",
            golden.id,
            golden.query().chars().take(120).collect::<String>()
        );
    }
}

// -- Stores -----------------------------------------------------------------

/// Both fixture stores, as a variant was recorded: `tantivy` has sidecars.
pub struct Stores {
    open: Vec<(&'static str, Store)>,
    _dir: TempDir,
}

impl Stores {
    pub fn for_variant(variant: &str, config: &Config) -> Self {
        let dir = TempDir::new(variant);
        let open = ["store", "store-parties"]
            .map(|name| {
                let path = dir.copy_fixture(name);
                if variant == "tantivy" {
                    build_sidecars(&path);
                }
                (name, Store::open(&path, config).unwrap())
            })
            .into();
        Self { open, _dir: dir }
    }

    pub fn get(&self, name: &str) -> &Store {
        &self.open.iter().find(|(n, _)| *n == name).unwrap().1
    }
}

/// `storage.sidecars.build_all_sidecars(path, num_threads=1)`
pub fn build_sidecars(path: &Path) {
    let db = Connection::open(path).unwrap();
    db.execute_batch("UPDATE tagidx_state SET gen = gen + 1, dirty = 0 WHERE id = 0")
        .unwrap();
    let gen: i64 = db
        .query_row("SELECT gen FROM tagidx_state", [], |r| r.get(0))
        .unwrap();
    db.execute("DELETE FROM sidecar_delta WHERE gen < ?", [gen])
        .unwrap();
    drop(db);
    let path = path.to_str().unwrap();
    kernels::tagidx::build(path, &format!("{path}.tagidx"), gen).unwrap();
    let index = format!("{path}.tantivy");
    let v2 = kernels::bm25::SchemaVersion::V2;
    kernels::bm25::build_from_sqlite(path, &index, 1, 64, v2).unwrap();
    std::fs::write(Path::new(&index).join(".cymatix_gen"), format!("{gen}\n")).unwrap();
}

// -- Scratch folders --------------------------------------------------------

/// A folder of its own for one test, removed when the test ends.
pub struct TempDir(PathBuf);

impl TempDir {
    pub fn new(name: &str) -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let unique = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "cymatix-core-{}-{unique}-{name}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }

    pub fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }

    pub fn copy_fixture(&self, name: &str) -> PathBuf {
        let copy = self.path(&format!("{name}.db"));
        std::fs::copy(fixture(name), &copy).unwrap();
        copy
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        // Windows does not delete files that are still mapped.
        kernels::bm25::clear_pool(None);
        kernels::tagidx::release(None);
        let _ = std::fs::remove_dir_all(&self.0);
    }
}
