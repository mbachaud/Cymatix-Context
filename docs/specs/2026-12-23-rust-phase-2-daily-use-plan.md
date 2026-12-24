# Rust phase 2: daily use. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Max can work for a week on `cymatix-rs` alone: chats connect to it over MCP, it remembers what each session has seen, it learns from use, and it proxies model calls.

**Architecture:** `cymatix-core` gains one writer thread that owns the only write connection; readers stay as they are. Sessions, delivery, learning and saved exchanges are core modules that hand jobs to that thread. `cymatix-server` adds routes, the model proxy and the MCP front end. The MCP front end is a thin client of the HTTP server, as in Python, so any number of chats still means one program writing to the store.

**Tech Stack:** what phase 1 uses, plus `rmcp` 3.x (the official Rust MCP library), `reqwest` with rustls, `uuid`, `hmac`.

**Spec:** [2026-12-23-rust-rewrite-design.md](2026-12-23-rust-rewrite-design.md), sections 4, 5, 6 and 9. Needs [phase 1](2026-12-23-rust-phase-1-query-plan.md) merged.

## Decisions for Max

Everything marked **(my call)** can be changed. These five matter most.

1. **CWoLa rows keep being written.** The design says they stop because nothing in an answer depends on them. That is wrong: the "delivered N queries ago" note counts `cwola_log` rows. Rust writes the row and skips the sorting into buckets A and B, which only the unported trainer reads.
2. **No ingest in this phase.** `/ingest` and `cymatix_ingest` answer "not supported yet". Saving a chat exchange does add one document, so the code that stores a single document moves forward from phase 3. During the trial week, new files reach the Rust store only by taking a fresh snapshot of the stable lane, which also discards what the Rust lane learned.
3. **The store must already have the current tables.** Rust does not upgrade an old store in this phase. It refuses to write and says to open the store once with Python. Phase 3 needs table creation anyway and does it there.
4. **OpenTelemetry export moves to phase 4**, next to the launcher that turns it on. The packet trace, which is on by default, is in this phase.
5. **The launcher gets one new lane setting,** `program`, so the tray can run the Rust lane. The design allows only bug fixes in Python; without this, the trial week means starting the server by hand after every reboot.

## Global Constraints

- **Port, don't improve.** A Python oddity that changes output or stored rows is copied. A bug, or anything that depends on chance, is fixed in Python first and then matched.
- Pass means: ids, order, counts and text identical; scores and stored numbers within a relative `1e-9`.
- One writer thread. No other code gets a writable connection.
- A reply that depends on a write is sent after that write is committed, so the next question sees it, as in Python.
- A failed learning write never costs the caller the answer: it is logged as a warning and the answer is sent **(my call)**.
- `read_only: true` in a request stops learning writes, exactly as in Python. It does not stop the `health_log` row, the `cwola_log` row, the delivery log or the session's topic drift.
- `serve --read-only` opens the store as phase 1 did and writes nothing at all. Board runs use it.
- The server and the MCP listener accept loopback addresses only. `server.require_auth` still stops startup. Sign-in comes with the plugin host in phase 4.
- `cymatix-rs` runs on its own copy of a store. It never opens the stable lane's store, and nothing in this plan touches port 11437.
- Phase 1's rules on characters, stable sorts, `py_sum`, `IndexMap`, the variable limit of 32766 and panics still hold.
- A setting this phase does not support is an error at startup that names the key.
- `cargo clippy --locked -- -D warnings` and `cargo fmt --check` pass at every commit.
- Branch from `origin/beta` after phase 1 merges; PR to `beta`. No `Co-Authored-By: Claude` lines.

## Review Focus

- **Two chats use one session id at the same moment.** Expected: no lost delivery rows and no crash. (Task 5)
- **Another program holds the store's write lock for longer than the wait limit.** Expected: the answer arrives, one warning is logged, the next write works. (Task 3)
- **The client disconnects halfway through a streamed reply, or the model server dies.** Expected: the connection to the model server closes, no half exchange is saved, and the server keeps running. (Task 10)
- **The HTTP server is down or restarts while a chat has the MCP program open.** Expected: a clear tool error, then working calls once the server is back, with no restart of the chat. (Task 12)
- **The program is stopped while exchanges are waiting to be saved.** Expected: committed ones survive, the store opens cleanly, and stopping takes less than 10 seconds. (Task 8)

## Files

| File | Holds | Ported from |
|---|---|---|
| `rust/cymatix-core/src/writer.rs` | the writer thread, schema check, checkpoints | `KnowledgeStore._write_unit`, `checkpoint` |
| `rust/cymatix-core/src/learning.rs` | touches, links, harmonic weights, health and CWoLa rows | `touch_genes`, `link_coactivated`, `co_activation.py`, `log_health`, `cwola.log_query` |
| `rust/cymatix-core/src/tcm.rs` | topic drift per session | `scoring/tcm.py`, `_tcm_for` |
| `rust/cymatix-core/src/delivery.rs` | delivery log, elision stubs, manifest | `identity/session_delivery.py`, `_assemble` |
| `rust/cymatix-core/src/registry.rs` | parties, participants, attribution, HITL events | `identity/registry.py` |
| `rust/cymatix-core/src/upsert.rs` | storing one document and its index rows | `upsert_doc`, `storage/indexes.py`, density gate |
| `rust/cymatix-core/src/exchange.rs` | saving a chat exchange | `learn`, `Compressor.persist` fallback |
| `rust/cymatix-core/src/inspect.rs` | expand, fingerprint, preview, stats, single document | `retrieval/expand.py`, `routes_context.py`, `routes_admin.py` |
| `rust/cymatix-core/src/trace.rs` | packet trace | `telemetry/trace.py` |
| `rust/cymatix-server/src/routes/` | one file per route group; `lib.rs` keeps startup | `server/routes_*.py` |
| `rust/cymatix-server/src/proxy.rs` | `/v1/chat/completions` | `chat_proxy`, `helpers.py` |
| `rust/cymatix-server/src/tokens.rs` | token counters | `telemetry/metrics.py` |
| `rust/cymatix-server/src/mcp/` | tool table, stdio, HTTP, identity | `mcp/mcp_server.py` |
| `scripts/parity/write_check.py` | runs one sequence on both engines and compares the tables | new |
| `tests/parity/sequence.jsonl` | that sequence | new |

`engine.rs` is already large. New request handling goes in the modules above; the engine only calls them.

---

### Task 1: Make Python's writes repeatable, and build the write check

Two runs of Python on the same store must leave the same tables. Today they do not: `link_coactivated` keeps ten entries of a Python `set`, and which ten depends on the hash seed.

**Files:**
- Modify: `cymatix_context/clock.py`, `cymatix_context/knowledge_store.py` (`link_coactivated`), `cymatix_context/storage/co_activation.py` (`auto_link_by_entity`), `cymatix_context/identity/registry.py`, `cymatix_context/identity/cwola.py`, `rust/cymatix-core/src/clock.rs`
- Create: `scripts/parity/write_check.py`, `tests/parity/sequence.jsonl`
- Test: `tests/test_write_repeatable.py`, `tests/test_parity_write_check.py`

**Interfaces:**
- Produces:
  - `CYMATIX_TEST_NOW=@FILE`: both engines read the time from FILE at every call, so a sequence can move the clock. A plain number still freezes it.
  - `write_check.py run --engine python|rust [--rust BINARY] --store FILE --out DIR` and `write_check.py compare A B`.
  - `compare_stores(a: Path, b: Path) -> List[Difference]`.
  - A sequence line is `{"at": seconds, "method", "path", "body"}`. `"$NAME"` in a path or body is replaced with a value an earlier line saved through `"save": {"NAME": "json.path"}`.

Link rule **(my call)**: keep the existing links in their stored order, then add new peers in ranked order, and cut at ten. A full list therefore stays as it is; with the set, new peers sometimes pushed old ones out by chance.

`compare_stores` compares every table except the ones for features the design leaves out, and the shadow tables of the full-text index, which it checks with FTS5's `integrity-check` and the row count instead. It skips `bucket`, `bucket_assigned_at` and `requery_delta_s` in `cwola_log`. Random participant and event ids are replaced by their order of appearance. JSON columns are compared as parsed values, numbers within `1e-9`.

The sequence covers: questions with and without a session, a repeated question in one session, `read_only`, `ignore_delivered`, `clean`, a named profile, two parties, `/context/packet` with a session, register, announce, heartbeat with and without a presence note, HITL events, and streamed and plain proxy calls against a stub model server, including the same exchange twice and non-ASCII text.

- [ ] **Step 1: Write the failing tests:** `links_do_not_depend_on_the_hash_seed` (same calls in subprocesses with `PYTHONHASHSEED` 1 and 2 leave equal `epigenetics`); `a_full_link_list_keeps_its_entries`; `entity_links_break_ties_by_id`; `registry_uses_the_test_clock`; `clock_reads_the_file_each_time`; and for the comparer: a changed number, a missing row, an extra row and a swapped order inside a JSON list are each reported, and `1e-12` is not.
- [ ] **Step 2: Run** `python -m pytest tests/test_write_repeatable.py tests/test_parity_write_check.py`. Expected: FAIL.
- [ ] **Step 3: Implement.** `auto_link_by_entity` gets `ORDER BY shared DESC, gene_id`. In `registry.py` and `cwola.py`, `time.time()` becomes `clock.now()`.
- [ ] **Step 4: Run again,** then run the sequence twice with Python under different hash seeds and compare. Expected: PASS, and 0 differences.
- [ ] **Step 5: Run the golden check for Python.** Expected: 0 differences. If a golden moves because of the new link order, record it again and say so in the commit.
- [ ] **Step 6: Commit** `fix: make learning writes repeatable, and check them`

---

### Task 2: The writer thread

**Files:**
- Create: `rust/cymatix-core/src/writer.rs`
- Modify: `rust/cymatix-core/src/engine.rs`, `rust/cymatix/src/main.rs`
- Test: `rust/cymatix-core/tests/writer.rs`

**Interfaces:**
- Produces:

```rust
pub struct Writer;                                          // Send + Sync
impl Writer {
    pub fn open(path: &Path, config: &Config) -> Result<Writer, StoreError>;
    /// Runs `job` in one transaction on the writer thread and waits for the commit.
    pub fn write<T: Send + 'static>(
        &self, job: impl FnOnce(&Transaction<'_>) -> Result<T, StoreError> + Send + 'static,
    ) -> Result<T, StoreError>;
    pub fn checkpoint(&self, mode: Checkpoint) -> Result<(), StoreError>;
    pub fn close(self);                                     // finishes queued jobs, then stops
}
pub enum Access { ReadOnly, ReadWrite }
impl Engine { pub fn open(store: &Path, config: Config, access: Access, clock: Arc<dyn Clock>, env: Env<'_>) -> Result<Engine, EngineError>; }
```

Python commits touches, links and weights one after another. Rust puts one request's learning writes in a single transaction **(my call)**: the tables end up the same, and a crash cannot leave half of them.

Connection settings (journal mode, synchronous, busy timeout, cache) are the ones `KnowledgeStore` sets on its writer. A passive checkpoint runs at Python's interval.

- [ ] **Step 1: Write the failing tests:** `jobs_run_in_order`; `an_error_rolls_the_job_back`; `a_panicking_job_does_not_stop_the_writer`; `a_store_without_current_tables_is_refused` (the message names the missing table or column and says to open the store once with Python); `read_only_leaves_the_file_unchanged`; `close_finishes_queued_jobs`.
- [ ] **Step 2: Run** `cargo test -p cymatix-core --test writer`. Expected: FAIL to compile.
- [ ] **Step 3: Implement,** and add `--read-only` to `serve`.
- [ ] **Step 4: Run again,** and the golden check with `--read-only`. Expected: PASS, and 0 differences.
- [ ] **Step 5: Commit** `feat(rust): one writer thread for the store`

---

### Task 3: Learning writes

**Files:**
- Create: `rust/cymatix-core/src/learning.rs`, `scripts/parity/learning_vectors.py`
- Modify: `rust/cymatix-core/src/document.rs` (write `epigenetics` and `promoter` as Pydantic does), `rust/cymatix-core/src/engine.rs`
- Test: `rust/cymatix-core/tests/learning.rs`

**Interfaces:**
- Consumes: `Writer::write`.
- Produces:

```rust
pub struct TailWrites { /* candidates, weights, health, cwola row, read_only, now */ }
pub fn harmonic_weights(docs: &[Document], peak_width: f64) -> Vec<(String, String, f64)>;
pub fn write_tail(tx: &Transaction<'_>, tail: &TailWrites) -> Result<(), StoreError>;
pub fn synthetic_session(client: &str, now: f64, config: &Config) -> String;
```

Details that are easy to miss:
- The writes cover every **candidate**, not only the delivered documents.
- A touch adds one access, raises decay by 0.1 up to 1.0, keeps the last 100 access times, and sets the document's state to open.
- An empty `epigenetics` value is skipped.
- No endpoint updates `last_verified_at`: the know or miss step always calls `revalidate_and_mark` with `read_only=True`. Phase 1's check needs no change.
- `/context/packet` writes no learning, delivery or CWoLa rows. Its `session_id` only matters for `clean` and for the packet trace, so repeated packets are not elided.
- The made-up session id (`syn_…`) goes only into the CWoLa row. It never switches on delivery tracking.

- [ ] **Step 1: Write the failing tests:** JSON written back from every fixture document equals Python's bytes; `harmonic_weights` matches the vectors; the tables match Python's after the sequence's `/context` and `/context/packet` lines; `read_only_still_logs_health_and_cwola`; `a_locked_store_still_answers`.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): learn from queries`

---

### Task 4: Topic drift per session

**Files:**
- Create: `rust/cymatix-core/src/tcm.rs`, `scripts/parity/tcm_vectors.py`
- Modify: `rust/cymatix-core/src/refine.rs`
- Test: `rust/cymatix-core/tests/tcm.rs`

**Interfaces:**
- Produces:

```rust
pub struct Sessions;                                       // Send + Sync, 256 sessions, least recently used goes first
impl Sessions {
    pub fn context(&self, session: Option<&str>) -> Option<Snapshot>;   // counts as a use
    pub fn drift(&self, session: &str, docs: &[Document]);              // creates the session if new
    pub fn reset(&self, session: Option<&str>);                         // None clears all
}
```

20 numbers per session, `beta` 0.5, history of 64. The input for a document is its 20-number embedding if it has one, else its tags hashed with MD5, else its codons. As in phase 1, match Python's plain-loop arithmetic (`CYMATIX_MATH=loops`).

- [ ] **Step 1: Write the failing tests:** vectors for drift over 70 documents, with an embedding, tags only and codons only; `the_257th_session_drops_the_oldest_used`; `clean_resets_one_session`; `clean_without_a_session_resets_all`; a session's second answer equals Python's.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement,** and use the snapshot in the refiners.
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): follow the topic of a session`

---

### Task 5: Session delivery

**Files:**
- Create: `rust/cymatix-core/src/delivery.rs`
- Modify: `rust/cymatix-core/src/assemble.rs`, `companions.rs`, `engine.rs` (remove `refuse_session`)
- Modify: `scripts/parity/build_fixture.py` (session questions), `tests/parity/`
- Test: `rust/cymatix-core/tests/delivery.rs`

**Interfaces:**
- Produces:

```rust
pub struct Delivered { pub at: f64, pub retrieval_id: Option<i64> }
pub fn delivery_session(session: &str, profile: Option<&str>) -> String;     // "<id>@profile:<name>"
pub fn already_delivered(conn: &Connection, session: &str, gene_id: &str) -> Result<Option<Delivered>, StoreError>;
pub fn queries_since(conn: &Connection, session: &str, at: f64) -> Result<i64, StoreError>;
pub fn stub(gene_id: &str, queries_ago: i64, age_s: f64) -> String;
pub fn manifest(conn: &Connection, session: &str, limit: i64) -> Result<Vec<Value>, StoreError>;
```

A document already sent is replaced by the stub and is not logged again. With `ignore_delivered` it is sent in full and logged. Companion documents already sent are left out. The stub's text, its place in the token budget and its effect on know or miss come from `_assemble`.

- [ ] **Step 1: Add session questions to the fixture sequence:** the same question twice; the clock moved between them, so both forms of the age appear; `ignore_delivered`; two profiles in one session; companions.
- [ ] **Step 2: Write the failing tests:** full answers and tables match Python's for those lines; `two_threads_one_session_lose_no_rows`.
- [ ] **Step 3: Run.** Expected: FAIL.
- [ ] **Step 4: Implement,** and add `GET /session/{id}/manifest`.
- [ ] **Step 5: Run again.** Expected: PASS.
- [ ] **Step 6: Commit** `feat(rust): do not send a session the same document twice`

---

### Task 6: Participants and HITL events

**Files:**
- Create: `rust/cymatix-core/src/registry.rs`, `rust/cymatix-server/src/routes/sessions.rs`
- Test: `rust/cymatix-core/tests/registry.rs`, `rust/cymatix-server/tests/sessions.rs`

**Interfaces:**
- Produces: `POST /sessions/register`, `/sessions/{id}/announce`, `/sessions/{id}/heartbeat`; `GET /sessions`, `/sessions/{handle}/recent`; `POST /hitl/emit`, `GET /hitl/recent`; and

```rust
pub fn ensure_party(tx: &Transaction<'_>, party: &str, now: f64) -> Result<(), StoreError>;
pub fn attribute(tx: &Transaction<'_>, gene_id: &str, party: &str, participant: Option<&str>, now: f64) -> Result<(), StoreError>;
```

`sweep` runs at Python's interval. A heartbeat with a presence note needs Task 7; until then it answers 501.

- [ ] **Step 1: Write the failing tests:** the sequence's session and HITL lines give Python's status codes, bodies and rows; each 400 and 404 in `routes_registry.py` has one case; `status_ages_from_active_to_gone`; `sweep_keeps_the_party_of_a_deleted_participant`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): sessions and human-in-the-loop events`

---

### Task 7: Store one document

**Files:**
- Create: `rust/cymatix-core/src/upsert.rs`, `scripts/parity/upsert_vectors.py`
- Test: `rust/cymatix-core/tests/upsert.rs`

**Interfaces:**
- Produces:

```rust
pub enum Gate { Apply, Bypass }
pub fn gene_id(content: &str) -> String;                    // make_gene_id
pub fn density_gate(doc: &Document, rules: &GateRules) -> (Chromatin, &'static str);
pub fn upsert(tx: &Transaction<'_>, doc: &mut Document, gate: Gate, config: &Config, now: f64) -> Result<String, StoreError>;
```

One transaction writes the `genes` row, tags, full-text row, entity links and filename row. For a full-text index that keeps no text of its own, the old row must be read **before** `genes` and the tags change, and deleted with those exact values; otherwise the index is damaged. Stores with the older kind of index are supported too. Bulk mode, file tags and claims are phase 3. The tables' triggers keep the search sidecars' change log, so the sidecars need no code here; rebuilding them is phase 3.

A passive checkpoint runs every 50 documents and a truncating one every 500.

- [ ] **Step 1: Write the failing tests:** tables match Python's after storing the vectors: a new document, the same one again, changed tags, more than 15 entities, an entity above the hub limit, a denied path, a sparse text, non-ASCII, and an empty text; each on both kinds of full-text index, with FTS5 `integrity-check` clean afterwards; `a_failed_upsert_leaves_nothing`; `a_new_document_is_found_by_the_next_query`, with and without sidecars.
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement,** then the presence note on heartbeat (`Gate::Bypass`, id `presence:<participant>`).
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): store a document`

---

### Task 8: Save a chat exchange

**Files:**
- Create: `rust/cymatix-core/src/exchange.rs`
- Test: `rust/cymatix-core/tests/exchange.rs`

**Interfaces:**
- Consumes: `upsert`, `ensure_party`, `attribute`.
- Produces: `Engine::learn(&self, query: String, response: String, party: Option<String>)`. It returns at once; the work is a job for the writer thread. `Engine::close(self)` finishes queued jobs, for at most 8 seconds.

The document is what Python builds without a language model: content `User query: …\n\nAssistant response: …`, complement `Q: {query[:200]} A: {response[:300]}`, codons `["exchange"]`, summary `query[:100]`. With a party, the id is made from the party and the text, and the owner is recorded **before** the document. Between the two there is no gap in Rust, since both are in one transaction.

A saved exchange can be found while it is still waiting, by its owner only: port `_pending`. The buffer for session consolidation is dropped with that feature, so `/stats` reports `session_buffer_size` 0 **(my call)**.

- [ ] **Step 1: Write the failing tests:** tables match Python's for the sequence's exchanges; `another_party_never_finds_it`, both waiting and stored; `an_exchange_without_a_party_is_found_by_all`; `closing_saves_what_is_queued`; `killing_the_process_leaves_a_clean_store` (a child process, `PRAGMA integrity_check`).
- [ ] **Step 2: Run.** Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): save chat exchanges`

---

### Task 9: The remaining read endpoints

**Files:**
- Create: `rust/cymatix-core/src/inspect.rs`, `rust/cymatix-server/src/routes/inspect.rs`, `rust/cymatix-server/src/tokens.rs`
- Modify: `scripts/parity/build_fixture.py`, `tests/parity/`
- Test: `rust/cymatix-core/tests/inspect.rs`, `rust/cymatix-server/tests/http.rs`

**Interfaces:**
- Produces: `POST /context/refresh-plan`, `POST /fingerprint`, `GET /context/expand`, `/debug/preview`, `/debug/resonance`, `/genes/{id}`, `/documents/{id}`, `/stats`, `/health/history`, `/metrics/tokens`; and

```rust
pub struct TokenCounter;                                   // metrics.json next to the store, same fields as Python
impl TokenCounter {
    pub fn open(path: &Path, now: f64) -> Self;
    pub fn add(&self, prompt: i64, completion: i64, estimated: bool);
    pub fn snapshot(&self) -> Value;
    pub fn flush(&self);
}
```

Port `/genes/{id}` from `beta` as it is on the day this task starts; reading a document by id is being changed there ([#663](https://github.com/mbachaud/Cymatix-Context/pull/663)).

`/health` and `/stats` leave the question threads and use one of their own, so a health check answers while eight long questions run. This was left over from phase 1.

- [ ] **Step 1: Add questions** for each endpoint to the fixture (each fingerprint profile, a score floor, each expand direction, an unknown id, each documented 400) and record Python's answers.
- [ ] **Step 2: Write the failing tests:** every new golden matches; `health_answers_while_all_question_threads_are_busy`; `lifetime_tokens_survive_a_restart`; `a_damaged_metrics_file_starts_at_zero`.
- [ ] **Step 3: Run.** Expected: FAIL.
- [ ] **Step 4: Implement.**
- [ ] **Step 5: Run again,** then the golden check over HTTP. Expected: PASS, and 0 differences.
- [ ] **Step 6: Commit** `feat(rust): serve the remaining read endpoints`

---

### Task 10: The model proxy

**Files:**
- Create: `rust/cymatix-server/src/proxy.rs`, `tests/parity/stub_upstream.py`
- Test: `rust/cymatix-server/tests/proxy.rs`

**Interfaces:**
- Consumes: `Engine::context_window` (the window without the `/context` reply around it; split it out of `context_body`), `Engine::learn`, `TokenCounter::add`.
- Produces: `POST /v1/chat/completions`.

From `chat_proxy` and `_munge_messages`: the last user message is the question; the decoder prompt and the context go into the system message; a store below `cold_start_threshold` keeps the last two turns and a larger one drops the history; small models get `/no_think` and temperature 0; without a user message the request is passed on unchanged; the model server's error status is passed on. Streams are passed on line by line, unbuffered. The exchange is saved after the last byte, unless `CYMATIX_DISABLE_LEARN` is set.

`stub_upstream.py` is a small model server that records what it receives and plays back prepared replies.

- [ ] **Step 1: Write the failing tests:** what the stub receives equals what it receives from Python, for each rule above; the client gets the same status, content type and bytes as from Python (which rewrites line endings); `the_first_chunk_arrives_before_the_last_is_sent`; `a_client_that_leaves_closes_the_upstream_and_saves_nothing`; `an_upstream_that_dies_midway_saves_nothing`; `an_unreachable_upstream_gives_pythons_status`; tokens are counted from `usage`, else estimated.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** with `reqwest`; a connect timeout of 10 seconds, and the upstream timeout from the config.
- [ ] **Step 4: Run again.** Expected: PASS. Reading the code, Python saves only after a complete stream; if a test shows otherwise, fix Python first, then match.
- [ ] **Step 5: Commit** `feat(rust): proxy model calls with context`

---

### Task 11: Packet trace

**Files:**
- Create: `rust/cymatix-core/src/trace.rs`, `rust/cymatix-server/src/routes/trace.rs`
- Test: `rust/cymatix-core/tests/trace.rs`

**Interfaces:**
- Produces: `POST /trace/action`, `GET /trace/recent`, `GET /trace/{packet_id}`; and `Tracer::{open, emit, get, recent, action, close}`.

The format is [packet-trace-v0](packet-trace-v0.md). Same folder, key file, hash chain, rotation and settings as Python. Records are written on a background thread from a queue of 10,000; a full queue drops the record with a warning and never delays an answer. At level `metadata` no question or document text may appear in the file.

- [ ] **Step 1: Write the failing tests:** each record passes `packet-trace-v0.schema.json` and equals Python's for the same request apart from times, ids and engine name; `metadata_has_no_text`; Python's `verify_chain` accepts a file Rust wrote, and Rust continues a chain Python started; `off_writes_nothing`; `a_full_queue_does_not_block`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): record packet traces`

---

### Task 12: MCP over stdio

**Files:**
- Create: `rust/cymatix-server/src/mcp/mod.rs`, `mcp/tools.rs`, `mcp/tools.json`, `mcp/client.rs`, `mcp/identity.rs`, `scripts/parity/mcp_tools.py`
- Modify: `rust/cymatix/src/main.rs`
- Test: `rust/cymatix-server/tests/mcp_stdio.rs`, `tests/test_mcp_parity.py`

**Interfaces:**
- Produces: `cymatix-rs mcp serve [--url URL]`, reading the same `CYMATIX_MCP_*` and identity variables as Python.

```rust
pub enum Profile { Lean, Full, RemoteRead }
pub fn tools(profile: Profile) -> Vec<Tool>;
pub async fn call(name: &str, args: JsonObject, who: &Identity, http: &CymatixClient) -> CallToolResult;
```

`tools.json` holds each tool's name, description, input schema and annotations, exported from Python by `mcp_tools.py`, so models see the same tools. Four tools go: `cymatix_neighbors`, `cymatix_document_neighbors`, `cymatix_bridge_status` and `cymatix_consolidate`. Two stay listed but answer with an error until phase 3: `cymatix_ingest` and `cymatix_swap_db`. Its text: "This Cymatix server cannot ingest yet. Use the stable lane." **(my call)**

Checked in the library's documentation (3.17.0): stdio and streamable HTTP servers, hand-written `list_tools` and `call_tool`, raw JSON schemas, annotations, Rust 1.88 or later. Not confirmed there: how a tool call sees HTTP headers, and the names of the stateless and JSON-reply settings. Step 1 settles both.

The program registers itself at start and sends heartbeats, like Python's. Failing to register is a warning. Logs go to stderr only; one stray line on stdout breaks the connection.

- [ ] **Step 1: Try the library** in a throwaway program: one tool with a raw schema and annotations over stdio, and over HTTP without sessions, reading a request header. Write what works into this plan. If headers do not reach the call, the axum layer in Task 13 passes them on through a task-local. If something else is missing, write the protocol by hand: it is JSON-RPC with four methods here.
- [ ] **Step 2: Write the failing tests:** `tests/test_mcp_parity.py` drives both programs with Python's MCP client: `tools/list` is equal for the lean and full profile apart from the four; every tool sends the same HTTP request as Python to a recording server and returns the same result, including errors; `nothing_but_protocol_on_stdout`; `works_again_after_the_server_restarts`; `an_empty_url_variable_uses_the_default`.
- [ ] **Step 3: Run.** Expected: FAIL.
- [ ] **Step 4: Implement.**
- [ ] **Step 5: Run again.** Expected: PASS on Windows and Linux.
- [ ] **Step 6: Commit** `feat(rust): MCP over stdio`

---

### Task 13: MCP over HTTP

**Files:**
- Create: `rust/cymatix-server/src/mcp/http.rs`
- Test: `rust/cymatix-server/tests/mcp_http.rs`

**Interfaces:**
- Produces: `cymatix-rs mcp serve --http [--port 11441] [--profile lean|full|remote-read]`.

As in Python: no protocol sessions, JSON replies, identity from the `X-Cymatix-Agent`, `-User` and `-Party` headers (a value outside `^[A-Za-z0-9._:@-]{1,64}$` is ignored with one warning per header), the caller's `session_id` is ignored and nothing is elided, `Host` and `Origin` must be loopback, and `CYMATIX_MCP_HTTP_TOKEN` is compared in constant time. `remote-read` refuses to start if it would expose any other tool.

Binding to another address and forwarding sign-in are not ported in this phase; asking for either stops startup with a message.

- [ ] **Step 1: Write the failing tests:** port the cases of `tests/test_mcp_http.py` so that they run against either program; add `two_callers_do_not_mix_identity` (100 overlapping calls with two parties) and `a_foreign_host_header_is_refused`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.** The `Host`, `Origin` and token checks are our own axum layer, whatever the library offers.
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): MCP over HTTP`

---

### Task 14: Let the launcher run a Rust lane

**Files:**
- Modify: `cymatix_context/config.py` (`LaneConfig.program: str = ""`), `cymatix_context/launcher/supervisor.py`, `launcher/lane_supervisors.py`, `cymatix_context/lanes.py`, `wiki/Configuration.md`, `CLAUDE.md`
- Test: `tests/test_launcher_lanes.py`

**Interfaces:**
- Produces: `[[lanes]] program = "C:/…/cymatix-rs.exe"`. The supervisor then runs `<program> serve --config … --store … --host … --port …`, and recognises its own process by that program path plus the port. `program` cannot be combined with `python_executable` or `engine_path`. The primary lane cannot have it.

- [ ] **Step 1: Write the failing tests:** the exact command; `a_rust_lane_is_recognised_after_a_launcher_restart`; `another_program_on_the_port_is_not_adopted`; both refused combinations; a lane without `program` starts exactly as before.
- [ ] **Step 2: Run** `python -m pytest tests/test_launcher_lanes.py`. Expected: FAIL.
- [ ] **Step 3: Implement,** and follow the `wiki-sync` skill for the new key.
- [ ] **Step 4: Run again,** with the config and wiki sync tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat: run a lane with another server program`

---

### Task 15: The checks

A long run: follow the `preflight` skill and the rules for jobs over 15 minutes.

**Files:**
- Modify: `.github/workflows/ci.yml`, `docs/benchmarks/BASELINES.md`, `rust/ACCEPTED_DIFFERENCES.md`, `CHANGELOG.md`

- [ ] **Step 1: Run the write check** on the fixture stores and on a copy of one real bed, Python against Rust, with a second Python run as the control. Expected: 0 differences in both comparisons. Add the fixture part to the `rust` CI job on all three systems.
- [ ] **Step 2: Run the board** with `--read-only` on the same ten beds. Expected: 0 differences on 7,039 questions, and unchanged store files.
- [ ] **Step 3: Measure speed at 947k with learning on:** the same 470 questions as phase 1, one at a time, each engine starting from a fresh copy of the bed; Python, Rust, Python, Rust. Expected: Rust's median and 95th percentile are no higher than Python's in both pairs. Writes make the store "changed", which switches off a phase 1 shortcut, so this can differ from the read-only result.
- [ ] **Step 4: Run eight clients at once** for ten minutes on a copy of a bed, mixing questions, sessions, exchanges and heartbeats. Expected: no failed request, `PRAGMA integrity_check` clean, and memory that levels off.
- [ ] **Step 5: Handle differences** as in phase 1, Task 14: smallest case into the fixture, failing test, fix. Only Max accepts a difference.
- [ ] **Step 6: Record** results with commits, bed identity, loaded config and question set.
- [ ] **Step 7: Commit** `docs: record the Rust daily use checks`

---

### Task 16: The week

This changes Max's own setup, so each step waits for Max's word.

- [ ] **Step 1: Prepare,** and show Max before applying: a lane `rust` on port 11442 with `program`, its own folder and `genome_source = "snapshot:stable"`; and an MCP entry that runs `cymatix-rs mcp serve --url http://127.0.0.1:11442`. State the store's size and the free disk space.
- [ ] **Step 2: Smoke test on that lane:** one question, the same question again (elided), a proxied chat if Max uses the proxy, a session listing, and a lane restart from the tray.
- [ ] **Step 3: Max uses it for seven days.** Going back takes one step: switch the MCP entry back to the stable lane. Nothing on the stable lane changes during the week.
- [ ] **Step 4: Each problem** gets a failing test and a fix. A problem that forces a switch back restarts the seven days **(my call)**.
- [ ] **Step 5: Report:** problems found, warnings in the lane's log, `integrity_check` on its store, and a recommendation on phase 3.

---

## Done when

- The write check shows no unexplained difference, on the fixture in CI and on one real bed.
- The board and speed checks pass, or Max has accepted the numbers.
- Max has used the Rust lane for seven days without going back.

## Not in this phase

Ingest, sync, tombstones, compaction, vacuum, store swap and creating or upgrading a store (phase 3). CLI, launcher pages, sign-in, plugins and OpenTelemetry (phase 4). `/admin/*` endpoints other than `config-dump` come with the phase whose feature they serve.
