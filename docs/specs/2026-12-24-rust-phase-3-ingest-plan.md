# Rust phase 3: ingest. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `cymatix-rs` builds and maintains a store on its own: files, HTTP and MCP ingest, folder sync and upkeep, with the same documents, tags and links as Python.

**Architecture:** Splitting and tagging become pure modules in `cymatix-core`, with no store and no clock. An ingest module turns their output into one transaction on the existing writer thread. Bulk ingest runs splitting and tagging on worker threads and writes in input order. The index builders in `native/` are reused as they are.

**Tech Stack:** what phases 1 and 2 use, plus `tree-sitter` with the Python, Rust, JavaScript and TypeScript grammars.

**Spec:** [2026-12-23-rust-rewrite-design.md](2026-12-23-rust-rewrite-design.md), sections 4, 5, 6 and 9. Needs [phase 2](2026-12-23-rust-phase-2-daily-use-plan.md), which is merged.

## What is there already

Phase 2 moved half of ingest forward to save chats: storing one document with its tags, entities, links and full-text row, and the density gate (`upsert.rs`); one writer thread (`writer.rs`); reading both index files (`sidecars.rs`). `native/` builds both index files. Missing: splitting, tagging, file-level parents, ownership, creating tables, the command, sync and upkeep.

## Decisions for Max

Everything marked **(my call)** can be changed. These six matter most.

1. **Python's tagger is fixed first, and its output changes.** Which topic tags a document gets depends on Python's random hash seed. On 523 chunks of this repository, two runs ordered the tags differently on 281 and stored different tags on 124. No port can match that. Ties will go to the term that appears first in the text. `TAGGER_VERSION` becomes 3, so beds built before and after are not comparable without a rebuild.
2. **Match first, improve later.** Blocks stay at 4,000 characters and nothing about splitting or tagging gets better in this phase. Changes come afterwards, in Rust only.
3. **Code is always split along its syntax tree** for Python, Rust, JavaScript and TypeScript. In Python that needs the optional `[ast]` extra; a plain install uses patterns instead. The answer key is Python with `[ast]`.
4. **Rust creates new stores and upgrades those last opened by 0.14.0 or later.** An older store is refused, with the advice to open it once with Python 0.15. Before the cutover we decide whether anybody still needs that step.
5. **Left out, each with an error that names it:** `--okf`, `[ingestion] symbol_graph = true`, and sharded stores. `tagger_impl = "spacy"` gives a warning and uses the rules tagger, as the design says.
6. **Two Python oddities are copied, not fixed.** `cymatix ingest` turns Windows line endings into `\n` and folder sync keeps them, so one file can become two sets of documents. Compaction demotes only files on the deny list, because the rest of it waits for vectors that no longer exist. Fixing either changes stores; that is a decision for after the port.

## Global Constraints

- **Port, don't improve.** An oddity that changes stored rows is copied. A bug, or anything that depends on chance, is fixed in Python first and then matched.
- Pass means: `compare_stores` finds 0 differences. Ids, text, order and counts are identical, stored numbers within a relative `1e-9`.
- One transaction per document. If anything in it fails, nothing of that document is stored, and the next one goes on.
- Splitting and tagging happen before the transaction starts, never while it is open.
- Only the writer thread has a writable connection. Creating tables and rebuilding indexes run there too.
- All limits count characters as Python does, not bytes: 4,000 per block, 50,000 for the tagger, 1,024 for a file's parent, and every `[:n]` in the tagger. The one exception is the syntax-tree splitter, whose 4,000 counts UTF-8 bytes.
- Patterns follow Python's Unicode rules for `\w`, `\b`, `\s`, `\d` and case folding (`pytext.rs`).
- Every new time stamp comes from `Clock`.
- Tests and checks write only to stores they made. Nothing touches ports 11437 and 11442, their folders, or the beds under `F:/tmp`.
- `cargo clippy --locked --workspace --all-targets --no-deps -- -D warnings` and `cargo fmt -p cymatix-core -p cymatix-server -p cymatix -- --check` pass at every commit.
- Branch from `origin/beta`; PR to `beta`. No `Co-Authored-By: Claude` lines.

## Review Focus

- **A file that is not valid UTF-8, or has a byte order mark.** Expected: the same replacement characters and the same ids as Python. (Task 3)
- **Deeply nested or generated code.** Expected: no stack overflow; the document is stored. (Task 4)
- **Ctrl-C, a full disk or a crash during a big ingest.** Expected: finished files stay, no half document, dropped indexes come back at the next start. (Task 9)
- **A question arrives while a big ingest runs in the same store.** Expected: it is answered from the committed documents, without waiting for the ingest to end. (Task 9)
- **A synced folder's drive is unplugged.** Expected: nothing is tombstoned. (Task 11)

## Files

| File | Holds | Ported from |
|---|---|---|
| `rust/cymatix-core/src/chunk.rs` | splitting text, and code by patterns | `encoding/fragments.py` |
| `rust/cymatix-core/src/chunk_code.rs` | splitting code along its syntax tree | `encoding/tree_chunker.py` |
| `rust/cymatix-core/src/tagger/rules.rs` | sentences, entities, noun phrases | `tagger_rules.py` |
| `rust/cymatix-core/src/tagger/mod.rs`, `words.rs` | tags, facts, summary; the word lists | `tagger.py` |
| `rust/cymatix-core/src/provenance.rs` | source kind, volatility, support span | `identity/provenance.py` |
| `rust/cymatix-core/src/ownership.rs` | whose copy of a text is stored | `identity/ownership.py` |
| `rust/cymatix-core/src/schema.rs` | creating and upgrading tables | `storage/ddl.py`, `storage/provenance.py` |
| `rust/cymatix-core/src/ingest.rs` | one document, many documents | `ingest`, `ingest_many`, `_upsert_parent_doc` |
| `rust/cymatix-core/src/bulk.rs` | dropping and rebuilding secondary indexes | `storage/bulk.py` |
| `rust/cymatix-core/src/build_sidecars.rs` | building both index files, and the background refresh | `storage/sidecars.py`, `sidecar_refresh.py` |
| `rust/cymatix-core/src/sync.rs` | folder sync | `sync/tracker.py`, `sync/worker.py` |
| `rust/cymatix-core/src/upkeep.rs` | tombstone, compact, vacuum, facts backfill | `knowledge_store.py`, `routes_admin.py` |
| `rust/cymatix-server/src/routes/{ingest,admin,sync}.rs` | the endpoints | `server/routes_*.py` |
| `rust/cymatix/src/ingest.rs` | the `ingest` command | `cli/cmd_ingest.py` |
| `scripts/parity/ingest_check.py` | builds one folder with both engines and compares the stores | new |

---

### Task 1: Make Python's ingest repeatable, and fix the compact endpoint

**Files:**
- Modify: `cymatix_context/tagger.py` (`_extract_domains`, `TAGGER_VERSION`), `cymatix_context/identity/ownership.py`, `cymatix_context/sync/tracker.py`, `cymatix_context/identity/provenance.py`, `cymatix_context/server/routes_admin.py`
- Test: `tests/test_ingest_repeatable.py`, `tests/test_admin_compact.py`

**Interfaces:**
- Produces: `CpuTagger.pack` gives the same document for the same input under every `PYTHONHASHSEED`. `TAGGER_VERSION = 3`. `POST /admin/compact?dry_run=` answers with the counts of `compact_genome`; `density_threshold` and `access_threshold`, which nothing reads, are gone.

`words = set(re.findall(...))` becomes `dict.fromkeys(...)`. The later sort by frequency is stable, so ties keep the order of first appearance.

- [ ] **Step 1: Write the failing tests:** `tags_do_not_depend_on_the_hash_seed` (`pack` over `docs/*.md` and `cymatix_context/*.py` in subprocesses with seeds 1 and 2; all fields equal); `a_folder_ingested_twice_gives_equal_stores` (seeds 1 and 2, frozen clock, `compare_stores` finds nothing); `ties_go_to_the_term_that_appears_first`; `compact_answers_with_its_counts` (HTTP 200, `scanned` equals the open documents); `compact_dry_run_changes_nothing`.
- [ ] **Step 2: Run** `python -m pytest tests/test_ingest_repeatable.py tests/test_admin_compact.py`. Expected: FAIL; compact with an unexpected keyword argument.
- [ ] **Step 3: Implement.** `time.time()` becomes `clock.now()` in the three identity and sync modules.
- [ ] **Step 4: Run again,** then the full suite. Expected: PASS.
- [ ] **Step 5: Build the six release corpora again** with `cymatix ingest` and the two LongMemEval-S store sets, at new paths. They are the answer key for task 14. Run the board questions on the six: report the paired change against the stores of `2026-12-24-v0150-release-board`, and stop for a decision if it is a significant loss. New `BASELINES.md` row.
- [ ] **Step 6: Commit** `fix: ingest gives the same tags on every run`

This task is a PR of its own and is worth merging even if the rest waits.

---

### Task 2: The ingest check

**Files:**
- Create: `scripts/parity/ingest_check.py`
- Modify: `scripts/parity/write_check.py` (compare the words of the text indexes)
- Test: `tests/test_parity_ingest_check.py`

**Interfaces:**
- Consumes: `compare_stores(a: Path, b: Path) -> List[Difference]`.
- Produces: `ingest_check.py folder DIR`, `build --engine python|rust [--rust BINARY] --folder DIR --out STORE`, `compare A B`, `check [--rust BINARY]`; `write_folder(folder: Path) -> Path`, `folder_files()`.

The script writes the folder; it is not kept in git, which would change line ends and bytes that are no text. It holds, a few files each: Markdown, plain text, JSON, TOML, YAML; code in Python, Rust, JavaScript, TypeScript, TSX, Go and SQL; an empty file, one of only spaces, one of 3,999, 4,000 and 4,001 characters without a line break; Windows line endings; a byte order mark; bytes that are not UTF-8; accents, Chinese, emoji and `İ`; two files with the same text; a deny-listed name; a file with few tags, which the gate shrinks; a 60 KB file; names that sort differently in upper and lower case.

- [ ] **Step 1: Write the failing tests:** `one_changed_tag_is_reported`; `a_missing_parent_is_reported`; `row_order_matters` (documents compared in `rowid` order); `python_against_itself_is_equal`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** A shrunk document fails SQLite's strict index check by design, since only the index has its full text; the word comparison covers it.
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `test: compare two engines' stores built from one folder`

---

### Task 3: Splitting text, and code by patterns

**Files:**
- Create: `rust/cymatix-core/src/chunk.rs`, `scripts/parity/chunk_vectors.py`
- Test: `rust/cymatix-core/tests/chunk.rs`

**Interfaces:**
- Produces:

```rust
#[derive(Debug, Clone, PartialEq)]
pub struct Chunk { pub text: String, pub index: i64, pub is_fragment: bool }
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Kind { Text, Code }
impl Kind { pub fn of_file(path: &Path) -> Kind; pub fn of_request(content_type: &str) -> Kind; }
pub const BLOCK_CHARS: usize = 4000;
pub fn decode(bytes: &[u8], newlines: Newlines) -> String;      // UTF-8 with replacement
pub enum Newlines { Translate, Keep }                           // the command, sync
pub fn split(text: &str, kind: Kind, path: Option<&str>) -> Vec<Chunk>;
```

`split` for code calls task 4 first and falls back to patterns for any other language. Until task 4 it always falls back.

- [ ] **Step 1: Write the vector script and the failing tests:** `text_splits_like_python`, `code_splits_like_python_without_a_grammar`, `bytes_decode_like_python`, `a_hard_cut_keeps_the_untrimmed_text` (only whole blocks are trimmed), `content_types_match_the_command`.
- [ ] **Step 2: Run** `cargo test -p cymatix-core --test chunk`. Expected: FAIL to compile.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): split text and code into blocks`

---

### Task 4: Splitting code along its syntax tree

**Files:**
- Create: `rust/cymatix-core/src/chunk_code.rs`
- Modify: `rust/cymatix-core/Cargo.toml`, `pyproject.toml` (pin the grammars), `scripts/parity/chunk_vectors.py`
- Test: `rust/cymatix-core/tests/chunk_code.rs`

**Interfaces:**
- Produces: `pub(crate) fn split_by_syntax(code: &str, path: &str) -> Option<Vec<Chunk>>`; `None` means use the patterns.

Ported from `chunk_code_ast_with_meta` without its metadata: recursive split, gaps kept, last-resort cut on a character boundary, greedy merge up to 4,000 bytes. Extensions known to Python but without a grammar there (Go, Java, C, C++, Ruby, Lua) return `None`.

Both engines use the same grammar releases, which exist as Python packages and as crates (checked 2026-12-24): python 0.25.0, rust 0.24.2, javascript 0.25.0, typescript 0.23.2. The `[ast]` extra asks for `>=0.23` today and gets these exact versions, so the two cannot drift. Library: tree-sitter 0.26.

Python gives up on code nested deeper than its recursion limit and uses the patterns. Rust walks with its own stack and has no such limit; that goes into `ACCEPTED_DIFFERENCES.md` for Max to approve, with the number of files affected in the task 14 corpora.

- [ ] **Step 1: Write the failing tests:** `each_language_splits_like_python` (vectors from this repository's own files and the fixture folder); `a_class_too_big_becomes_its_methods`; `blocks_put_together_give_the_file`; `no_cut_inside_a_character`; `ten_thousand_nested_brackets_do_not_overflow`; `broken_code_still_splits`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): split code along its syntax tree`

---

### Task 5: Sentences, entities and noun phrases

**Files:**
- Create: `rust/cymatix-core/src/tagger/rules.rs`, `rust/cymatix-core/src/tagger/words.json`, `scripts/parity/tagger_vectors.py`
- Test: `rust/cymatix-core/tests/tagger.rs`, `tests/test_parity_tagger_words.py`

**Interfaces:**
- Produces:

```rust
pub struct Sentence<'t> { pub text: &'t str, pub start: usize }                          // byte positions
pub struct Entity<'t> { pub text: String, pub label: &'t str, pub start: usize, pub end: usize }   // operators bring their own labels
pub struct Phrase<'t> { pub text: &'t str, pub root: &'t str }
pub struct Reading<'t> { pub sentences: Vec<Sentence<'t>>, pub entities: Vec<Entity<'t>>, pub phrases: Vec<Phrase<'t>> }
pub struct Rules;                                    // built once: the known names
impl Rules { pub fn new(extra: &ExtraWords) -> Rules; pub fn read<'t>(&'t self, text: &'t str) -> Reading<'t>; }
pub struct ExtraWords { pub entities: Vec<(String, String)>, pub terms: Vec<String> }   // (label, name)
impl ExtraWords { pub fn from_env(env: Env<'_>) -> ExtraWords; }   // CYMATIX_TAGGER_EXTRA_ENTITIES, _TERMS
```

`words.json` is written by `tagger_vectors.py` from the Python sets, sorted, with a Python test that it is current (as `prompts.json` is). Lists kept in two places by hand would drift.

- [ ] **Step 1: Write the vectors and the failing tests:** `sentences_match`, `entities_match`, `phrases_match` over the fixture folder and edge wording: abbreviations before a full stop, single letters, quotes after a full stop, a sentence starting with a digit, "Bank of America", a run of more than six capitals, a lone capital at the start of a sentence, a known name inside a longer one, empty text; plus `word_lists_are_current` and `extra_words_are_read`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): read sentences, names and phrases by rules`

---

### Task 6: The tagger

**Files:**
- Create: `rust/cymatix-core/src/tagger/mod.rs`, `rust/cymatix-core/src/provenance.rs`, `rust/cymatix-core/src/provenance.json` (Python's tables, exported like `words.json`)
- Modify: `rust/cymatix-core/src/upsert.rs` (`NewDocument` gets what is missing)
- Test: `rust/cymatix-core/tests/tagger.rs`

**Interfaces:**
- Consumes: `Rules::read`, `Chunk`, `upsert::filename_stem`.
- Produces:

```rust
pub struct Origin<'a> { pub content_type: &'a str, pub source: Option<&'a str>, pub metadata: Option<&'a Map<String, Value>>, pub total: usize }
pub struct Tagger;                                   // Send + Sync
impl Tagger {
    pub fn new(config: &Config, env: Env<'_>) -> Tagger;
    /// `_tag_pass` for one block. Err: the metadata's tags are no list, which Python refuses too.
    pub fn document(&self, chunk: &Chunk, origin: &Origin, now: f64) -> Result<NewDocument, String>;
}
```

Order matters and is `_tag_pass`'s: tag, sequence index, metadata, metadata hints, the caller's own tags, source path, provenance. Caps: 10 topics, 15 entities, 15 facts, 30 phrases, 200 characters for intent and summary.

- [ ] **Step 1: Write the vectors and the failing tests:** `documents_match_python` (every field, over the fixture folder, as text and as code, with and without a path); `intent_classes_match`; `callers_tags_come_first`; `support_spans_match`; `source_kinds_match`; `type_names_are_no_facts`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): tag documents by rules`

---

### Task 7: Creating and upgrading a store

**Files:**
- Create: `rust/cymatix-core/src/schema.rs`
- Modify: `rust/cymatix-core/src/writer.rs` (`missing` becomes a call to `schema`)
- Test: `rust/cymatix-core/tests/schema.rs`

**Interfaces:**
- Produces: `pub fn prepare(conn: &mut Connection, options: Options, now: f64) -> Result<Prepared, StoreError>` with `enum Prepared { Created, Upgraded(Vec<String>), Current }`; `Options { lean, wait }` from `CYMATIX_LEAN_INDEXES` and `CYMATIX_INIT_DB_LOCK_WAIT_S`.

The tables are not written twice: `scripts/parity/schema_vectors.py` exports them from Python to `schema.json`, and a test keeps that file current. It runs when the writer opens, in one transaction, and waits for another program's lock as long as Python does (one hour). `serve` creates a missing store, as Python does; `serve --read-only` never does. Python also looks for damaged rows at every start, which reads the whole store; Rust does not, because it stores a document completely or not at all.

- [ ] **Step 1: Write the failing tests:** `a_new_store_has_pythons_schema` (every `sqlite_master` row, normalised for white space); `python_opens_a_store_rust_made` and writes to it (run by `ingest_check.py`); `a_0_14_store_is_upgraded` (fixture made by the v0.14.0 tag); `an_older_store_is_refused_and_unchanged`; `two_programs_opening_a_new_store_at_once_both_succeed`; `a_current_store_is_not_written_to`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): create and upgrade stores`

---

### Task 8: Ingesting one document

**Files:**
- Create: `rust/cymatix-core/src/ingest.rs`, `rust/cymatix-core/src/ownership.rs`
- Modify: `rust/cymatix-core/src/upsert.rs` (shrinking a document to its pointer line)
- Test: `rust/cymatix-core/tests/ingest.rs`

**Interfaces:**
- Consumes: `split`, `Tagger::tag`, `apply_metadata`, `apply_provenance`, `Writer::write`, `upsert`, `registry::ensure_party`.
- Produces:

```rust
pub struct Item<'a> { pub text: &'a str, pub content_type: &'a str, pub metadata: Option<&'a Map<String, Value>> }
pub struct Owner { pub party: String, pub org: Option<String>, pub reads_unowned: bool }   // ownership.rs
pub struct Tagged;                                                         // no store needed to make one
pub fn prepare(item: &Item<'_>, tagger: &Tagger, now: f64) -> Result<Tagged, String>;
pub fn store(tx: &Transaction<'_>, tagged: Tagged, owner: Option<&Owner>, rules: &GateRules, config: &Config, now: f64)
    -> Result<Vec<String>, StoreError>;
```

A file of two or more blocks gets a parent document and one link from each block. As in Python, a failed parent is logged and the blocks stay.

- [ ] **Step 1: Write the failing tests:** `a_file_becomes_the_same_rows` (vectors); `a_file_of_two_blocks_gets_a_parent`; `an_error_in_the_third_block_stores_nothing`; `a_failed_parent_keeps_the_blocks`; `a_shrunk_document_is_still_found_by_its_words`; `ingesting_it_again_leaves_no_old_words`; and for ownership: `each_party_gets_its_own_copy`, `a_shared_text_stays_shared`, `an_archived_text_is_not_shared`, `a_partys_ingest_leaves_shared_tags_alone`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again,** and the phase 2 write check. Expected: PASS, and 0 differences.
- [ ] **Step 5: Commit** `feat(rust): ingest a document`

---

### Task 9: `cymatix-rs ingest`

**Files:**
- Create: `rust/cymatix/src/ingest.rs`, `rust/cymatix-core/src/bulk.rs`, `rust/cymatix-core/src/build_sidecars.rs`
- Modify: `rust/cymatix/src/main.rs`
- Test: `tests/test_rust_ingest_command.py` (the two commands side by side), `rust/cymatix-core/tests/bulk.rs`

**Interfaces:**
- Consumes: `prepare`, `store`.
- Produces:

```rust
pub struct Many { pub workers: usize, pub defer_indexes: bool }
pub struct Ingestor;                                                        // tagger, gate rules, settings, clock
impl Ingestor { pub fn prepare(&self, item: &Item) -> Result<Tagged, String>; pub fn store(&self, writer: &Writer, tagged: Tagged, owner: Option<Owner>) -> Result<Vec<String>, StoreError>; }
pub fn ingest_many<J: Send>(writer: &Writer, ingestor: &Ingestor, jobs: impl Iterator<Item = J>, prepare: impl Fn(J) -> Result<Tagged, String> + Sync, how: Many)
    -> Result<Vec<Result<Vec<String>, String>>, StoreError>;                // `prepare` also reads the file, on a worker thread
pub fn build_sidecars(writer: &Writer, store: &Path, config: &Config) -> SidecarReport;
```

Flags, default extensions, skipped folders, exit codes and the `--json` output are Python's. Worker threads split and tag; the writer stores in input order; at most `4 * workers` documents wait at once. Files are sorted as Python sorts paths, which on Windows ignores case. Indexes are dropped from 50 files on.

- [ ] **Step 1: Write the failing tests:** `the_store_is_the_same_with_1_and_8_workers`; `an_unreadable_file_is_reported_and_the_rest_go_on` (exit code 1); `skipped_folders_are_not_entered`; `json_output_matches_pythons`; `dropped_indexes_return_after_an_error` and after a kill, at the next start; `a_reader_answers_during_a_big_ingest`; `okf_is_refused_by_name`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again,** then `ingest_check.py` on the fixture folder. Expected: PASS, and 0 differences.
- [ ] **Step 5: Commit** `feat(rust): the ingest command`

---

### Task 10: Ingest over HTTP and MCP, and index refresh

**Files:**
- Create: `rust/cymatix-server/src/routes/ingest.rs`
- Modify: `rust/cymatix-core/src/build_sidecars.rs`, `rust/cymatix-server/src/mcp/`, `tests/parity/sequence.jsonl`
- Test: `rust/cymatix-server/tests/ingest.rs`

**Interfaces:**
- Consumes: `prepare`, `store`, `registry::{ensure_party, attribute}`.
- Produces: `POST /ingest` and the MCP tool `cymatix_ingest`; `Engine::ingest(&self, fields: &Fields) -> Result<Value, NotIngested>`; `filing.rs` (who a document is filed under); `pub struct Refresher` with `fn tick(&mut self, writer: &Writer, store: &Path, config: &Config, now: f64) -> Option<SidecarReport>`.

Splitting and tagging run on a blocking thread, so a large document does not hold up questions. The branches of `/ingest` for signed-in callers and plugins wait for phase 4: startup already refuses those settings. Refresh rules are Python's: rebuild after `sidecar_refresh_quiet_s` without writes, both files together, never on a read-only store.

- [ ] **Step 1: Write the failing tests:** each 400, 409 and 422 of Python's route with its message; `an_ingest_belongs_to_its_party`; `who_ingested_is_recorded`; `an_identity_without_a_party_stores_nothing`; `a_question_is_answered_while_a_large_document_is_tagged`; `indexes_are_rebuilt_after_the_quiet_time`; `steady_writes_cannot_postpone_the_text_index_forever`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement,** and add ingests, for no party and for two, to the write sequence.
- [ ] **Step 4: Run again,** and the write check. Expected: PASS, and 0 differences.
- [ ] **Step 5: Commit** `feat(rust): ingest over HTTP and MCP`

---

### Task 11: Folder sync

**Files:**
- Create: `rust/cymatix-core/src/sync.rs`, `rust/cymatix-server/src/routes/sync.rs`
- Modify: `rust/cymatix-core/src/config.rs` (keep `[sync]`), `rust/cymatix-core/src/upkeep.rs` (tombstones)
- Test: `rust/cymatix-core/tests/sync.rs`, `tests/test_parity_sync.py`

**Interfaces:**
- Consumes: `prepare`, `store`, `decode(.., Newlines::Keep)`.
- Produces: `Engine::sync_folders(&self, allow_mass_delete: bool) -> Result<Option<PassReport>, StoreError>`, `GET /sync/status`, `POST /sync/rescan`, `POST /admin/genes/tombstone`, `pub fn tombstone(tx: &Transaction<'_>, ids: &[String]) -> Result<Vec<String>, StoreError>`.

The lease in `sync_lock` is shared with Python, so a store synced by a Python server is left alone.

- [ ] **Step 1: Write the failing tests:** `an_unchanged_file_is_not_read`; `a_changed_file_drops_its_old_blocks`; `a_deleted_files_blocks_are_hidden`; `text_shared_by_two_files_survives_one_deletion`; `a_missing_root_touches_nothing`; `a_mass_delete_stops_until_confirmed`; `the_file_limit_carries_over_to_the_next_pass`; `another_holders_lease_is_respected`; and in Python, one script of edits, renames and deletions run against both engines, comparing the stores after every pass.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): folder sync`

---

### Task 12: Upkeep and swapping the store

**Files:**
- Create: `rust/cymatix-core/src/upkeep.rs`, `rust/cymatix-server/src/routes/admin.rs`
- Modify: `rust/cymatix-server/src/mcp/`
- Test: `rust/cymatix-server/tests/admin.rs`

**Interfaces:**
- Produces: `POST /admin/{refresh,vacuum,compact,checkpoint,kv-backfill,swap-db}`, the MCP tool `cymatix_swap_db`, `Engine::with_store(&self, store: &Path, access: Access) -> Result<Engine, StoreError>`, which the server puts in the place of its engine; `Access::Frozen`; `store_settings.rs` for `<store>.cymatix.json`, which phase 2 had missed.

`/admin/compact-pki` and the `ribosome` endpoints are not ported: they serve tables and features the design drops.

- [ ] **Step 1: Write the failing tests:** `each_answer_has_pythons_fields`; `vacuum_shrinks_the_file_and_keeps_every_row`; `compact_dry_run_changes_nothing`; `swap_respects_the_allowed_folders` (and does not reveal whether a denied path exists); `questions_during_a_swap_are_answered_from_one_store_or_the_other`; `a_failed_swap_keeps_the_old_store`; `a_frozen_store_stays_read_only`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(rust): store upkeep`

---

### Task 13: Two servers opening one store at the same moment

On 2026-12-24 one of two `serve --read-only` processes, started together on the same store on Windows, stopped with `store query failed: disk I/O error`. The cause is not known. It is independent of the other tasks and can be done first.

**Files:**
- Modify: `rust/cymatix-core/src/store.rs`
- Test: `rust/cymatix/tests/open_together.rs`

- [ ] **Step 1: Write the failing test:** `eight_servers_open_one_store_together`, 25 rounds, on a store whose `-wal` and `-shm` files are left from an earlier writer, and on one without them. Each server must answer `/health`.
- [ ] **Step 2: Run it.** Expected: FAIL with the error above. If it passes, note the attempts here and stop: do not add a retry for an error nobody can produce.
  **Outcome on 2026-12-24:** it passes, so steps 3 and 4 fall away and there is no retry. On Windows 11, none of about 18,000 starts failed: eight servers together (2,400), eight that start and are killed at random, with and without another program writing (6,247), and pairs started the moment the pair before is killed, with and without 40 MB of log (9,640). The other program got `SQLITE_IOERR_TRUNCATE` once, so Windows can refuse to shorten a file that an ending process still has mapped; that this is the cause here is a guess. The error now names SQLite's exact code.
- [ ] **Step 3: Find the cause** (superpowers:systematic-debugging) with SQLite's extended error code, and fix that. A bounded retry is acceptable only for a code that SQLite documents as temporary.
- [ ] **Step 4: Run again,** also on Linux. Expected: PASS.
- [ ] **Step 5: Commit** `fix(rust): servers can open one store at the same time`

---

### Task 14: Prove it, and write it down

**Files:**
- Modify: `rust/ACCEPTED_DIFFERENCES.md`, `docs/benchmarks/BASELINES.md`, `wiki/`, `CHANGELOG.md`, `.github/workflows/ci.yml`

- [ ] **Step 1: Same stores.** `ingest_check.py` on the six release corpora (about 165,000 documents) and the LongMemEval-S chats (about 74,000 as blocks). Expected: 0 differences against the Python stores of task 1.
- [ ] **Step 2: Code.** The same on this repository and on `F:/Projects/cymatix-website`, which the corpora above do not cover. Expected: 0 differences outside the approved list.
- [ ] **Step 3: Board.** Ask the 8,409 questions of the six corpora on the Rust-built stores. Expected: identical answers to the Python-built ones.
- [ ] **Step 4: The 947k bed.** Build it once with Rust, then ask its 470 questions. A Python build of the fixed tagger for comparison takes hours; ask Max before starting it.
- [ ] **Step 5: Speed.** Both engines, same corpora, same worker count, same session, nothing else running: documents per second, peak memory, time to rebuild the indexes. Expected: Rust is not slower. Python reached 124 to 301 documents per second on 2026-12-24 with other work running. No speedup is promised until it is measured.
- [ ] **Step 6: CI** builds the fixture folder with both engines on Windows, Linux and macOS and compares.
- [ ] **Step 7: Docs.** `ACCEPTED_DIFFERENCES.md`, the `BASELINES.md` row, the wiki pages that say Rust cannot ingest, and the changelog.
- [ ] **Step 8: Commit** `docs: Rust ingest matches Python`

---

**Outcome on 2026-12-24:** 0 differences, row `2026-12-24-rust-ingest`. Step 3 first found 79 changed answers. The cause was the text index, which came out differently at every build, in Python too; #692 fixed that in both engines. Left out: the time to rebuild the indexes was measured only for the text index, and the Python build of the 947k bed was not run.

---

## After this phase

Phase 4 (launcher, plugins, install, update, uninstall) needs its own plan. The first changes that no longer have to match Python can start here, in Rust only: how chats are split, and what a packet delivers of a block.
