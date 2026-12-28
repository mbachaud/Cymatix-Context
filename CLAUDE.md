# Cymatix Context

Knowledge-store-based context compression for local LLMs. Version: see `pyproject.toml` (released tags are on `master`; `beta` may be ahead). (Clean break in 0.8.5: renamed from helix-context in July 2026; the old helix CLI/env/import names, `helix.toml`, and `helix_*` MCP tools are removed — cymatix only).

## Quick Start

```bash
# Install
pip install cymatix-context

# Ingest content
cymatix ingest path/to/your/docs/ --recursive

# Query the store
cymatix query "what does the splice step do?"

# Inspect corpus state
cymatix diag corpus
cymatix status

# Start the FastAPI proxy (IDE integrations, MCP hosts)
cymatix-server
# or
python -m uvicorn cymatix_context._asgi:app --host 127.0.0.1 --port 11437
```

Full CLI reference: `docs/clients/cli.md`.

`cymatix uninstall [--dry-run] [--delete-data]` takes Cymatix off a machine and
`cymatix mcp remove` disconnects chat hosts (`cymatix_context/lifecycle/`). On a
machine with live lanes or stores, run `uninstall` only with `--dry-run`.

Cross-host MCP and Agent Skill guidance: [`docs/clients/cymatix-context.md`](docs/clients/cymatix-context.md),
with native guides for [Claude Code](docs/clients/claude-code.md),
[Codex](docs/clients/codex.md), [Gemini CLI](docs/clients/gemini-cli.md),
and [Antigravity](docs/clients/antigravity.md). Direct MCP needs neither the
model proxy nor the tray; a healthy headless server is sufficient.
`cymatix mcp serve --http` serves the same tools over loopback-only
streamable HTTP (port 11441, `--profile lean|full|remote-read`; identity via
`X-Cymatix-Agent/User/Party` headers; optional bearer token
`CYMATIX_MCP_HTTP_TOKEN`; a caller's `session_id` is ignored and delivery
elision is off over HTTP); stdio stays the default.

## How It Works

A transparent OpenAI-compatible proxy that intercepts LLM requests and injects compressed context from a persistent SQLite knowledge store.

**7-stage pipeline per turn:**

0. **Classify** — rule-based query classifier picks decoder mode + assembly cap (no model call)
1. **Extract** — heuristic keyword extraction from query (no model call)
2. **Retrieve** — FTS5 lexical + tag lookup + synonym expansion + co-activation + cymatics 256-bin spectrum scoring, all algorithmic with no model inference, fused by Reciprocal Rank Fusion (`[retrieval] fusion_mode = "rrf"`). BGE-M3 dense recall, SPLADE sparse expansion and the SEMA (MiniLM) boost and cold tier were **removed in #593** (last tree with them: tag `tombstone/encoders-v0.13.1`; receipts showed each null or negative, see `docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md` and PR #399/#400)
3. **Re-rank** — CPU model scores candidates by relevance (optional, off by default)
4. **Splice** — model-free query-aware trim cuts each candidate to the splice target, rescuing lines that hold query terms (`encoding/splice_trim.py`); an LLM compressor runs only when `[ribosome]` is enabled. The Headroom Kompress compressors were removed
5. **Assemble** — join spliced parts, enforce token budget, attach per-document legibility headers (fired tiers, confidence marker, compression ratio), elide already-delivered documents via session working-set register
6. **Persist** — pack query+response exchange into knowledge store (background)

Additionally, a **freshness gate** (Stage 7) runs during assembly to demote stale, cold, or superseded documents.

The pipeline emits a **know/miss agent contract** on `/context/packet`: every response carries `know { found, confidence, gene_id_match }` or `miss { reason }` so downstream agents can calibrate trust without guessing.

## Package Structure (post-PR #90)

After the repo restructure, `cymatix_context/` is organized into 18 sub-packages plus a handful of top-level orchestration modules. (The old `helix_context` alias package was removed in 0.8.5.)

| Package | Purpose |
|---------|---------|
| `adapters/` | Cache, DAL, retriever abstractions |
| `backends/` | Compressor (formerly ribosome), cross-encoder rerank, DeBERTa, NLI |
| `cli/` | `cymatix` CLI: query, packet, ingest, gene, neighbors, diag, config, status |
| `encoding/` | Chunking, fragment encoding, legibility headers, splice trim |
| `identity/` | CWoLa logger, session delivery, registry, provenance, claims |
| `okf/` | Open Knowledge Format (OKF v0.1) bundle reader, canonical digest, ingest adapter (`cymatix ingest --okf`) |
| `pipeline/` | Tier logic, pipeline-stage helpers |
| `retrieval/` | Expand, freshness gate, RRF fusion, PLR, intent router, SR, seeded edges, query classifier, tie-break |
| `scoring/` | Cymatics, know-calibration, know-decision, ray-trace, TCM, blending |
| `server/` | FastAPI app factory + route modules (context, ingest, registry, admin) |
| `storage/` | DDL, indexes, co-activation graph |
| `sync/` | In-process delta sync of tracked folders (`[sync]`): tracker + worker, re-ingest changed files, tombstone stale and deleted ones |
| `telemetry/` | OTel metrics, histogram instrumentation |
| `vault/` | Obsidian vault export (read-only diagnostic traces) |
| `launcher/` | System-tray supervisor (backend + telemetry stack) |
| `lifecycle/` | Uninstall: machine locations, MCP entry removal, process stop, footprint, final check |
| `mcp/` | MCP tool surface for Claude Code, Codex, Gemini CLI, and Antigravity |
| `integrations/` | ScoreRift bridge |

Top-level modules: `context_manager.py` (pipeline orchestrator), `config.py` (TOML loader), `schemas.py` (Pydantic models), `knowledge_store.py` (SQLite DDL + retrieval), `codons.py` (chunker + encoder), `tagger.py` (CPU ingest tagger).

**Biology-lexicon shims:** `genome.py`, `ribosome.py`, `replication.py`, `hgt.py`, `mcp_server.py` re-export from their new locations (`server` is the `server/` package itself, whose `__init__.py` keeps the old `cymatix_context.server` import names) (the domain metaphor, not the helix brand). See the wiki Lexicon page (docs/ROSETTA.md is a stub) for the full biology-to-software lexicon. The `helix_context` alias package was removed in 0.8.5 — import `cymatix_context`.

## Branches and sibling repos

- **`beta` is the default and integration branch.** Open PRs against `beta`. `master` holds released code only (`release/vX.Y.Z` and `hotfix/*` merge there). "Latest build" means `origin/beta`. See `CONTRIBUTING.md` and `docs/RELEASING.md`.
- **Receipts are not in this repo.** Benchmark receipt trees under `benchmarks/dogfood/receipts/` were untracked in `e034010` and live in **`mbachaud/cymatix-receipts`** (`mirror/` = exported tracked receipts, `untracked/` = receipts that were never committed here; rebuild its `index.json` with its `scripts/build_index.py`). A receipt path cited in a doc resolves there, or via `git show <old-sha>:<path>` here.
- **`mbachaud/cymatix-website`** serves cymatixcontext.com. Its `public/wiki/` is generated from this repo's `wiki/` by `scripts/build_wiki_site.py`. Edit the wiki here, never there.
- **`addiplus/cc-exchange`** is the shared Joe/Max bench exchange (run requests, replies, results). It lands on `main` via `bin/exchange-push.sh`; read its `CLAUDE.md` before writing.
- **Where things are:** `docs/README.md` maps the docs tree, `docs/benchmarks/INDEX.md` maps corpora, profiles, runners and judges, `benchmarks/README.md` maps the harnesses, and `docs/benchmarks/BASELINES.md` holds the current baselines. The `wiki/` pages are the user-facing reference and are kept current; dated docs under `docs/` are point-in-time records. A PR that changes a shipped default, config key, env var, CLI flag or endpoint updates the wiki in the same PR: `python scripts/wiki_drift.py` lists the pages to touch, `tests/test_wiki_config_defaults_sync.py` fails when `wiki/Configuration.md` disagrees with the shipped defaults, and the `wiki-sync` skill (`.claude/skills/wiki-sync/`) has the full procedure.

## Configuration

All config lives in `cymatix.toml` (the `helix.toml` fallback was removed in 0.8.5). This table lists keys and shipped defaults only. Why each default is what it is (receipts, flip dates, PRs) is in `wiki/Configuration.md`; `tests/test_config_reference_sync.py` checks every key named here exists. Sections:

| Section | Key settings |
|---------|-------------|
| `[ribosome]` | model, backend (`"none"` default / `"litellm"` / `"deberta"` — only litellm and deberta are honored when enabled; any other value, including legacy `"ollama"` and `"claude"`, dispatches the no-op DisabledBackend), timeout, query_expansion_enabled |
| `[hardware]` | device auto-detection (CUDA, MPS, ROCm, CPU) |
| `[budget]` | expression_tokens (7000), max_genes_per_turn, splice_aggressiveness, decoder_mode, legibility_enabled, session_delivery_enabled, min_delivered_docs (**12** since 2026-08-30; 0 = legacy eviction-only trim), tier_seat_floor_enabled (**true** since 2026-12-02: the floor also lifts the TIGHT/FOCUSED tier cuts; false = legacy cut), tight_packet_enabled (**false**; `CYMATIX_TIGHT_PACKET=1` enables), matching_parts (**true** since 2026-12-27, Rust only, `/context` only; false = every piece cut at the same length; `full_text_delivery = true` switches it off) |
| `[session]` | synthetic_session_enabled, synthetic_session_window_s, default_party_id |
| `[genome]` | path (`genomes/main/genome.db`), compact_interval, cold_start_threshold, replicas, cover_index_autobuild (**true**: background-builds the two genes cover indexes, id/chromatin and authority, on a 50k+ row store missing either, holds the write lock ~38 s + ~106 s at 947k; env `CYMATIX_COVER_INDEX_AUTOBUILD=0` disables; `scripts/migrate_genes_cover_index.py` builds them explicitly) |
| `[server]` | host, port, upstream |
| `[lanes]` | `[[lanes]]` array: name, port, genome_path, role, python_executable, engine_path, program (`""`; EXPERIMENTAL: another server program such as the Rust one, not with the two before it), config_path, autostart, genome_source (`"snapshot:<lane>"`). Each entry is one extra launcher-supervised server; diff lanes with `cymatix compare`; a chat selects a lane via `cymatix mcp install --lane NAME` |
| `[telemetry]` | enabled (false), endpoint (`"localhost:4317"`), insecure, sampler_ratio, redact_query, logs_enabled, logs_level. `CYMATIX_OTEL_*` env wins over toml |
| `[trace]` | Packet trace (experimental, #493, `docs/specs/packet-trace-v0.md`): enabled (**true** since 2026-10-18, metadata level; `enabled = false` or `CYMATIX_TRACE_ENABLED=0` writes nothing), level (`"metadata"` / `"full"` / `"off"`; metadata holds HMAC hashes and ids only), path, hash_chain, sampler_ratio, rotate_bytes. A packet id is returned on every `/context` response even when off; read with `GET /trace/{id}` |
| `[headroom]` | route_upstream toggle for Headroom proxy integration |
| `[encoder_daemon]` | url (`""` = off, rerank in-process; `CYMATIX_ENCODER_URL` env wins; routes the cross-encoder rerank stage only, to the Rust server under rust/rerank-daemon, port 11440; the Python daemon and its dense, SPLADE and SEMA routing were removed in #593, last tree with them: tag `tombstone/encoders-v0.13.1`) |
| `[ingestion]` | backend (`"cpu"` / `"ollama"` / `"hybrid"`), tagger_impl (**`"rules"`** from 0.13.2; `"spacy"` = legacy NER, needs the cpu extra and the spaCy small English model; `CYMATIX_TAGGER_IMPL` wins), defer_indexes (**true**), build_sidecars_on_ingest (**true**), ingest_workers (**0** = auto; these three are read by `cymatix ingest` only), sidecar_refresh_quiet_s (**30.0**: the server rebuilds existing stale sidecars after this many quiet seconds; 0 = never; build_sidecars_on_ingest = false also disables it), splade_enabled (**REMOVED, #593**; still parsed, ignored, warns once when true; the SPLADE tuning knobs are gone), rerank_model, entity_graph, sema_embed_on_ingest (**REMOVED, #593**; still parsed, ignored, warns once when true; old stores' vectors still read back for TCM), dense_embed_on_ingest (**REMOVED, #593**; still parsed, ignored, warns once), entity_autolink_hub_cutoff (**200**; 0 = legacy linking; bench builder reads `CYMATIX_BFM_HUB_CUTOFF`) |
| `[context]` | cold_tier_enabled (**REMOVED, #593**, with SEMA; still parsed, ignored, warns once when true; its tuning keys are gone and the per-request include_cold flag is accepted and ignored), freshness_basis (`"clock"` default, age-based decay that turns a static store all-stale ~15 days after ingest / `"source"` opt-in, verify against the file on disk, #482) |
| `[cymatics]` | enabled, distance_metric (`"cosine"` / `"w1"`), harmonic_links |
| `[classifier]` | Rule-based query classifier: `enabled` toggle only; per-class caps/decoder hints are code constants pending #205 |
| `[retrieval]` | fusion_mode (`"rrf"`; `"additive"` **REMOVED, #593**: still parsed, ignored, warns once), rrf_k (**20**), rerank_combinator_by_class (all five classes → eps_band), packet_combinator (**`"eps_band"`** since 2026-12-27, Rust only, `/context/packet` only; `"additive"` = the ranking before; `""` = as rerank_combinator), dense_embedding_enabled (**REMOVED, #593**; still parsed, ignored, warns once), pki_enabled and cover_walk_enabled (**REMOVED, #593**; still parsed, ignored, warn once when true; pki_weight and the cover_walk tuning knobs are gone), sr_enabled, sr_gamma, ray_trace_theta, seeded_edges_enabled, fts5_candidate_depth (0 = auto), blend_mode (`"scale_relative"` / `"off"`; `"legacy"` **REMOVED, #593**: still parsed, runs scale_relative, warns once), fts5_weight (**12.0** from 0.13.2), tag_exact_weight (**1.0**), tag_prefix_weight (**0.5**), lex_anchor_weight (**0.75**), rerank_enabled (**true** from 0.13.2), rerank_model (`"coverage"` = model-free, experimental), long_query_fts5_fallback (**false** since 2026-12-06; p50 150 → 3,119 ms on lean ERB for net −3 delivered needles when on → off), long_query_fts5_min_terms (**10**), query_title_weight (**3.0**, 0 = off; a long multi-line query's first line counts extra, #620), query_title_min_terms (**24**), filing_scope_enabled (**false**), tantivy_schema (**`"v2"`**: multi-field sidecar, native ABI 10; read at sidecar build, an old v1 sidecar serves v1 until rebuilt), tantivy_exact_boost / tantivy_stem_boost / tantivy_meta_boost (**1.0 / 1.0 / 1.0**; v2 fields weighted equally) |
| `[plr]` | Piecewise linear reranker: enabled, model_path |
| `[system_one]` | EXPERIMENTAL external packet judge, **off**: enabled, url, model, api_key_env (`TYPESAFE_API_KEY`), timeout_s, min_interval_s, know_threshold, rerank_items, max_item_chars. On sends query and item text to the provider (`docs/benchmarks/2026-10-23-jev-system-one-packet-judge.md`) |
| `[know]` | KnowBlock confidence logistic: emit_floor, betas, s_ref, g_ref, stale_after_days (+ calibrated_at / calibrated_on_n written by scripts/calibrate_know_confidence.py) |
| `[sync]` | enabled (default false), roots, include, exclude, interval_s, max_delete_fraction, max_files_per_pass, max_file_bytes. In-process delta sync of tracked folders: changed files are re-ingested and their stale chunks tombstoned (soft) and so are the chunks of deleted files; a missing root or a mass delete touches nothing. Supersedes `[mem_sync]` for repo folders |
| `[plugins]` | enabled (**true**; false = no discovery, nothing imported), disabled (`[]`), required (`[]`: the server does not start without these), dir (`""` = `<user data dir>/cymatix/plugins`), account_base (`"https://cymatix.tech"`; launcher Plugins page: optional sign-in, catalog, bundle download; https or localhost http only). Optional add-ons; core works with none. Directory plugins must be signed unless `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1` (the Plugins page installer always requires a signature); `cymatix plugins list` shows status |
| `[retrieval_profiles.<name>]` | EXPERIMENTAL per-request profiles: a caller names one (`retrieval_profile` on `/context`, `/context/packet`, MCP context tools) and that request runs with its allowlisted query-time `[retrieval]`/`[budget]` keys (`retrieval/profiles.py`); ingest/sidecar/construction keys are refused at load. Only `default` (no knobs) ships; deliveries are elided per profile |
| `[mem_sync]` | Auto-memory-to-cymatix sync: watch_dirs, sync_interval_s |
| `[synonyms]` | Lightweight query expansion (e.g., "cache" -> ["redis", "ttl", "invalidation"]) |
| `[abstain]` | Abstention thresholds for low-confidence responses |

## HTTP Endpoints

**Core retrieval:**
```
POST /v1/chat/completions  — OpenAI-compatible proxy (primary integration)
POST /context              — { query } → expressed context (Continue-compatible)
POST /context/packet       — agent-safe bundle: verified / stale_risk / refresh_targets
POST /context/refresh-plan — refresh_targets only (reread plan, no evidence items)
POST /fingerprint          — navigation-first payload with tier scores, not content
GET  /context/expand       — 1-hop neighborhood from a gene_id (forward/backward/sideways)
```

**Ingestion + maintenance:**
```
POST /ingest               — { content, content_type, metadata? } → gene_ids
POST /consolidate          — rewrite stale documents from their source fingerprints
POST /admin/refresh        — force retrieval-layer refresh
POST /admin/vacuum         — reclaim SQLite pages
POST /admin/compact        — run compaction pass
POST /admin/checkpoint     — WAL checkpoint
GET  /admin/config-dump    — loaded runtime config (secrets redacted) + config source (file path, or missing = built-in defaults) + lane + engine commit + store identity
GET  /sync/status          — delta-sync state: roots, tracked files, guard trips, last pass
POST /sync/rescan          — run a delta-sync pass now ({"allow_mass_delete": true} to confirm a bulk delete)
```

**Identity + sessions:**
```
POST /sessions/register    — register an agent participant for attribution
GET  /sessions             — list registered participants
GET  /sessions/{handle}/recent — recent documents by agent handle
GET  /session/{id}/manifest — session delivery log (what was shipped to this session)
POST /hitl/emit            — record a human-in-the-loop pause event
GET  /hitl/recent          — recent HITL events
```

**Diagnostics:**
```
GET  /stats                — corpus metrics + compression ratio
GET  /health               — model, document count, upstream URL
GET  /genes/{gene_id}      — single document detail
GET  /debug/resonance      — tier activation profile
GET  /debug/neighbors      — kept for compatibility; always empty (SEMA neighbor search removed, #593)
GET  /metrics/tokens       — token usage counters
GET  /vault/status         — Obsidian vault export state
```

**Launcher Plugins page** (launcher port, not the server; loopback `Host` required, POSTs need `X-Cymatix-Action: 1`):
```
GET  /api/plugin-manager/state             — installed plugins, account state, restart_required
GET  /api/plugin-manager/catalog           — {account_base}/api/plugins/catalog with per-plugin action
POST /api/plugin-manager/account/signin/start|poll|cancel, /account/signout — device-flow sign-in; token in OS keyring (service cymatix, key account-token)
POST /api/plugin-manager/plugins/{name}/{enable|disable|install|update|uninstall}
```

## Testing

```bash
# ~5,900 tests (~9 min serial; count drifts, `pytest --co -q | tail -1`), no external services needed
python -m pytest tests/ -m "not live" -v

# Live tests (requires Ollama running)
python -m pytest tests/ -m live -v -s
```

## Observability (Grafana telemetry)

Cymatix ships a native OTel sidecar (collector + Prometheus + Tempo + Loki + Grafana):

```powershell
scripts\setup-grafana-telem.ps1     # Windows
scripts/setup-grafana-telem.sh      # Linux / macOS
```

Enable telemetry on the backend:

```bash
CYMATIX_OTEL_ENABLED=1 CYMATIX_OTEL_ENDPOINT=localhost:4317 \
  python -m uvicorn cymatix_context._asgi:app --port 11437
```

Dashboards: <http://localhost:3000/d/cymatix-overview>.
See [`docs/architecture/OBSERVABILITY.md`](docs/architecture/OBSERVABILITY.md) for the full instrumentation surface.

## Gotchas

- **Windows-only bench paths:** many scripts under `scripts/` and `benchmarks/` default to `F:\Projects\...` checkouts, some still at the pre-rename checkout name. On Linux or a cloud VM, pass the corpus and bed paths explicitly.
- **Dates in `git log` lie for old files:** the July 2026 rename sweeps touched almost every file, so "last modified" often means "renamed", not "reviewed".
- **Knowledge store path:** Default is `genomes/main/genome.db` (not project root). Delete to start fresh; auto-creates on first use.
- **Synonym map is critical:** If queries return "no relevant context", check that query keywords map to the tags assigned at ingest. Add synonyms in `[synonyms]`.
- **Fusion mode:** Default is `"rrf"` (Reciprocal Rank Fusion) since 2026-07-06 — SIKE Run-2 measured +12pp gold_delivered over additive on xl. The legacy additive accumulator was removed in #593 (`fusion_mode = "additive"` still parses, warns once and runs RRF; last tree with it: tag `tombstone/encoders-v0.13.1`). Under RRF the abstain gates run ratio-only (absolute floors were additive-calibrated).
- **Session delivery:** `session_delivery_enabled = true` tracks what documents each session has already received and elides repeats. Saves ~40% tokens on multi-turn conversations (unverified design estimate — pending the `cymatix_session_tokens_saved_total` counter). Flip to false or pass `ignore_delivered: true` in /context body for benchmarks.
- **Ingest concurrency changes the bed:** parallel LLM tagging (client pool > 1 and/or `OLLAMA_NUM_PARALLEL` > 1) produces different gene content and tags than sequential ingest of the same bytes, even at temp 0 (LLM-batching drift, byte-receipted 2026-08-08: content differed on 105/150 shared genes — cc-exchange EXP-A refutation). Cross-bed comparisons must pin ingest concurrency (`ingest_c` in `docs/benchmarks/BASELINES.md`); comparable rebuilds ingest sequentially unless the comparator was built parallel.
- **The tagger implementation changes the bed:** from 0.13.2 ingest uses the rules tagger (`[ingestion] tagger_impl = "rules"`), which writes different tags, entities and codons than spaCy, and `TAGGER_VERSION` is the same for both (3 after 0.15.0: equally frequent topic tags keep their order in the text; before, the order and which tags were kept changed with every process, so no two builds were alike). Pin `tagger_impl` like `ingest_c` when building or comparing beds; every published bed is spaCy-built, so rebuild with `CYMATIX_TAGGER_IMPL=spacy` to compare against them. The rules default finds slightly less than spaCy tags (6,229 against 6,264 of 8,409 questions on six rebuilt beds, `BASELINES.md` row `2026-12-24-v0150-release-board`).
- **Continue IDE:** Use Chat mode, not Agent mode. The proxy doesn't handle tool routing.
- **Naming lexicon:** Biology terms (gene, genome, ribosome, chromatin, splice) have canonical software equivalents (document, knowledge store, compressor, etc.). See the wiki Lexicon page (docs/ROSETTA.md is a stub) for the full mapping. Both vocabularies work in code (back-compat shims); new code should use the software terms.
