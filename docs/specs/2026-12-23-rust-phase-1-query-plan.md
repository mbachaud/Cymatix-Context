# Rust phase 1: query path. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `cymatix-rs serve` answers `/context` and `/context/packet` on an existing store, read-only, with the same documents, order and text as Python.

**Architecture:** `cymatix-core` is a synchronous library: open store, run query, return an answer plus an optional stage dump. `cymatix-server` wraps it in axum. The existing `native/` kernels do the heavy scans. The Python source is the specification for every ported function; each task names the exact functions and the stage of the dump that proves them.

**Tech Stack:** Rust stable, rusqlite 0.37 (bundled), tantivy 0.22.1, indexmap, regex, fancy-regex, serde_json, toml, md-5, sha2, axum, tokio, clap.

**Spec:** [2026-12-23-rust-rewrite-design.md](2026-12-23-rust-rewrite-design.md), sections 4, 6 and 9. Needs [phase 0](2026-12-23-rust-phase-0-answer-key-plan.md) finished.

## Global Constraints

- **Port, don't improve.** A Python oddity that changes output is copied. If it looks like a bug, note it and carry on; fixes are made in Python first, then matched.
- Pass means: ids, order, counts and text identical; scores within a relative `1e-9`.
- The store is opened read-only (`mode=ro`). Nothing in this phase writes to it.
- Every request runs as `read_only`. A request with `session_id` gets HTTP 501 `{"error": "sessions are not supported yet"}`.
- **SQLite's variable limit is the constant 32766**, never the library's own limit. The harmonic tier is skipped when `2 * pool > 32766`, so this number changes answers.
- Any map whose order can reach the output is an `IndexMap`. `HashMap` only where the result is sorted afterwards or order cannot matter.
- Sorts are stable, and compare floats with the same direction and tie-break as the Python line they replace.
- Lengths, slices and positions in document text are **characters**, not bytes.
- Spectrum math follows Python's `CYMATIX_MATH=loops` path from phase 0: same operations, same order. This is what benchmarks run (numpy installed). A Python install without numpy scores slightly differently, and Rust does not copy that version.
- Where Python calls `sum()` on floats, use `pytext::py_sum`, which corrects rounding as Python 3.12+ does.
- No panics on store content. A bad row degrades exactly as `_row_to_gene` does.
- A config switch this phase does not support is an error at startup that names the key. It is never ignored.
- `cargo clippy --locked -- -D warnings` and `cargo fmt --check` pass at every commit.
- Branch from `origin/beta`; PR to `beta`. No `Co-Authored-By: Claude` lines.

**Goldens.** Phase 0 recorded five variants (`scripts/parity/goldens.py --variant`), not two. Where a task below says
"both modes", check `fts`, `tantivy` and `tight`; Tasks 10, 12 and 13 also check the other two.

| Variant | Config | Covers |
|---|---|---|
| `fts`, `tantivy` | shipped `cymatix.toml` | the two search paths |
| `tight` | `tests/parity/config-tight.toml` | the abstain, tight and focused tiers, token-budget trimming, and almost all "know" answers; shipped settings reach none of these on the fixture |
| `canonical`, `fulltext` | `tests/parity/config-<variant>.toml` | the other two text formats, on every fourth question |

**Titles.** A packet item's title is `PurePath(source_id).name`, so Python splits `C:\a\b.md` on Windows only. The
goldens avoid that case. In Rust, split on `\` on Windows and not elsewhere, to match.

**`[know]` in packets.** Python's `/context/packet` reads the calibration from the config file named by
`CYMATIX_CONFIG`, not from the running server's settings. Rust has one loaded config, which gives the same result.

## Review Focus

- **A store from an older version** that lacks newer columns, `gene_attribution`, `filename_index` or `harmonic_links`. Expected: it opens and answers, as in Python. (Tasks 3 and 6)
- **A store being written by the live Python server** while Rust reads it. Expected: each request sees the last commit; a stale sidecar is noticed and not used. (Tasks 3 and 5)
- **Two requests at once.** Expected: neither sees the other's scores. (Task 13)
- **Non-ASCII text at a trim boundary.** Expected: no panic, no split character, same cut as Python. (Tasks 1 and 10)
- **A malformed request body** (wrong types, missing query, huge body). Expected: Python's status codes, never a dropped connection. (Task 13)

## Files

| File in `rust/cymatix-core/src/` | Holds | Ported from |
|---|---|---|
| `pytext.rs` | Python string, number and HTML behaviour | the Python standard library |
| `pyrandom.rs` | Mersenne Twister with Python's `choice` | `random.Random` |
| `config.rs` | config file and environment | `config.py`, `store_settings.py` |
| `document.rs` | `Document` and its JSON fields | `schemas.py`, `_row_to_gene` |
| `store.rs` | opening, reader pool, row fetches, counts | `knowledge_store.py` |
| `signals.rs` | classifier, extraction, expansion, search terms | `accel.py`, `query_classifier.py`, `query_title.py` |
| `tiers.rs` | filename anchor, tags, full text, lexical anchor, harmonic | `query_docs`, `filename_anchor.py` |
| `boosts.rs` | authority, party, access rate | `query_docs`, `_apply_*_boosts` |
| `rank.rs` | shortlist, fusion, combinators, coverage rerank | `fusion.py`, `rerank_combinators.py`, `coverage_rerank.py` |
| `retrieve.rs` | `retrieve()`: ties the four above together | `query_docs`, `_retrieve`, `co_activation.py` |
| `refine.rs` | spectrum and random-walk refiners | `blend.py`, `cymatics.py`, `ray_trace.py` |
| `budget.rs` | tiers, abstain, class caps | `tier_logic.py`, `_build_context_impl` |
| `assemble.rs` | trim, headers, wrapping, token budget, health | `splice_trim.py`, `legibility.py`, `_assemble`, `_compute_health` |
| `know.rs` | know or miss, freshness | `know_decision.py`, `know_calibration.py`, `freshness.py` |
| `packet.rs` | `/context/packet` | `context_packet.py` |
| `dump.rs` | stage dump | `stage_dump.py` (phase 0) |
| `engine.rs` | `Engine`, the public entry point | `build_context` |

---

### Task 1: Python text and number behaviour

**Files:**
- Create: `rust/cymatix-core/src/pytext.rs`, `rust/cymatix-core/src/pyrandom.rs`
- Create: `scripts/parity/text_vectors.py`, `rust/cymatix-core/tests/data/text_vectors.json`
- Test: `rust/cymatix-core/tests/pytext.rs`

**Interfaces:**
- Produces:

```rust
pub fn lower(s: &str) -> String;                       // str.lower()
pub fn is_space(c: char) -> bool;                      // str.isspace(), used by strip/split
pub fn strip(s: &str) -> &str;
pub fn strip_chars<'a>(s: &'a str, chars: &str) -> &'a str;
pub fn rstrip(s: &str) -> &str;
pub fn split_ws(s: &str) -> Vec<&str>;                 // str.split()
pub fn splitlines(s: &str) -> Vec<&str>;
pub fn char_len(s: &str) -> usize;
pub fn char_prefix(s: &str, n: usize) -> &str;         // s[:n]
pub fn round_to(x: f64, digits: i32) -> f64;           // round(x, digits)
pub fn fmt_fixed(x: f64, digits: usize) -> String;     // f"{x:.2f}"
pub fn repr_f64(x: f64) -> String;                     // repr(x), json.dumps(x)
pub fn html_escape(s: &str) -> String;                 // html.escape(s, quote=True)
pub fn py_sum(xs: impl IntoIterator<Item = f64>) -> f64;  // sum() on Python 3.12+
pub fn estimate_tokens(s: &str) -> i64;                // accel.estimate_tokens

pub struct PyRandom;                                   // random.Random(seed)
impl PyRandom {
    pub fn new(seed: u64) -> Self;
    pub fn choice_index(&mut self, len: usize) -> usize;  // random.choice
}
```

`choice_index` uses Python's rule: take `k = bit_length(len)` random bits and retry while the value is not below `len`. Seeding uses `init_by_array`, as Python does for integers.

- [ ] **Step 1: Write `text_vectors.py`.** For each function, about 200 inputs with Python's output: every fixture-store string, all of Unicode's special-casing entries, all whitespace code points, halves for rounding (`0.5, 1.5, 2.675, 1e16, 5e-324, -0.0`), and the first 1,000 `choice` results for list lengths 1 to 40 with seed 0. Generate the JSON.
- [ ] **Step 2: Write the failing tests:** one test per function that loops over its vectors and reports the input on mismatch, plus:

```rust
#[test] fn char_prefix_never_splits_a_character() {
    assert_eq!(char_prefix("añ😀b", 3), "añ😀");
    assert_eq!(char_prefix("añ", 10), "añ");
}
#[test] fn vectors_are_not_empty() { assert!(vectors().values().all(|v| v.len() >= 40)); }
```

- [ ] **Step 3: Run** `cargo test --manifest-path rust/Cargo.toml -p cymatix-core --test pytext`. Expected: FAIL to compile.
- [ ] **Step 4: Implement.**
- [ ] **Step 5: Run again.** Expected: PASS.
- [ ] **Step 6: Commit** `feat(rust): match Python's text, rounding and random behaviour`

---

### Task 2: Configuration

**Files:**
- Create: `rust/cymatix-core/src/config.rs`
- Create: `scripts/parity/config_vectors.py`, `rust/cymatix-core/tests/data/config_vectors.json`
- Test: `rust/cymatix-core/tests/config.rs`

**Interfaces:**
- Produces: `Config::load(path: Option<&Path>, env: &dyn Fn(&str) -> Option<String>) -> Result<(Config, Vec<String>), ConfigError>`; the `Vec` is warnings. Section structs carry the same field names as Python: `config.retrieval.fts5_weight`. Also `Config::get_profile(name) -> Result<Config, ProfileError>` for `[retrieval_profiles]`.

Lookup order, environment overrides and defaults follow `load_config` and `_apply_env_overrides`.

Startup errors in this phase, each naming its key, when set to a non-default "on" value: `ribosome.enabled`, `retrieval.sr_enabled`, `ray_trace_theta`, `seeded_edges_enabled`, `entity_graph_retrieval_enabled`, `filing_scope_enabled`, `bm25_prefilter_enabled`, `harmonic_batching_enabled`, `tag_idf_enabled`, a non-zero `tag_df_cap`, `rrf_gate_enabled`, `authority_path_selectivity`, a `rerank_model` other than `coverage` while rerank is on, a non-empty `rerank_cascade_depths`, `cymatics.distance_metric = "w1"`, `budget.foveated_enabled`, `budget.tight_packet_enabled`, `system_one.enabled`, `encoder_daemon.url`, `[know] model = "lanes"`, and a sharded store. The matching environment switches (`CYMATIX_TIGHT_PACKET`, `CYMATIX_FILING_SCOPE`, `CYMATIX_USE_SHARDS`, `CYMATIX_WALKING_TIEBREAK`, `CYMATIX_LAYERED_FINGERPRINTS`, `CYMATIX_FTS_DF_CAP`, `CYMATIX_BUDGET_ZONE`, and `CYMATIX_SHORTLIST_RESCUE_*`) fail the same way.

- [ ] **Step 1: Write `config_vectors.py`:** 25 config files and environments (shipped file, empty file, no file, each environment override, a bad port, an unknown key, a removed key, a profile) with the values Python loads.
- [ ] **Step 2: Write the failing tests:**

```rust
#[test] fn loads_the_same_values_as_python() { /* loop over vectors, compare every listed field */ }
#[test] fn shipped_config_starts() { assert!(load("../../cymatix.toml").is_ok()); }
#[test] fn unsupported_switch_names_the_key() {
    let e = load_str("[retrieval]\nsr_enabled = true").unwrap_err();
    assert!(e.to_string().contains("retrieval.sr_enabled"));
}
#[test] fn removed_key_warns_once_and_starts() { ... }
```

- [ ] **Step 3: Run** the test. Expected: FAIL to compile.
- [ ] **Step 4: Implement.**
- [ ] **Step 5: Run again.** Expected: PASS.
- [ ] **Step 6: Commit** `feat(rust): load the Cymatix config`

---

### Task 3: Open a store and read documents

**Files:**
- Create: `rust/cymatix-core/src/{document,store,dump}.rs`
- Test: `rust/cymatix-core/tests/store.rs`

**Interfaces:**
- Consumes: `Config`.
- Produces:

```rust
pub const SQLITE_VARIABLE_LIMIT: usize = 32766;

pub struct Document { pub gene_id: String, pub content: String, pub complement: String,
    pub domains: Vec<String>, pub entities: Vec<String>, pub sequence_index: Option<i64>,
    pub key_values: Vec<String>, pub codons: Vec<String>, pub chromatin: i64,
    pub decay_score: f64, pub co_activated_with: Vec<String>, pub source_id: Option<String>,
    pub supersedes: Option<String>, pub last_verified_at: Option<f64>, /* and the metadata columns */ }

pub struct Store;
impl Store {
    pub fn open(path: &Path, cfg: &Config) -> Result<Store, StoreError>;
    pub fn reader(&self) -> Result<Reader<'_>, StoreError>;      // pooled, one per request
    pub fn features(&self) -> &Features;                         // which tables and columns exist
}
impl Reader<'_> {
    pub fn corpus_size(&self) -> i64;
    pub fn total_genes(&self) -> i64;
    pub fn documents(&self, ids: &[String]) -> Result<IndexMap<String, Document>, StoreError>;
}

pub struct StageDump;                                            // same JSON as phase 0
impl StageDump { pub fn put(&mut self, stage: &str, value: serde_json::Value); }
```

A `Reader` holds one read transaction for the whole request, so all its queries see one state.

- [ ] **Step 1: Write the failing tests:** every fixture document equals Python's (`scripts/parity/text_vectors.py` gains a `documents` section with each row as Python's `_row_to_gene` reads it); corrupt and `NULL` JSON fields give Python's defaults; a store with `gene_attribution`, `filename_index` and the newer columns dropped still opens; opening does not change the file (`sha256` before and after); a commit made by another connection between two readers is seen by the second; opening a missing file or a non-store gives an error naming the path.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.** Pragmas as in `_open_reader_conn`.
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): open existing stores read-only`

---

### Task 4: Understand the query

**Files:**
- Create: `rust/cymatix-core/src/signals.rs`, `rust/cymatix-core/tests/common/mod.rs`
- Test: `rust/cymatix-core/tests/signals.rs`

**Interfaces:**
- Produces:

```rust
pub struct Classified { pub cls: String, pub cap: Option<usize>, pub decoder: Option<String>,
                        pub signals: Vec<String>, pub reason: Option<String> }
pub fn classify(query: &str) -> Classified;
pub fn decoder_mode(cls: &str, caller_class: &str) -> Option<&'static str>;
pub fn extract(query: &str) -> (Vec<String>, Vec<String>);              // domains, entities
pub fn with_session_context(entities: Vec<String>, ctx: Option<&Value>) -> Vec<String>;
pub fn expand_terms(terms: &[String], synonyms: &SynonymMap) -> Vec<String>;   // KnowledgeStore._expand_terms
pub fn search_terms(text: &str) -> Vec<String>;
pub fn title_terms(text: &str, terms: &[String], min_terms: usize) -> Vec<String>;

// tests/common/mod.rs
pub fn goldens(mode: Mode) -> Vec<Golden>;                              // phase 0 files
pub fn assert_stage(golden: &Golden, stage: &str, actual: &Value);      // same rules as goldens.py
```

- [ ] **Step 1: Write the failing test:** for every golden with status 200, `classify`, `signals`, `query_terms`, `fts_terms` and `title_terms` match.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS, with at least 100 goldens checked (assert the count).
- [ ] **Step 5: Commit** `feat(rust): classify queries and extract search terms`

---

### Task 5: Search tiers

**Files:**
- Create: `rust/cymatix-core/src/tiers.rs`
- Modify: `native/src/*.rs` only to make existing items public
- Test: `rust/cymatix-core/tests/tiers.rs`

**Interfaces:**
- Consumes: `Reader`, the term lists from Task 4, and `cymatix_native::{tags, tagidx, bm25, rrf, tier}`.
- Produces:

```rust
pub type Pairs = Vec<(String, f64)>;
pub struct Pool { pub scores: IndexMap<String, f64>,
                  pub contrib: IndexMap<String, IndexMap<&'static str, f64>>,
                  pub fuser: Fuser, pub fts_rows: Vec<(String, f64)> }
pub fn run_tiers(r: &Reader, q: &QueryTerms, cfg: &Config, party: &PartyScope,
                 dump: Option<&mut StageDump>) -> Result<Pool, RetrieveError>;
pub fn harmonic_tier(r: &Reader, pool: &mut Pool, cfg: &Config) -> Result<(), RetrieveError>;
pub fn party_scope(r: &Reader, party: Option<&str>) -> PartyScope;       // _party_filter_scope
```

Order matters: filename anchor, exact tags, prefix tags, full text, lexical anchor. `Pool.scores` keeps insertion order across all of them. The harmonic tier runs after the authority boosts (Task 6).

There is no "compact" fast path in this task: keep every tier's full list. If the speed check in Task 14 needs it, add it there, behind the same tests.

Sidecar freshness follows `_tantivy_dir_if_fresh`, `_tagidx_gen` and `_tag_clean_snapshot`. A stale sidecar falls back to SQLite, as in Python.

- [ ] **Step 1: Write the failing tests:** each `tier.*` stage except `tier.harmonic` matches every golden, in both `fts` and `tantivy` modes; `term_with_quote_is_safe`; `stale_sidecar_is_not_used` (write to a copy after building the sidecar; answers equal a fresh build).
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.** Call the kernels where they exist; the filename anchor and the SQLite full-text path are new code.
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): run the search tiers`

---

### Task 6: Boosts and the harmonic tier

**Files:**
- Create: `rust/cymatix-core/src/boosts.rs`
- Modify: `rust/cymatix-core/src/tiers.rs`
- Test: `rust/cymatix-core/tests/boosts.rs`

**Interfaces:**
- Consumes: `Pool`, `cymatix_native::authority::row_boost`, `Clock`.
- Produces:

```rust
pub trait Clock: Send + Sync { fn now(&self) -> f64; }     // SystemClock; FixedClock reads CYMATIX_TEST_NOW
pub struct Boosts { pub by_class: IndexMap<&'static str, IndexMap<String, f64>>,
                    pub total: IndexMap<String, f64> }
pub fn apply_boosts(r: &Reader, pool: &mut Pool, q: &QueryTerms, party: &PartyScope,
                    cfg: &Config, now: f64) -> Result<Boosts, RetrieveError>;
```

`row_boost` returns `None` for rows it will not decide. Here there is no Python to fall back to: write `authority_slow_path`, a full port of `_authority_row_boost`, and use it for those rows.

Python computes boosts only inside the BM25 shortlist when it can. The dump records what it computed, so the same scope rule (`_shortlist_scope_set`) is needed for the `add.*` stages to match.

- [ ] **Step 1: Write the failing tests:** `add.authority`, `add.party_attr`, `add.access_rate` and `tier.harmonic` match every golden; the slow path agrees with `row_boost` on every fixture row that `row_boost` decides; `harmonic_skipped_above_limit` (pool of 16,384 documents: skipped; 16,383: runs).
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): add authority, party and access boosts`

---

### Task 7: Fuse, rerank and return documents

**Files:**
- Create: `rust/cymatix-core/src/rank.rs`, `rust/cymatix-core/src/retrieve.rs`
- Test: `rust/cymatix-core/tests/retrieve.rs`

**Interfaces:**
- Produces:

```rust
pub struct Retrieved { pub documents: Vec<Document>, pub scores: IndexMap<String, f64>,
                       pub contrib: IndexMap<String, IndexMap<&'static str, f64>>,
                       pub ranked: Vec<String> }
pub fn retrieve(r: &Reader, req: &RetrieveRequest, cfg: &Config, now: f64,
                dump: Option<&mut StageDump>) -> Result<Retrieved, RetrieveError>;
pub struct RetrieveRequest<'a> { pub query: &'a str, pub domains: &'a [String],
    pub entities: &'a [String], pub max_genes: usize, pub party: Option<&'a str>,
    pub combinator: Option<&'a str> }
```

"No match" is an empty `Retrieved`, not an error. All five combinators in `rerank_combinators.py` are ported; the shipped map uses `eps_band`. After the coverage rerank, scores are permuted onto the new order exactly as in `query_docs` (the block that writes `_pub`). `scores` holds the combined scores; `contrib` keeps the whole pool, with delivered documents filled in as `_backfill_scoped_contribs` does.

- [ ] **Step 1: Write the failing tests:** `shortlist`, `fused`, `combined`, `ranked` and `retrieved` match every golden in both modes; `no_terms_returns_empty`; `rerank_keeps_the_count` (rerank on and off return the same number of documents).
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement**, including `expand_coactivated`.
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): rank and return documents`

**Checkpoint.** Retrieval is now complete. Before going on, run the `ranked` stage over the locomo and coderag_solutions beds with a small example program (`rust/cymatix-core/examples/rank_bed.rs`) and compare it with the phase 0 board. A systematic difference found here is far cheaper than one found in Task 14.

---

### Task 8: Refiners

**Files:**
- Create: `rust/cymatix-core/src/refine.rs`
- Test: `rust/cymatix-core/tests/refine.rs`

**Interfaces:**
- Consumes: `PyRandom`, `Retrieved`.
- Produces: `refine(r: &Reader, query: &str, docs: Vec<Document>, scores: &mut IndexMap<String, f64>, max_genes: usize, cfg: &Config) -> Result<Vec<Document>, RetrieveError>`

Details that change answers:

- The spectrum is the `loops` one: a peak covers all 256 bins, as with numpy. The plain-Python fallback cuts it off at 4 standard deviations; do not port that. The query weight vector (`build_weight_vector`) is separate
  and does keep its cut-offs, 3 widths for query terms and 2 for synonyms.
- The spectrum has its own `extract_query_signals` in `cymatics.py`, with a different stop-word list and different
  rules from the one in `accel.py`. Port both; do not share them.
- Document tags are sorted before the spectrum is built, and `decay_score` is rounded to 2 places first.
- The random walk uses seed 0, 100 rays, 2 bounces, starting from the top 3 documents, and picks from `co_activated_with` in stored order. It draws no number when a document has no neighbours.
- The list is cut to `max_genes` between the two refiners.
- The session refiner (TCM) needs a session, so it belongs to phase 2.

- [ ] **Step 1: Write the failing tests:** `refined` matches every golden; `walk_matches_python` (visit counts for the fixture's chain documents, from a new section in the vectors file); `two_candidates_skip_the_walk`; `blend_off_only_truncates`.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): add the score refiners`

---

### Task 9: Budget tiers and caps

**Files:**
- Create: `rust/cymatix-core/src/budget.rs`
- Test: `rust/cymatix-core/tests/budget.rs`

**Interfaces:**
- Produces:

```rust
pub enum Budgeted { Abstain { top_score: f64, ratio: f64 },
                    Keep { documents: Vec<Document>, tier: String, tokens_est: i64,
                           pool_size: usize, applied_cap: Option<usize> } }
pub fn apply_budget(docs: Vec<Document>, scores: &IndexMap<String, f64>, c: Option<&Classified>,
                    caller_class: &str, cfg: &Config) -> Budgeted;
```

Ports `apply_budget_tiers`, `_floors_for`, the classifier cap with its `min_delivered_docs` floor, and the `small_moe` and `frontier` caps.

- [ ] **Step 1: Write the failing tests:** `budget` matches every golden; unit tests for the seat floor lifting a cap of 5 to 12, `small_moe` capping at 4 despite the floor, and `CYMATIX_ABSTAIN_DISABLE=1`.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): apply budget tiers and caps`

---

### Task 10: Trim and assemble the text

**Files:**
- Create: `rust/cymatix-core/src/assemble.rs`
- Test: `rust/cymatix-core/tests/assemble.rs`

**Interfaces:**
- Produces:

```rust
pub struct Window { pub text: String, pub decoder_prompt: String, pub gene_ids: Vec<String>,
                    pub est_tokens: i64, pub compression_ratio: f64, pub health: Health,
                    pub metadata: serde_json::Map<String, Value> }
pub fn assemble(r: &Reader, input: AssembleInput<'_>, cfg: &Config,
                dump: Option<&mut StageDump>) -> Result<Window, RetrieveError>;
```

Covers `compress_text`, the `<GENE …>` wrapper and `canonical` wire format, tag neutralising, legibility headers, the answer slate, `full_text_delivery` with companions, the token-budget loop, `_compute_health`, and the no-match and abstain windows. Decoder prompts are copied verbatim from `context_manager.py` into `rust/cymatix-core/src/prompts/*.txt`; a test compares their hashes with Python's.

The token-budget loop recomputes the estimate after each cut and truncates the **first** largest part (Python's `max` keeps the first). The lowest-scored document is likewise the first minimum.

- [ ] **Step 1: Write the failing tests:** `spliced` and `packet` match every golden, and the full `content` string is equal (on failure print the first differing character with 40 characters of context); `emoji_at_the_cut`; `forged_tag_is_escaped`; `prompts_match_python`; and the same two stages for the `canonical` and `fulltext` goldens.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): trim and assemble the packet text`

---

### Task 11: Know or miss, and freshness

**Files:**
- Create: `rust/cymatix-core/src/know.rs`
- Test: `rust/cymatix-core/tests/know.rs`

**Interfaces:**
- Produces:

```rust
pub enum Verdict { Know(serde_json::Map<String, Value>), Miss(serde_json::Map<String, Value>) }
pub fn decide(input: KnowInput<'_>, cal: &Calibration) -> Verdict;
pub fn decide_for_window(r: &Reader, w: &Window, scores: &IndexMap<String, f64>,
    contrib: &IndexMap<String, IndexMap<&'static str, f64>>, query: &str, cfg: &Config,
    now: f64, cache: &MtimeCache) -> Option<Verdict>;
pub fn revalidate(doc: &Document, now: f64, cache: &MtimeCache) -> Freshness;
```

- [ ] **Step 1: Write the failing tests:** `know` matches every golden from `/context`; freshness tests against a real temporary file: unchanged, modified after `last_verified_at`, deleted, a URL source, and a superseded document.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.** Marking a document as verified is a write and is left out.
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): decide know or miss`

---

### Task 12: `/context/packet` and the engine

**Files:**
- Create: `rust/cymatix-core/src/packet.rs`, `rust/cymatix-core/src/engine.rs`
- Test: `rust/cymatix-core/tests/engine.rs`

**Interfaces:**
- Produces:

```rust
pub struct Engine;                                         // Send + Sync, shared by all requests
impl Engine {
    pub fn open(cfg: Config, clock: Arc<dyn Clock>) -> Result<Engine, EngineError>;
    pub fn context(&self, req: &ContextRequest, dump: bool) -> Result<ContextAnswer, EngineError>;
    pub fn packet(&self, req: &PacketRequest, dump: bool) -> Result<PacketAnswer, EngineError>;
}
```

`ContextAnswer` and `PacketAnswer` serialise to the response bodies Python sends, with keys in the same order. `Engine` holds no per-request state.

A `/context` request without `party_id` acts as the local party: port `_anonymous_party_id` and `_local_attribution_defaults`, host name included. `/context/packet` does the same (it passed no party until #660, merged during this phase).

`/context/packet` also passes no `query_text` to `query_docs`. So on that endpoint there is no coverage rerank and no
title weighting, and the full-text terms come from the expanded query terms instead of the raw question.

- [ ] **Step 1: Write the failing tests:** the full body matches every golden after `normalise` (same removed fields as phase 0), for both endpoints and both modes; `eight_threads_get_the_serial_answers` (all goldens on 8 threads at once, each compared with its own golden).
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): answer context and packet queries`

---

### Task 13: The server

**Files:**
- Modify: `rust/cymatix-server/src/lib.rs`, `rust/cymatix/src/main.rs`
- Modify: `.github/workflows/ci.yml`
- Test: `rust/cymatix-server/tests/http.rs`

**Interfaces:**
- Produces: `cymatix-rs serve --config FILE --store FILE --host 127.0.0.1 --port N`. Endpoints: `POST /context`, `POST /context/packet`, `GET /health`, `GET /admin/config-dump`. Default port 11442 **(my call)**: 11437, 11439, 11440 and 11441 are taken.

`/admin/config-dump` reports `engine: {"name": "cymatix-rs", "version", "commit"}`, the loaded config with secrets hidden, and the store path and size. Queries run on `spawn_blocking` threads. The dump rule is phase 0's: environment variable and request flag.

This phase has no sign-in, so the server refuses to start on a non-loopback host or with `server.require_auth`.

- [ ] **Step 1: Write the failing tests:** each 400 golden gives the same status and body; `session_id` gives 501; invalid JSON, a JSON list as the body, and a body over the size limit match what Python returns (add them to `queries.jsonl` first); `non_loopback_host_is_refused`; `dump_needs_env_and_flag`; `secrets_are_hidden`; closing the server leaves the store file unchanged.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the tests, then the phase 0 checker against the running server:

```
cymatix-rs serve --config cymatix.toml --store <copy of tests/parity/store.db> --port 11442
python scripts/parity/goldens.py check --url http://127.0.0.1:11442 --store store --variant fts
```

Repeat for `store-parties` and for every variant, starting the server with that variant's config and, for `tantivy`,
with sidecars built on the copy (`goldens.prepare`). Set the environment in `build_fixture.ENV`. Expected: every run
prints 0 differences and exits 0. A `--engine rust` option that does all this is worth adding here.
- [ ] **Step 5: Add this check to the `rust` CI job** on Linux, Windows and macOS.
- [ ] **Step 6: Commit** `feat(rust): serve read-only queries over HTTP`

---

### Task 14: The board, speed, and the decision

A long run: follow the `preflight` skill and the rules for jobs over 15 minutes.

**Files:**
- Modify: `rust/ACCEPTED_DIFFERENCES.md`, `docs/benchmarks/BASELINES.md`

- [ ] **Step 1: Run the board** with `scripts/parity/board.py` against `cymatix-rs`, on the same bed copies as phase 0, small beds first and the 947k bed last. Record the Rust commit and build flags in the meta file.
- [ ] **Step 2: Compare** with the phase 0 Python board. Expected: 0 differences on 7,039 questions.
- [ ] **Step 3: For each difference,** rerun that question with a dump on both engines and find the first differing stage. Add the smallest reproducing case to the fixture store, watch the Rust test fail, fix it, and run the bed again. A difference that is not worth matching goes to Max as a proposed entry in `ACCEPTED_DIFFERENCES.md`; it is not accepted until Max says so.
- [ ] **Step 4: Measure speed** on the 947k bed: the same 470 questions, one at a time, dumps off. Python with native kernels, then Rust, then Python, then Rust, on an otherwise idle machine. Expected: Rust's median and 95th percentile are no higher than Python's in both pairs. If not, profile; the first candidate is the compact tag path from Task 5. Repeat the board check after any speed change.
- [ ] **Step 5: Record** both results in `BASELINES.md` with commits, bed identity, the loaded config and the question set.
- [ ] **Step 6: Report to Max:** differences left, speed, and a recommendation on phase 2. If any difference is unexplained, the recommendation is to stop, as the spec says.
- [ ] **Step 7: Commit** `docs: record the Rust query path results`

---

## Done when

- The golden check passes on Linux, Windows and macOS in CI.
- The board shows no unexplained difference on any of the ten beds.
- The speed check passes, or Max has accepted the numbers.
- The store files are unchanged by everything Rust did.
