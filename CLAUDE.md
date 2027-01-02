# Cymatix Context

Local context retrieval and compression for LLMs and agents, over a SQLite
knowledge store. One program, `cymatix`, written in Rust; Python is only used by
checks, benchmarks and release scripts. Version: `rust/Cargo.toml` (released tags
are on `master`; `beta` may be ahead). The Python engine (up to 0.15.0) was removed;
its last tree is tagged `tombstone/python-engine`.

## Quick start

```bash
cd rust && cargo build -p cymatix -p cymatix-plugins --bins    # target/debug/cymatix

cymatix ingest path/to/docs --recursive     # in the folder that shall hold the store
cymatix query "what does the splice step do?"
cymatix status
cymatix serve                               # HTTP server, 127.0.0.1:11437
cymatix launcher                            # dashboard, 127.0.0.1:11438; runs the server
cymatix mcp serve                           # MCP over stdio; --http for loopback port 11441
cymatix mcp install --host claude-code      # connects a chat program
```

Every command: `wiki/CLI.md`. Every setting: `docs/config-reference.md`. MCP and the
Agent Skill: [`docs/clients/cymatix-context.md`](docs/clients/cymatix-context.md).

On a machine with stores or servers in use, run `cymatix uninstall` only with
`--dry-run`.

## How an answer is made

No language model and no encoder runs inside Cymatix.

1. **Classify** the question by rules: caps and decoder mode.
2. **Retrieve**: words (FTS5 or the Tantivy sidecar), tags, file names and links,
   fused by Reciprocal Rank Fusion.
3. **Rerank** by coverage of the question.
4. **Decide** how many documents, whether to abstain, and `know` or `miss`.
5. **Splice**: cut each document to the lines that matter.
6. **Assemble** within the token budget, with a line above each document. What a
   session already got is only named.
7. **Record**: the packet trace, what was delivered, and in the chat proxy the
   exchange itself.

The wiki page Pipeline has the details, and Agent-Contract what `know`, `miss`,
`stale_risk` and `refresh_targets` mean.

## Where things are

| Folder | What |
|---|---|
| `rust/cymatix-core` | The engine: store, ingest, retrieval, assembly, packet, sync, trace, settings (`src/config.rs`) |
| `rust/cymatix-server` | HTTP routes, chat proxy, access, telemetry, MCP tools (`src/mcp`) |
| `rust/cymatix-plugins` | Plugin protocol, signatures, catalog |
| `rust/cymatix` | The program: commands, launcher and dashboard, chat programs, update and uninstall |
| `rust/rerank-daemon` | A cross-encoder server of its own. Nothing here uses it now |
| `desktop/` | The desktop app (Electron) around the launcher |
| `android/`, `rust/mobile` | Experimental apps for a watch and a phone with the engine inside, and `cymatix-home`, which receives their summaries |
| `tests/parity/` | Questions with the recorded answers of the Python engine: [`ANSWER_KEY.md`](tests/parity/ANSWER_KEY.md) |
| `scripts/` | Checks (`parity/`), beds (`build_bed.py`), releases (`release.py`, `rust_release.py`), wiki |
| `benchmarks/` | Harnesses that ask a running server |
| `deploy/`, `skills/`, `.claude-plugin/` … | Service files, metrics stack, plugins for chat programs |

## Branches and sibling repos

- **`beta` is the default and integration branch.** Open PRs against `beta`. `master` holds released code only (`release/vX.Y.Z` and `hotfix/*` merge there). "Latest build" means `origin/beta`. See `CONTRIBUTING.md` and `docs/RELEASING.md`.
- **Receipts are not in this repo.** Benchmark receipt trees under `benchmarks/dogfood/receipts/` were untracked in `e034010` and live in **`mbachaud/cymatix-receipts`** (`mirror/` = exported tracked receipts, `untracked/` = receipts that were never committed here; rebuild its `index.json` with its `scripts/build_index.py`). A receipt path cited in a doc resolves there, or via `git show <old-sha>:<path>` here.
- **`mbachaud/cymatix-website`** serves cymatixcontext.com. Its `public/wiki/` is generated from this repo's `wiki/` by `scripts/build_wiki_site.py`. Edit the wiki here, never there.
- **`addiplus/cc-exchange`** is the shared Joe/Max bench exchange (run requests, replies, results). It lands on `main` via `bin/exchange-push.sh`; read its `CLAUDE.md` before writing.
- **Where things are:** `docs/README.md` maps the docs tree, `docs/benchmarks/INDEX.md` maps corpora, profiles, runners and judges, `benchmarks/README.md` maps the harnesses, and `docs/benchmarks/BASELINES.md` holds the current baselines. The `wiki/` pages are the user-facing reference and are kept current; dated docs under `docs/` are point-in-time records. A PR that changes a shipped default, config key, env var, CLI flag or endpoint updates the wiki in the same PR: `python scripts/wiki_drift.py` lists the pages to touch, `tests/test_wiki_config_defaults_sync.py` fails when `wiki/Configuration.md` disagrees with the shipped defaults, and the `wiki-sync` skill (`.claude/skills/wiki-sync/`) has the full procedure.

## Configuration

`cymatix.toml` in the working folder, or the file `CYMATIX_CONFIG` names. An
environment variable goes before the file. This table has the settings that matter
most with their defaults; reasons are in `wiki/Configuration.md`.
`tests/test_config_reference_sync.py` checks that every key named here exists.

| Section | Key settings |
|---------|-------------|
| `[server]` | host, port (11437), upstream, admin_token, require_auth (both needed for any address but loopback), swap_db_roots |
| `[genome]` | path (`genomes/main/genome.db`), synchronous, compact_interval, cover_index_autobuild (**true**: builds two indexes in the background on stores of 50k rows and more) |
| `[budget]` | expression_tokens (7000), max_genes_per_turn (12), min_delivered_docs (12), tier_seat_floor_enabled (true), splice_aggressiveness (0.3), decoder_mode, legibility_enabled, session_delivery_enabled, abstain_enabled, full_text_delivery (false), matching_parts (true; `/context` only) |
| `[retrieval]` | rrf_k (20), fts5_weight (12.0), tag_exact_weight (1.0), tag_prefix_weight (0.5), lex_anchor_weight (0.75), rerank_enabled (true), rerank_model (only `"coverage"`), rerank_combinator_by_class, packet_combinator (`"eps_band"`; `/context/packet` only), query_title_weight (3.0), query_title_min_terms (24), long_query_fts5_fallback (false), fiscal_year_terms (false), filing_search_enabled (false), learn_from_questions (false), tantivy_schema (`"v2"`) |
| `[ingestion]` | defer_indexes, build_sidecars_on_ingest, ingest_workers (0 = by the CPU; these three for `cymatix ingest` only), sidecar_refresh_quiet_s (30: the server renews old sidecars after a quiet time), entity_autolink_hub_cutoff (200) |
| `[sync]` | enabled (false), roots, include, exclude, interval_s, max_delete_fraction, max_files_per_pass, max_file_bytes |
| `[context]` | freshness_basis (`"clock"`, or `"source"` to compare with the file), fingerprint_mode_profile |
| `[session]` | default_party_id, synthetic_session_enabled, synthetic_session_window_s |
| `[know]` | emit_floor, betas, s_ref, g_ref, stale_after_days, self_calibrate (false), require_marks (false) |
| `[abstain]` | mode, ratio_threshold, ratio_threshold_rrf_norm |
| `[classifier]` | enabled |
| `[cymatics]` | enabled, harmonic_links |
| `[trace]` | enabled (true), level (`"metadata"`; `"full"` also stores texts), path, hash_chain, rotate_bytes |
| `[telemetry]` | enabled (false), endpoint, insecure. Metrics only |
| `[plugins]` | enabled, disabled, required, dir, account_base |
| `[lanes]` | `[[lanes]]`: name, port, genome_path, role, program, config_path, autostart, genome_source |
| `[retrieval_profiles.<name>]` | Settings a request can pick by name. Experimental |
| `[synonyms]` | word = [other words to search for] |

- A setting the Rust engine cannot do (marked "Not in this version" in the
  reference) stops the start when it is on. Do not make it pass silently.
- `[hardware]`, `[headroom]`, `[plr]`, `[vault]` and `[mem_sync]` are accepted and do nothing.
- The doc comments in `rust/cymatix-core/src/config.rs` are the text of the reference.
  After a change: `cymatix config reference > docs/config-reference.md`.

## HTTP

`wiki/HTTP-API.md` describes them all; the routes are in
`rust/cymatix-server/src/routes/mod.rs`.

- Ask: `POST /context`, `/context/packet`, `/context/refresh-plan`, `/fingerprint`,
  `/v1/chat/completions`; `GET /context/expand`, `/documents/{id}` (also `/genes/{id}`)
- Store: `POST /ingest`; `GET /sync/status`, `POST /sync/rescan`
- Sessions: `/sessions`, `/sessions/register`, `/session/{id}/manifest`, `/hitl/emit`, `/hitl/recent`
- Look: `GET /health`, `/stats`, `/metrics/tokens`, `/trace/recent`, `/trace/{id}`, `/debug/*`
- Admin: `/admin/config-dump`, `reload`, `refresh`, `checkpoint`, `vacuum`, `compact`,
  `swap-db`, `documents/delete`, `shutdown`

## Tests

```bash
cd rust && cargo test                        # one crate: -p cymatix-core; one file: --test engine
cargo fmt -p cymatix-core -p cymatix-plugins -p cymatix-server -p cymatix --check
cargo clippy --workspace --all-targets --no-deps -- -D warnings

pip install -r tests/requirements.txt        # from the root of the repository
CYMATIX_RS=$PWD/rust/target/debug/cymatix python -m pytest tests -q -rs
python scripts/parity/goldens.py check --rust rust/target/debug/cymatix
```

- Without `CYMATIX_RS` the tests that need the program are skipped, so look at `-rs`.
- `test-plugin` has to lie beside the program: build with `-p cymatix-plugins --bins`.
- The other checks of `scripts/parity/` (`write_check`, `trace_check`, `cli_check`,
  `ingest_check`, `launcher_check`) also take `check --rust PROGRAM`.
- **A changed answer is a bug** unless it was meant. The recorded answers cannot be
  made again by this program; what differs on purpose is in
  `rust/ACCEPTED_DIFFERENCES.md`, and Max approves additions.

## Gotchas

- **Dates in `git log` lie for old files:** the July 2026 rename touched almost
  every file. Dated documents and `docs/archive/python/` describe the Python
  version; the wiki describes this one.
- **Windows paths in benchmarks:** some scripts default to `F:\Projects\...`. Pass
  the paths of corpus and bed elsewhere.
- **Benchmarks:** ask with `ignore_delivered: true`, or the second question to a
  session gets only names. Ask a copy of the bed: a server writes to its store.
- **The tagger changes the bed.** Beds from before 0.13.2 were tagged by spaCy, and
  this program only has the rules. Compare on the same store file, not on one built
  again.
- **"No relevant context":** the words of the question are probably not those of the
  documents. Add them to `[synonyms]`.
- **Names:** the old biology words (gene, genome, ribosome, chromatin) are still in
  the database, in JSON fields, metrics and settings, and stay there, because
  programs of others read them. New code and texts say document, store, compressor.
  Wiki page Lexicon.
- **Metrics:** `cd deploy/otel && docker compose up -d`, then
  `CYMATIX_OTEL_ENABLED=1 cymatix serve`. See `docs/architecture/OBSERVABILITY.md`.
