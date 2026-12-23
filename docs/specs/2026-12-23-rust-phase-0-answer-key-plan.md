# Rust phase 0: answer key. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Python engine produce repeatable, stage-by-stage answers that the Rust engine can be checked against.

**Architecture:** Python gets a test clock, a reproducible math mode and a stage dump, all off by default. A small committed fixture store plus recorded dumps ("goldens") checks every PR. A board runner asks a running server the 7,039 release questions over HTTP and records or compares the answers, so it works on either engine.

**Tech Stack:** Python 3.11+, pytest, SQLite, FastAPI, Rust stable, GitHub Actions.

**Spec:** [2026-12-23-rust-rewrite-design.md](2026-12-23-rust-rewrite-design.md), sections 6 and 9.

## Global Constraints

- Shipped behaviour does not change. With none of the new environment variables set, every response is what it was.
- New environment variables, read at call time: `CYMATIX_TEST_NOW` (Unix seconds, float), `CYMATIX_MATH` (`loops`; unset = exactly what runs today), `CYMATIX_STAGE_DUMP` (`1` allows dumps).
- The dump is only served when `CYMATIX_STAGE_DUMP=1` **and** the request has `"stage_dump": true`. It contains document text and scores, so it must never appear otherwise.
- Goldens are recorded with `CYMATIX_TEST_NOW=1798000000`, `CYMATIX_MATH=loops`, `CYMATIX_PARTY_ID=parity-caller`, `PYTHONHASHSEED=0`, `CYMATIX_DISABLE_LEARN=1`. The party is fixed because an anonymous caller otherwise acts as the machine's host name.
- Score comparison: relative difference up to `1e-9`. Ids, order, counts and text: identical.
- Branch from `origin/beta`; PR to `beta`. No `Co-Authored-By: Claude` lines.
- No subprocess without `creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)`; every HTTP call has a finite timeout; no bare `except:`.
- A new environment variable is documented in the wiki in the same PR (see the `wiki-sync` skill).
- Never run the board against the live lane on 11437 or against `F:/tmp/v014-board-2026-12-09/beds` itself.

## Review Focus

- **A dump leaking to a normal caller.** Without the environment variable, `"stage_dump": true` is ignored and the response is unchanged. (Task 4)
- **The dump changing the answer.** Asking for a dump turns off the "compact" fast path. The answer must match the one without a dump. (Task 3)
- **Time that only looks frozen.** Compaction, the count cache and the authority window all read the clock; a missed one gives different answers an hour later. (Task 1)
- **A comparison that passes on nothing.** Empty files, missing questions or an all-error run must fail. (Tasks 6 and 7)
- **A source file that exists on one machine only.** Freshness checks the file on disk, so fixture sources must not exist anywhere. (Task 5)

---

### Task 1: One clock for the query path

**Files:**
- Create: `cymatix_context/clock.py`
- Modify: `cymatix_context/context_manager.py` (`_last_compact` set at 1384, `_now_ts` at 3605, `_maybe_compact` at 4351)
- Modify: `cymatix_context/knowledge_store.py` (1463, 2293, 5269, 5889)
- Modify: `cymatix_context/server/routes_context.py` (`t0` at 255, 787, 920, 982)
- Modify: `cymatix_context/server/helpers.py` (`now_ts` in `_compute_know_or_miss_block`)
- Modify: `cymatix_context/context_packet.py:590`, `scoring/know_calibration.py:197`, `identity/session_delivery.py:113`
- Test: `tests/test_clock.py`

**Interfaces:**
- Produces: `cymatix_context.clock.now() -> float`. Returns `float(os.environ["CYMATIX_TEST_NOW"])` when set and parseable, else `time.time()`.

Elapsed-time code (`latency_ms`, stage timers, `monotonic`) keeps real time. In the routes, that means a second variable: `t0 = clock.now()` for logic and `_t_wall = time.time()` for latency.

- [ ] **Step 1: Write the failing tests**

```python
def test_now_uses_real_time_by_default(monkeypatch):
    monkeypatch.delenv("CYMATIX_TEST_NOW", raising=False)
    assert abs(clock.now() - time.time()) < 5

def test_now_is_frozen_by_env(monkeypatch):
    monkeypatch.setenv("CYMATIX_TEST_NOW", "1798000000")
    assert clock.now() == 1798000000.0

def test_bad_value_falls_back_to_real_time(monkeypatch):
    monkeypatch.setenv("CYMATIX_TEST_NOW", "tomorrow")
    assert abs(clock.now() - time.time()) < 5

def test_query_path_has_no_direct_clock_reads():
    # allowed: names ending in _wall, and the listed telemetry lines
    assert unexpected_clock_reads() == []

def test_latency_is_real_when_frozen(client, monkeypatch):
    monkeypatch.setenv("CYMATIX_TEST_NOW", "1798000000")
    body = client.post("/context", json={"query": "cache eviction", "clean": True}).json()[0]
    assert 0 <= body["agent"]["latency_ms"] < 60_000
```

`unexpected_clock_reads()` lives in the test file. It greps the files listed above for `time.time()` and returns lines that are neither assigned to a `*_wall` name nor in an explicit allowlist of the telemetry lines (`context_manager.py` ring `"ts"` entries, `rebuild_fts` timing).

- [ ] **Step 2: Run** `python -m pytest tests/test_clock.py -v`. Expected: FAIL, no module `cymatix_context.clock`.
- [ ] **Step 3: Implement** `clock.now()` and switch the listed call sites.
- [ ] **Step 4: Run** `python -m pytest tests/test_clock.py tests/test_freshness_gate.py tests/test_know_miss_block.py tests/test_session_delivery.py -v`. Expected: PASS. If a listed test file has another name, find it with `ls tests | grep -i <topic>`.
- [ ] **Step 5: Commit** `test: read one clock on the query path`

---

### Task 2: Reproducible math and ordering

The spectrum code has two versions that do **not** compute the same thing. With numpy, each peak covers all 256 bins. Without it, the peak is cut off at 4 standard deviations, which changes scores by far more than `1e-9`. Every published benchmark ran with numpy, so numpy's formula is the answer key. But numpy's dot product also varies in the last digits between CPUs. So this task adds a third version: numpy's formula, written as plain loops, which Rust can reproduce.

Do not use `sum()` in it. From Python 3.12, `sum()` of floats corrects rounding errors as it goes, and 3.11 does not. Add up with `+=`.

**Files:**
- Modify: `cymatix_context/scoring/cymatics.py` (`_HAS_NUMPY` checks in `build_spectrum`, `resonance_score`, `flux_score*`, `build_weight_vector`)
- Modify: `cymatix_context/context_manager.py:3239` (order of session-context terms)
- Test: `tests/test_reproducible_math.py`

**Interfaces:**
- Produces: `cymatics.math_backend() -> str`: `"loops"` when `CYMATIX_MATH=loops`, else `"numpy"` or `"python"` as today. Resolved at call time. The cached spectra (`_cached_doc_spectrum`) include the backend in their key.

- [ ] **Step 1: Write the failing tests**

```python
def test_env_selects_loops(monkeypatch):
    monkeypatch.setenv("CYMATIX_MATH", "loops")
    assert cymatics.math_backend() == "loops"

def test_unset_keeps_todays_backend(monkeypatch):
    monkeypatch.delenv("CYMATIX_MATH", raising=False)
    assert cymatics.math_backend() == cymatics.MATH_BACKEND

def test_loops_agree_with_numpy(monkeypatch):
    # 200 seeded random term lists; flux scores from "loops" and "numpy"
    assert max_relative_difference(monkeypatch) <= 1e-9

def test_switching_backend_does_not_reuse_cached_spectrum(monkeypatch):
    cymatics.clear_spectrum_cache()
    for backend in ("loops", None):
        set_or_clear(monkeypatch, "CYMATIX_MATH", backend)
        cymatics.cached_doc_spectrum(DOC)
    assert cymatics._cached_doc_spectrum.cache_info().currsize == 2

def test_session_context_terms_are_sorted(manager):
    _, _, entities = manager._prepare_query_signals(
        "deploy", session_context={"active_files": ["src/zeta/alpha.py", "docs/beta.md"]})
    added = [t for t in entities if t != "deploy"]
    assert added[-len(set(added)):] == sorted(added[-len(set(added)):])
```

- [ ] **Step 2: Run** `python -m pytest tests/test_reproducible_math.py -v`. Expected: FAIL, no `math_backend`.
- [ ] **Step 3: Implement.** Branch on `math_backend()` where the code checks `_HAS_NUMPY`; leave the numpy and plain-Python branches as they are. At `context_manager.py:3239` iterate `sorted(implicit)`; today that is a set, so its order follows the hash seed.
- [ ] **Step 4: Run** `python -m pytest tests/test_reproducible_math.py tests/test_cymatics.py tests/test_cymatics_flux.py tests/test_cymatics_kernel_cache.py tests/test_blend_mode.py -v`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: add a reproducible math mode for engine comparison`

---

### Task 3: The stage dump

**Files:**
- Create: `cymatix_context/retrieval/stage_dump.py`
- Modify: `cymatix_context/knowledge_store.py` (`_compact_tiers_possible`, `query_docs`)
- Modify: `cymatix_context/context_manager.py` (`_build_context_impl`, `_assemble`)
- Modify: `cymatix_context/context_packet.py` (`build_context_packet`)
- Test: `tests/test_stage_dump.py`

**Interfaces:**
- Produces:

```python
class StageDump:
    def put(self, stage: str, value: Any) -> None: ...
    def as_dict(self) -> dict: ...          # {"version": 1, "stages": {name: value}, "order": [name, ...]}

@contextmanager
def dump_stages() -> Iterator[StageDump]: ...
def current_dump() -> StageDump | None: ...  # contextvar; carried to pool threads
```

A separate module, not `StageCapture`: that class keeps counts and gold ids only, by design, and the release runner depends on its shape. (This departs from the wording in section 6 of the spec. Same idea, different class.)

Stages, in order. `pairs` means `[[gene_id, score], ...]` in the engine's own order.

| Stage | Value |
|---|---|
| `classify` | `{"cls", "cap", "decoder"}` |
| `signals` | `{"domains", "entities"}` after extraction |
| `query_terms` | terms after synonym expansion |
| `fts_terms`, `title_terms` | lists |
| `tier.filename_anchor`, `tier.tag_exact`, `tier.tag_prefix`, `tier.fts5`, `tier.lex_anchor`, `tier.harmonic` | pairs sorted by `(-score, gene_id)`, as the Fuser ranks them |
| `add.authority`, `add.party_attr`, `add.access_rate` | pairs sorted by gene_id, from `rerank_by_class` |
| `shortlist` | gene ids, sorted, or `null` when not applied |
| `fused`, `combined` | pairs sorted by `(-score, gene_id)` |
| `ranked` | gene ids, final order (`last_ranked_ids`) |
| `retrieved` | gene ids returned by `query_docs` |
| `refined` | pairs in candidate order after the refiners |
| `budget` | `{"tier", "abstain", "gene_ids"}` after the budget and class caps |
| `spliced` | `[[gene_id, sha256 of text, characters], ...]` |
| `packet` | `{"text_sha256", "chars", "gene_ids", "est_tokens"}` |
| `know` | the know or miss block |
| `items` | `/context/packet` only: `[[gene_id, status, relevance_score, live_truth_score], ...]` |

A stage that never ran is absent, not empty.

- [ ] **Step 1: Write the failing tests**

```python
QUERIES = ["cache eviction policy", "how does the splice step work", "zzzz-no-match", "port"]

@pytest.mark.parametrize("q", QUERIES)
def test_dump_does_not_change_the_answer(manager, q):
    plain = manager.build_context(q, read_only=True, ignore_delivered=True)
    with dump_stages():
        dumped = manager.build_context(q, read_only=True, ignore_delivered=True)
    assert dumped.expressed_context == plain.expressed_context
    assert dumped.expressed_gene_ids == plain.expressed_gene_ids

def test_normal_query_records_every_core_stage(manager):
    d = run_dumped(manager, "cache eviction policy")
    assert {"classify", "signals", "query_terms", "fts_terms", "tier.tag_exact", "tier.fts5",
            "fused", "combined", "ranked", "retrieved", "refined", "budget",
            "spliced", "packet"} <= set(d["stages"])

def test_ranked_matches_store_publication(manager):
    d = run_dumped(manager, "cache eviction policy")
    assert d["stages"]["ranked"] == manager.genome.last_ranked_ids

def test_packet_hash_is_of_delivered_text(manager):
    window, d = run_dumped_with_window(manager, "cache eviction policy")
    assert d["stages"]["packet"]["text_sha256"] == sha256(window.expressed_context)

def test_no_dump_outside_the_context():
    assert current_dump() is None

def test_large_store_dump_matches_compact_answer(big_store_manager):
    # store big enough that the plain query uses compact mode (2 * pool > 32766)
    plain, dumped = run_plain_and_dumped(big_store_manager, "sharedtag")
    assert dumped.expressed_context == plain.expressed_context
```

Reuse the store fixtures the existing pipeline tests use; build `big_store_manager` with 20,000 one-line documents sharing one tag, marked `slow`, skipped when the native extension is missing.

- [ ] **Step 2: Run** `python -m pytest tests/test_stage_dump.py -v`. Expected: FAIL on import.
- [ ] **Step 3: Implement.** `_compact_tiers_possible` returns `False` when `current_dump()` is not `None`. Every recording site is `if (d := current_dump()) is not None: d.put(...)`.
- [ ] **Step 4: Run** `python -m pytest tests/test_stage_dump.py tests/test_context_manager_classifier.py tests/test_fusion_rrf.py -v`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: record every retrieval stage for engine comparison`

---

### Task 4: Serve the dump over HTTP

**Files:**
- Modify: `cymatix_context/server/routes_context.py` (`context_endpoint`, `context_packet_endpoint`)
- Modify: `wiki/Configuration.md`, `CHANGELOG.md`
- Test: `tests/test_stage_dump_http.py`

**Interfaces:**
- Consumes: `dump_stages()` from Task 3.
- Produces: with the environment variable and the request flag, `/context` returns `[{..., "stage_dump": {...}}]` and `/context/packet` returns `{..., "stage_dump": {...}}`.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("path", ["/context", "/context/packet"])
def test_flag_alone_returns_no_dump(client, monkeypatch, path):
    monkeypatch.delenv("CYMATIX_STAGE_DUMP", raising=False)
    body = first(client.post(path, json={"query": "cache", "clean": True, "stage_dump": True}).json())
    assert "stage_dump" not in body

@pytest.mark.parametrize("path", ["/context", "/context/packet"])
def test_env_and_flag_return_dump(client, monkeypatch, path):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    body = first(client.post(path, json={"query": "cache", "clean": True, "stage_dump": True}).json())
    assert body["stage_dump"]["version"] == 1
    assert "ranked" in body["stage_dump"]["stages"]

def test_env_alone_returns_no_dump(client, monkeypatch):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    body = first(client.post("/context", json={"query": "cache", "clean": True}).json())
    assert "stage_dump" not in body

def test_authenticated_server_refuses_dump(secured_client, monkeypatch):
    # secured_client: server.require_auth is on and the caller is signed in
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    body = first(secured_client.post("/context", json={"query": "cache", "stage_dump": True}).json())
    assert "stage_dump" not in body
```

- [ ] **Step 2: Run** `python -m pytest tests/test_stage_dump_http.py -v`. Expected: `test_env_and_flag_return_dump` FAILS, the others pass.
- [ ] **Step 3: Implement**, refusing when `config.server.require_auth` is set. Document all three new environment variables in the wiki as test-only.
- [ ] **Step 4: Run** `python -m pytest tests/test_stage_dump_http.py tests/test_wiki_config_defaults_sync.py -v` and `python scripts/wiki_drift.py`. Expected: PASS; no drift listed for these names.
- [ ] **Step 5: Commit** `feat(server): serve stage dumps when explicitly enabled`

---

### Task 5: The fixture store

**Files:**
- Create: `scripts/parity/build_fixture.py`
- Create: `tests/parity/store.db`, `tests/parity/store-parties.db`, `tests/parity/queries.jsonl`
- Test: `tests/test_parity_fixture.py`

**Interfaces:**
- Produces: `build(out_dir: Path) -> None`. `queries.jsonl` lines are `{"id": "q001", "store": "store", "endpoint": "/context", "body": {...}}`; `store` is `store` or `store-parties`. Bodies always include `"clean": true, "ignore_delivered": true, "stage_dump": true`.

There are two stores on purpose. One document owned by another party turns on the party filter for the whole store, and that switches off the fast tag path and its sidecar. `store.db` therefore has no attributed documents, and `store-parties.db` (about 40 documents) covers the party rules.

`store.db` has about 300 documents, all written as literals or by a seeded generator in the script. Every source path starts with `/parity-fixture/`, which exists on no machine. Both are under 2 MB and are committed, because the Rust checks must outlive the Python builder.

Required content, each with at least one query that hits it:

| Content | Why |
|---|---|
| Source paths and text with `ß`, `İ`, `ﬁ`, Arabic digits, emoji, combining accents | case mapping; characters against bytes |
| Rows whose `promoter` or `epigenetics` JSON has escapes, odd spacing, `NULL`, or is corrupt | kernels say "undecided"; the row reader falls back |
| Five groups of documents with identical scores | tie order |
| Documents with cold and superseded state | lifecycle filter, freshness |
| `co_activated_with` chains and `harmonic_links` rows | the random walk in `harmonic_bin_boost` |
| `store-parties.db`: two parties' documents, `parity-caller`'s own, and unattributed ones | party filter and bonus |
| Documents above and below the splice target; one empty; one 200,000-character line | trimming and token budget |
| Text containing `<cymatix:no_match/>`, `<GENE>` and `[gene=` | neutralising forged tags |
| `created_at` values inside and outside the authority window around `1798000000` | clock |
| Document text in Python, Rust, TypeScript and Markdown | realistic queries |

About 120 queries: every classifier class; no match; one word; only stop words; a 30-line query with a title line; 2,000 terms; each `caller_model_class`; each `decoder_mode`; `party_id` set and unset; `max_genes` 1, 8 and 32 on `/context/packet`; `response_mode: "packet"`; `verbose`; and each invalid input the routes answer with 400.

- [ ] **Step 1: Write the failing tests**

```python
def test_committed_store_matches_the_builder(tmp_path):
    build(tmp_path)
    assert logical_dump(tmp_path / "store.db") == logical_dump(PARITY / "store.db")

def test_no_source_exists_on_disk():
    assert [s for s in sources(PARITY / "store.db") if s and os.path.exists(s)] == []

def test_every_required_content_kind_is_hit():
    assert REQUIRED_KINDS <= kinds_hit_by_queries()

def test_queries_have_unique_ids_and_flags(): ...
def test_main_store_uses_the_fast_tag_path(tmp_path):
    # with sidecars built on a copy, a plain query reads the tag index
    assert query_once(tmp_path).genome._tagidx_used == 1

def test_stores_are_small():
    assert all(p.stat().st_size < 2_000_000 for p in PARITY.glob("*.db"))
```

`logical_dump` compares rows of every table, ordered by primary key, not file bytes.

- [ ] **Step 2: Run** `python -m pytest tests/test_parity_fixture.py -v`. Expected: FAIL, no builder.
- [ ] **Step 3: Implement** the builder; run it with `CYMATIX_TEST_NOW=1798000000` into `tests/parity/`.
- [ ] **Step 4: Run** the tests again. Expected: PASS.
- [ ] **Step 5: Commit** `test: add the engine comparison fixture store`

---

### Task 6: Record and compare goldens

**Files:**
- Create: `scripts/parity/client.py`, `scripts/parity/goldens.py`
- Create: `tests/parity/goldens-fts.jsonl.gz`, `tests/parity/goldens-tantivy.jsonl.gz`
- Test: `tests/test_parity_goldens.py`

**Interfaces:**
- Produces:

```python
# client.py
def start_python_server(store: Path, port: int, env: dict[str, str]) -> Server   # .url, .stop()
def ask(url: str, query: dict, timeout: float = 60.0) -> dict                    # {"id", "status", "body"}

# goldens.py
def normalise(answer: dict) -> dict
def compare(expected: list[dict], actual: list[dict]) -> list[Difference]
@dataclass
class Difference: id: str; stage: str; path: str; expected: Any; actual: Any
```

Command line: `python scripts/parity/goldens.py record|check --url URL --store store|store-parties --mode fts|tantivy [--config FILE]`. `check` exits 0 only when there are no differences **and** every golden question was answered. It prints the first differing stage per question.

`normalise` removes only: `packet_id`, `latency_ms`, `calibration_age_days`, `plr_confidence`, `pipeline_request_id`. `calibration_age_days` stays if the frozen clock makes it stable; check that first.

The two modes cover both search paths: `fts` has no sidecar and uses SQLite; `tantivy` builds the BM25 and tag sidecars first, on a temporary copy. Each mode answers every query, on whichever store the query names, so the checker starts one server per store.

- [ ] **Step 1: Write the failing tests**

```python
def test_identical_answers_have_no_differences(): ...
def test_reports_the_first_differing_stage():
    # tier.fts5 and packet both differ
    assert compare([a], [b])[0].stage == "tier.fts5"

def test_score_within_tolerance_passes():
    # 0.1 vs 0.1 * (1 + 5e-10)
    assert compare([a], [b]) == []

def test_score_outside_tolerance_fails(): ...       # 1 + 5e-9
def test_swapped_order_fails_even_with_equal_scores(): ...
def test_missing_question_fails(): ...
def test_empty_actual_fails(): ...
def test_error_status_must_match(): ...             # 400 expected, 200 returned

@pytest.mark.parametrize("mode", ["fts", "tantivy"])
def test_python_matches_its_own_goldens(mode, tmp_path):
    assert check_against_python(mode, tmp_path) == []
```

- [ ] **Step 2: Run** `python -m pytest tests/test_parity_goldens.py -v`. Expected: FAIL on import.
- [ ] **Step 3: Implement** both modules, then record both golden files.
- [ ] **Step 4: Run** the tests twice, then once with `PYTHONHASHSEED=1`. Expected: PASS all three times. A failure here is a hidden dependency in Python: find it, fix it in Python, record again, and note it in the commit message.
- [ ] **Step 5: Commit** `test: record the Python engine's answers as goldens`

---

### Task 7: The board runner

**Files:**
- Create: `scripts/parity/board.py`
- Modify: `benchmarks/README.md`
- Test: `tests/test_parity_board.py`

**Interfaces:**
- Consumes: `ask()`, `start_python_server()` from Task 6.
- Produces:

```
python scripts/parity/board.py run --url URL --bed NAME --questions FILE --gold FILE --out FILE
python scripts/parity/board.py compare --a DIR --b DIR --out FILE
```

One JSON line per question: `needle`, `final_rank_of_first_gold`, `delivered_gene_ids`, `delivered_chars`, `delivered_gold`, `text_sha256`, `wall_ms`, `status`. The rank comes from the dump's `ranked` stage. `run` is resumable: it skips needles already in the output and refuses an output file whose recorded bed, engine or commit differs. `compare` prints a per-bed table and exits 0 only when every bed matches on the first six fields and both sides have every question.

Each run writes `<out>.meta.json`: `/admin/config-dump`, the bed's size and sha256 of its first and last 64 MB, the commit, the environment variables, and the number of questions.

- [ ] **Step 1: Write the failing tests** (against a stub HTTP server)

```python
def test_records_text_hash_and_rank(stub): ...
def test_resume_skips_finished_questions(stub): ...
def test_resume_refuses_another_engine(stub): ...
def test_compare_flags_text_only_change(tmp_path):
    # same ids and length, different text_sha256
    assert compare_dirs(a, b).exit_code == 1

def test_compare_fails_when_a_side_is_short(tmp_path): ...
def test_run_with_zero_questions_fails(stub): ...
def test_server_error_is_recorded_not_skipped(stub): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_parity_board.py -v`. Expected: FAIL on import.
- [ ] **Step 3: Implement.** Question and gold files are the ones the release board uses: see the `BEDS` table in `F:/tmp/v0142-witness-2026-12-22/head/sweep.py`; they are committed under `benchmarks/dogfood/<bed>/`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(bench): add an engine-neutral board runner`

---

### Task 8: Rust workspace and CI

**Files:**
- Create: `rust/Cargo.toml`, `rust/cymatix-core/{Cargo.toml,src/lib.rs}`, `rust/cymatix-server/{Cargo.toml,src/lib.rs}`, `rust/cymatix/{Cargo.toml,src/main.rs}`, `rust/ACCEPTED_DIFFERENCES.md`
- Modify: `.github/workflows/ci.yml`, `.gitignore`

**Interfaces:**
- Produces: a workspace with members `cymatix-core`, `cymatix-server`, `cymatix`; the last builds a program named `cymatix-rs`. `cymatix-core` depends on `cymatix-native` by path, without the `python` feature. `cymatix-rs --version` prints `cymatix-rs <workspace version>`.
- `cymatix-core` turns on rusqlite's `bundled` feature on every platform. Cargo merges features, so `native/` gets the bundled SQLite too when it is built from this workspace, and its Python build is unaffected.

- [ ] **Step 1: Write the failing test** in `rust/cymatix/tests/version.rs`: run the built program with `--version`; expect exit 0 and output starting `cymatix-rs `.
- [ ] **Step 2: Run** `cargo test --manifest-path rust/Cargo.toml`. Expected: FAIL, no manifest.
- [ ] **Step 3: Implement** the workspace. Commit `rust/Cargo.lock`. `ACCEPTED_DIFFERENCES.md` starts with its rules (example, questions affected, Max's approval) and an empty table.
- [ ] **Step 4: Add two CI jobs.** `rust` on Linux, Windows and macOS: `cargo fmt --check`, `cargo clippy --locked -- -D warnings`, `cargo test --locked`. `parity-python` on Linux and Windows: install `./native`, then run `tests/test_parity_goldens.py` with `CYMATIX_REQUIRE_NATIVE=1`.
- [ ] **Step 5: Run** the three cargo commands locally. Expected: all pass.
- [ ] **Step 6: Commit** `build: start the Rust workspace`

---

### Task 9: Record the Python board

This is a long run. Follow the `preflight` skill first, and the rules for jobs over 15 minutes.

**Files:**
- Create: `F:/tmp/rust-parity-<date>/` (outside the repository)
- Modify: `docs/benchmarks/BASELINES.md`

- [ ] **Step 1: Check space.** The ten beds are about 31 GB and F: had 60 GB free on 2026-12-23. Stop and tell Max if fewer than 40 GB are free. Do not delete anything to make room.
- [ ] **Step 2: Copy** `F:/tmp/v014-board-2026-12-09/beds` to `F:/tmp/rust-parity-<date>/beds`. The Python server writes to its store, so the originals stay untouched. The Rust server opens the same copies read-only later, so one copy is enough.
- [ ] **Step 3: Run the board** on every bed with the golden settings from Global Constraints plus the release board's `BASE_ENV`, on a spare port.
- [ ] **Step 4: Check it against the v0.14.2 release receipts** (`F:/tmp/v0142-witness-2026-12-22/head/receipts`) on rank, delivered ids, delivered characters and delivered gold. Expected: identical on all 7,039 questions. The release ran in-process, with numpy and the real clock, so a difference points to one of those; find which one by switching them back one at a time, and record the finding. The Python board recorded here is the answer key either way.
- [ ] **Step 5: Run financebench a second time.** Expected: `compare` exits 0.
- [ ] **Step 6: Record** the row in `BASELINES.md` with commit, bed identities, environment and result, and commit `docs: record the Python answer key for the Rust engine`.

---

## Done when

- `parity-python` is green on Linux and Windows against the same committed goldens.
- The Python board is recorded for all ten beds, and its relation to the v0.14.2 receipts is explained.
- The full Python suite passes (`python -m pytest tests/ -m "not live"`), with and without the native extension.
