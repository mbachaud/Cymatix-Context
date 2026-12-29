# Configuration

- Everything lives in one file: **`cymatix.toml`**, read once at process start
  by `cymatix_context.config.load_config()`. There is no dotfile; the one
  other source is the optional per-store settings sidecar (sync folders and
  Freeze), described under [Opt-in since 0.9.2](#opt-in-since-092).
- Malformed TOML logs an error and uses defaults. Unknown keys and non-table
  known sections log warnings and are ignored. Invalid fields inside valid
  tables can still raise errors — for example, a nonnumeric timeout or
  `[abstain] mode = "per_classifier"` without an `[abstain.default]` block.
  Section-shape recovery in v0.9.2 preserves this field validation.
- **Defaults are the interesting part.** Almost every expensive feature in this
  project ships off, and every default-off flip is attached to a receipt. This
  page gives the tour and the flip dates; the exhaustive per-key reference is
  [`docs/config-reference.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/config-reference.md).
- **Canonical names are shown first.** `[compressor]` and `[knowledge_store]`
  are the software-lexicon spellings; `[ribosome]` and `[genome]` are the
  legacy spellings the file on disk still uses, and both resolve. See
  [Lexicon](Lexicon). The aliases come from the Tier-2 lexicon pass
  ([#419](https://github.com/mbachaud/Cymatix-Context/pull/419)), which follows the 0.9.1 tag — on a 0.9.1 wheel only the legacy
  spellings resolve.
- This page documents **v0.12.0** (released 2026-11-21). The wave-1 ranking
  defaults ([#407](https://github.com/mbachaud/Cymatix-Context/pull/407)),
  the delivered-seat floor and its graduation to 12
  ([#409](https://github.com/mbachaud/Cymatix-Context/pull/409)), the entity
  auto-link hub cutoff knob
  ([#412](https://github.com/mbachaud/Cymatix-Context/pull/412)), and the
  tagger v2 behavior change
  ([#413](https://github.com/mbachaud/Cymatix-Context/pull/413)) all shipped
  in v0.9.1 (released 2026-08-30) and are cited where they appear.
- **No shipped retrieval or delivery default has changed since 0.9.2.**
  Everything added in 0.10.0 through 0.12.0 is opt-in or launcher-side; see
  [Opt-in since 0.9.2](#opt-in-since-092). 0.11.4 was never tagged or
  published to PyPI; its knobs first ship in the 0.12.0 wheel and are listed
  under their own heading there. 0.12.0 adds `[plugins]`, which is on by
  default but does nothing until an add-on is installed. 0.13.1 turns on the
  tier seat floor (`[budget] tier_seat_floor_enabled`).
- **From 0.13.2, ingest and tracing defaults change:** a rules-based tagger
  replaces spaCy, `cymatix ingest` sizes its own worker pool, defers indexes
  on large runs and builds the native sidecars, and the packet trace is on.
  New stores are tagged differently, and a fresh `.tantivy` sidecar moves
  BM25 to Tantivy; see
  [`[ingestion]` fast-path ingest](#ingestion-fast-path-ingest-after-0131).

## Where a value comes from

Highest priority wins:

1. **Per-call request fields** — `caller_model_class`, `decoder_mode`,
   `ignore_delivered` and friends on the `/context` body (`include_cold` is
   still accepted and ignored since the cold tier was removed, #593).
   These never mutate the loaded config.
2. **Environment variables** — the `CYMATIX_*` set below.
3. **`cymatix.toml`** — the path in `CYMATIX_CONFIG`, else `cymatix.toml` in
   the current working directory.
4. **Dataclass defaults** in `cymatix_context/config.py`, returned as-is when
   no file is found.

Two typo guards run at load, both warning-only:

- An unrecognized **key** inside a known section logs
  `Unknown-key check` output naming the section and key.
- An unrecognized **top-level section** logs
  `Unknown top-level section [<name>] in cymatix.toml`. Added by the Tier-2
  lexicon pass ([#419](https://github.com/mbachaud/Cymatix-Context/pull/419), after the 0.9.1 tag) — it
  catches a mistyped `[retreival]` that would previously have been silently
  ignored while you wondered why the flip did nothing.

## Canonical and legacy names

The Tier-2 lexicon pass ([#419](https://github.com/mbachaud/Cymatix-Context/pull/419), merged after the 0.9.1 tag — not in the
0.9.1 wheel) adds canonical software-term aliases across the config surface.
They are **additive**: every legacy spelling keeps working, unchanged.

| Canonical | Legacy | Surface |
|---|---|---|
| `[compressor]` | `[ribosome]` | TOML section |
| `[knowledge_store]` | `[genome]` | TOML section |
| `[budget] retrieval_tokens` | `expression_tokens` | TOML key |
| `[budget] max_docs_per_turn` | `max_genes_per_turn` | TOML key |
| `CYMATIX_STORE_PATH` | `CYMATIX_GENOME_PATH` | environment variable |

**Collision rule: the legacy name wins, and a `WARNING` names both.** If a
config carries both `[compressor]` and `[ribosome]`, the `[ribosome]` block is
the one that binds and the alias is dropped with a log line. Same for the key
pairs and for the two env vars. The rule is deliberately conservative — an
operator who has both spellings in play gets the behavior their existing file
already had, not a silent change.

(The CLI is the one exception: `--max-docs` and `--max-genes` share an argparse
destination, so passing both is plain last-wins. See [CLI](CLI).)

## Every section

| Section | What it governs | Key settings (shipped defaults) |
|---|---|---|
| `[compressor]` *(legacy `[ribosome]`)* | The optional compression / enrichment layer. Off the retrieval hot path entirely. | `enabled = false`, `backend = "none"` (only `"litellm"` and `"deberta"` are honored when enabled; anything else, including `"claude"` and legacy `"ollama"`, dispatches the no-op DisabledBackend), `model = "gemma4:e2b"`, `timeout = 120`, `query_expansion_enabled = false` |
| `[hardware]` | Device picker and per-model batch-size policy. | `device = "auto"` (cuda → rocm → mps → cpu), `batch_sizes = "auto"`, `low_vram_threshold_gb = 4.0`, `lazy_encoders = true` |
| `[budget]` | Token caps, per-turn document caps, decoder mode, assembly-time safety. | `retrieval_tokens = 7000` *(legacy `expression_tokens`)*, `max_docs_per_turn = 12` *(legacy `max_genes_per_turn`)*, `decoder_mode = "condensed"`, `splice_aggressiveness = 0.3`, `legibility_enabled = true`, `session_delivery_enabled = true`, `abstain_enabled = true`, `neutralize_control_tags = true`, `min_delivered_docs = 12` *(0.9.1; graduated from 0)*, `full_text_delivery = false`, `companion_chunks = 4`, `context_max_chars = 100000`, `wire_format = "legacy"`, `tier_seat_floor_enabled = true` *(last five 0.10.0, opt-in; the tier seat floor default-on since 2026-12-02, #469)*, `tight_packet_enabled = false` *(0.13.2, opt-in)* |
| `[session]` | Session and party fallbacks. `default_party_id` is the party an anonymous request that names none acts as, the same on `/ingest` (attribution) and on `/context`, `/context/packet`, `/context/refresh-plan`, `/fingerprint`, `/v1/chat/completions`, `/debug/preview`, `/context/expand` and `/genes/{id}` (party filter). `CYMATIX_PARTY_ID` overrides it (env > toml). `"default"` means unset: the local device party (`CYMATIX_PARTY_ID`, then `CYMATIX_DEVICE` unless it holds a hardware device name, then `CYMATIX_PARTY`, else the hostname), which anonymous `/ingest` has always used. A `party_id` given to any of these routes is trimmed and lowercased. Before the 2026-12-21 fix `/context` used the literal `"default"`, so it never returned anonymously ingested documents. Authenticated callers are unchanged. | `default_party_id = "default"`, `synthetic_session_enabled = true`, `synthetic_session_window_s = 300` |
| `[knowledge_store]` *(legacy `[genome]`)* | Store path, compaction cadence, write durability. | `path = "genomes/main/genome.db"`, `compact_interval = 3600`, `cold_start_threshold = 10`, `replicas = []`, `synchronous = "NORMAL"` (WAL-safe; skips SQLite's per-commit fsync) |
| `[server]` | HTTP bind, chat upstream, and the two admin-surface hardening knobs. | `host = "127.0.0.1"`, `port = 11437`, `upstream = "http://localhost:11434"`, `upstream_timeout = 180`, `admin_token = ""`, `swap_db_roots = []`, `bench_enabled = false`, `bench_port = 11439` |
| `[[lanes]]` | Extra launcher-supervised servers, one per port and store directory (0.11.0). Absent from the shipped file except as a commented example. | Each entry: `name`, `port`, `genome_path` (required); `role = "custom"`, `python_executable = ""`, `engine_path = ""`, `program = ""` (experimental, 0.15.0), `config_path = ""`, `autostart = true`, `genome_source = ""` |
| `[telemetry]` | OpenTelemetry export defaults. | `enabled = false`, `endpoint = "localhost:4317"`, `insecure = true`, `sampler_ratio = 1.0`, `redact_query = true`, `logs_enabled = true`, `logs_level = "INFO"` |
| `[trace]` | Packet trace (0.11.2; on by default from 0.13.2). Shipped commented out. | `enabled = true`, `level = "metadata"` (`"off"` / `"metadata"` / `"full"`), `path = ""` (= `<store dir>/traces`), `hash_chain = false`, `sampler_ratio = 1.0`, `rotate_bytes = 67108864` |
| `[headroom]` | Optional Headroom compression-proxy lifecycle — launcher only. | `enabled = true`, `autostart = true`, `port = 8787`, `mode = "token"`, `route_upstream = false` |
| `[ingestion]` | What happens to content on the way in. | `backend = "cpu"`, `tagger_impl = "rules"` *(0.13.2; was spaCy)*, `defer_indexes = true`, `build_sidecars_on_ingest = true`, `ingest_workers = 0` *(the last three: `cymatix ingest` only, from 0.13.2)*, `sidecar_refresh_quiet_s = 30.0` *(server only, from 0.14.1)*, `entity_graph = true`, `splade_enabled = false` *(removed in 0.14.0, #593: still parses, ignored, warns once when true)*, `sema_embed_on_ingest = false` *(removed in 0.14.0, #593: still parses, ignored, warns once when true)*, `dense_embed_on_ingest = false` *(removed in 0.14.0, #593: still parses, ignored, warns once)*, `symbol_graph = false`, `entity_autolink_hub_cutoff = 200` *(0.9.2; was 0)*, `locale_demotion_enabled = true` |
| `[context]` | The fingerprint profile and what decides freshness. | `cold_tier_enabled = false` *(removed in 0.14.0 with SEMA, #593: still parses, ignored, warns once when true; `cold_tier_min_hot_genes`, `cold_tier_k` and `cold_tier_min_cosine` are gone)*, `fingerprint_mode_profile = "balanced"`, `freshness_basis = "clock"` *(0.11.2; `"source"` is opt-in)* |
| `[cymatics]` | The 256-bin term-spectrum scorer. Blends as a bonus, never re-sorts. | `enabled = true`, `harmonic_links = true`, `distance_metric = "cosine"` (or `"w1"`), `peak_width` unset (derives from `[budget] splice_aggressiveness`) |
| `[classifier]` | The Stage-0 rule-based query classifier. | `enabled = true` — and that is the whole surface. Per-class caps and decoder hints are code constants pending [#205](https://github.com/mbachaud/Cymatix-Context/issues/205) |
| `[retrieval]` | The big one: every recall tier, the fuser, the rerank layer. | `fusion_mode = "rrf"` *(the only mode; `"additive"` removed in 0.14.0, #593: still parses, ignored, warns once)*, `rrf_k = 20` *(0.9.1; was 60)*, `rerank_combinator_by_class` = all five classes → `eps_band` *(0.9.1; was `{multi_hop, default}`)*, `cover_walk_enabled = false` *(0.9.1, W2.1 — shipped inert, killed by its receipt, [#408](https://github.com/mbachaud/Cymatix-Context/pull/408); removed in 0.14.0, #593: still parses, ignored, warns once when true)*, `dense_embedding_enabled = false` *(removed in 0.14.0, #593: still parses, ignored, warns once)*, `pki_enabled = false` *(removed in 0.14.0, #593: still parses, ignored, warns once when true)*, `rerank_enabled = true`, `rerank_model = "coverage"` *(0.13.2, model-free, experimental; the stage was off before)*, `fts5_weight = 12.0`, `tag_exact_weight = 1.0`, `tag_prefix_weight = 0.5`, `lex_anchor_weight = 0.75` *(0.13.2, BM25-dominant fusion; were 3.0 / 3.0 / 1.5 / 1.5)*, `long_query_fts5_fallback = false` *(0.13.2 it was briefly true; off since 2026-12-06)*, `long_query_fts5_min_terms = 10`, `filing_scope_enabled = false` *(these two from 0.13.2)*, `query_title_weight = 3.0`, `query_title_min_terms = 24` *(from 0.14.2, #620: extra weight for the first line of a long, multi-line query)*, `tantivy_schema = "v2"`, `tantivy_exact_boost = 1.0`, `tantivy_stem_boost = 1.0`, `tantivy_meta_boost = 1.0` *(0.13.2, multi-field Tantivy sidecar, native ABI 10)*, `filename_anchor_enabled = true`, `bm25_shortlist_enabled = true`, `sr_enabled = false`, `seeded_edges_enabled = false`, `harmonic_batching_enabled = false` *(0.10.0, opt-in)*, `blend_mode = "scale_relative"` *(or `"off"`; `"legacy"` removed in 0.14.0, #593: still parses, runs `scale_relative`, warns once)* |
| `[plr]` | The PLR query-confidence head that decorates `/context/packet`. | `enabled = true`, `model_path = "training/models/stacked_plr.joblib"`, `expected_sha256 = ""` (empty trusts the trainer's `.sha256` sidecar), `high_risk_threshold = 0.5` |
| `[know]` | The KnowBlock confidence logistic and its calibration provenance. | `emit_floor = 0.45`, `s_ref = 4.2503`, `g_ref = 0.4386`, `betas` (6 coefficients), `calibrated_at` / `calibrated_on_n` written by `scripts/calibrate_know_confidence.py`, `stale_after_days = 30`. Opt-in since 0.11.1/0.11.2: `model = "legacy"` (or `"lanes"`), `lanes_intercept`, `lanes_betas`, `lanes_platt_a = 1.0`, `lanes_platt_b = 0.0`, `lanes_ce_model = ""`, `neutral` / `fitted_inputs` (unset). The Rust version can also calibrate each store by itself, see below |
| `[sync]` | In-process delta sync of tracked folders (0.11.0). | `enabled = false`, `roots = []`, `include` (same extension set as `cymatix ingest`), `exclude` (`.git`, `node_modules`, `.venv`, …), `interval_s = 30`, `max_delete_fraction = 0.2`, `max_files_per_pass = 200`, `max_file_bytes = 2000000` |
| `[plugins]` | Optional add-ons found through the `cymatix.plugins` entry-point group or the plugin directory (0.12.0). Core works the same with none installed. | `enabled = true` (`false` = no discovery, nothing imported), `disabled = []` (names to skip), `required = []` (after 0.15.0: names the server does not start without), `dir = ""` (= `<user data dir>/cymatix/plugins`), `account_base = "https://cymatix.tech"` (from 0.14.1: account service for the launcher's Plugins page) |
| `[mem_sync]` | Auto-sync of a watched notes directory into the store. Consumed by `scripts/run_mem_sync.py`, not by the server. | `enabled = false`, `watch_dirs = []`, `sync_interval_s = 60`, `agent_kind = "claude-code"` |
| `[synonyms]` | Query-keyword → tag expansion. Flat `key = [values]` map; read once at start. | Ships ~40 rows (`cache`, `auth`, `db`, `api`, …). **Add your own project vocabulary here** — see the note below |
| `[abstain]` | Confidence floors for the ABSTAIN tier. | `mode = "global"` (legacy hard-coded floors, byte-for-byte), `ratio_threshold = 1.8` (additive), `ratio_threshold_rrf_norm = 1.5` (RRF). `"per_classifier"` requires an `[abstain.default]` sub-table |
| `[vault]` | Obsidian-style read-only export plus diagnostic `/context` traces. Shipped commented out. | `enabled = false`, `path = "~/.cymatix/vault"`, `redact_body = false`, `[vault.traces] retention_hours = 48` |
| `[retrieval_profiles.<name>]` | Named bundles of query-time `[retrieval]` / `[budget]` knobs a caller can pick per request (EXPERIMENTAL). See below. | Ships only `[retrieval_profiles.default]` (the shipped defaults, no knobs). No tuned profiles ship |
| `[encoder_daemon]` | Score the cross-encoder rerank stage (`[retrieval] rerank_enabled` with a neural `rerank_model`) on a separate server, such as the Rust `rust/rerank-daemon`, instead of loading the model in the cymatix process. From 0.14.0 it routes rerank only: the Python encoder daemon and its dense / SPLADE / SEMA routes were removed (#593; 0.13.3 and earlier; tree: tag `tombstone/encoders-v0.13.1`). Absent from the shipped file. | `url = ""` (off — rerank scores in-process). Set e.g. `"http://127.0.0.1:11440"`; `CYMATIX_ENCODER_URL` wins over the TOML value. Not deprecated |

**The synonym map earns its own warning.** Retrieval matches query keywords
against the tags assigned at ingest time. When a query returns "no relevant
context", the most common cause by far is that your vocabulary and your
corpus's tags never meet. Add a row under `[synonyms]` and restart before
concluding that retrieval is broken.

## Default-off, and when it flipped

Every one of these was flipped by a measurement, not a preference. The default
retrieval path has made **zero model calls** since 0.9.1 as a result.

| Knob | Default | Since | Why |
|---|---|---|---|
| `[retrieval] dense_embedding_enabled` | `false` | 2026-08-15 | Four-scale isolation receipts (100k / 250k / 500k carves + the 829k blob, every pair replicated) measured dense **displacing** gold from the delivered top-k at every scale — final recall −0.20..−0.33 against the lexical floor — for at most +0.02 pool recall. The dense path itself was removed in 0.14.0 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)) |
| `[ingestion] splade_enabled` | `false` | 2026-08-16 | At n=469 on the 829k blob, query-side SPLADE over the full 147M-row expansion index was null-to-negative against the lexical floor, and the index contributed nothing passively (floors byte-identical with and without it). SPLADE itself was removed in 0.14.0 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)) |
| `[retrieval] pki_enabled` | `false` | **2026-08-17** ([#370](https://github.com/mbachaud/Cymatix-Context/issues/370)) | The exact-shipped-default confirm at full power (n=469, delivered basis) measured PKI on as **−1 delivered needle** — null-to-hair-negative. The PKI tier itself was removed in 0.14.0 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)); `/admin/compact-pki?drop=true` reclaims an old store's `path_key_index` table |
| `[ingestion] sema_embed_on_ingest` | `false` | 2026-08-19 ([#371](https://github.com/mbachaud/Cymatix-Context/issues/371)) | Its only live retrieval consumer at shipped defaults is the Tier-4 `sema_boost` re-rank, and the deciding read-gate cell was a wash (+1 delivered needle, ranks byte-identical). Riders: ~9.7 s cold start removed, ingest wall 835.9 s → 761.5 s on the 1,181-file corpus. SEMA itself, and the cold tier that searched by it, were removed in 0.14.0 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)) |
| `[ingestion] dense_embed_on_ingest` | `false` | 2026-08-19 ([#371](https://github.com/mbachaud/Cymatix-Context/issues/371)) | A dead write at neural-free retrieval defaults — nothing read the vectors. Removed in 0.14.0 with the rest of BGE-M3 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)) |
| `[retrieval] rerank_model` set to a cross-encoder | not the default | always ([#341](https://github.com/mbachaud/Cymatix-Context/issues/341)) | The cross-encoder costs roughly 270–560 ms/query at 829k documents on a GPU encoder daemon; use it only on populations with near-cutoff rerank headroom. From 0.13.2 `rerank_enabled` ships on with the model-free `"coverage"` scorer, so the default path still loads no model |
| `[compressor] enabled` | `false` | always | The design pillar. With it false the backend string is ignored entirely and `/context` never touches an LLM |

**BGE-M3 dense is gone in 0.14.0** ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)).
`[retrieval] dense_embedding_enabled` and `[ingestion] dense_embed_on_ingest`
still parse so old configs load, but they are ignored, warn once, and show in
`/admin/config-dump` `deprecated_knobs_set`. The dense and ANN tuning keys were
deleted outright, so an old config that sets one gets the loader's "Unknown
keys" warning: `[retrieval] dense_embedding_dim`, `dense_model`,
`ann_similarity_threshold`, `ann_threshold_min_genes`, `ann_threshold_max_genes`,
`ann_threshold_mode`, `ann_threshold_sigma_multiplier`, `dense_pool_floor_genes`,
`dense_pool_size`, `dense_weight`, `dense_additive_weight`,
`dense_additive_min_cosine`, `semantic_dense_additive_weight`,
`semantic_broaden_routing`; `[ingestion] dense_passage_char_cap`;
`[hardware] dense_device`. Old stores keep their `embedding_dense_v2` column
and open unchanged. On 0.13.3 and earlier, or to reproduce a receipt that ran
dense, check out tag `tombstone/encoders-v0.13.1`.

**SPLADE is gone in 0.14.0** ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)). `[ingestion] splade_enabled`
still parses so old configs load, but it is ignored, warns once, and shows in
`/admin/config-dump` `deprecated_knobs_set`. The SPLADE tuning keys were
deleted outright, so an old config that sets one gets the loader's "Unknown
keys" warning: `[ingestion] splade_model`, `splade_content_cap`,
`splade_auto_enable_below_genes`, `splade_auto_disable_above_genes`;
`[retrieval] splade_weight`, `splade_df_cap_fraction`; `[hardware]
splade_device`. Old stores keep their `splade_terms` tables and open
unchanged; new stores do not create them. The same tag,
`tombstone/encoders-v0.13.1`, is the last tree with SPLADE.

**SEMA and the cold tier are gone in 0.14.0** ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)).
`[ingestion] sema_embed_on_ingest` and `[context] cold_tier_enabled` still
parse so old configs load, but they are ignored, warn once, and show in
`/admin/config-dump` `deprecated_knobs_set`. The tuning keys were deleted
outright, so an old config that sets one gets the loader's "Unknown keys"
warning: `[ingestion] sema_model`; `[retrieval] sema_boost_weight`,
`sema_cold_weight`; `[hardware] sema_device`; `[context]
cold_tier_min_hot_genes`, `cold_tier_k`, `cold_tier_min_cosine`. The per-call
`include_cold` field is accepted and ignored. Old stores keep their
`genes.embedding` column; stored vectors still read back for TCM, and nothing
writes new ones. `tombstone/encoders-v0.13.1` is the last tree with SEMA.

**The path-key index (PKI) and the COVER walk are gone in 0.14.0** ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)).
`[retrieval] pki_enabled` and `cover_walk_enabled` still parse so old configs
load, but they are ignored, warn once, and show in `/admin/config-dump`
`deprecated_knobs_set`. The tuning keys were deleted outright, so an old
config that sets one gets the loader's "Unknown keys" warning:
`[retrieval] pki_weight`, `cover_walk_seed_m`, `cover_walk_hops`,
`cover_walk_gamma`, `cover_walk_degree_cap`, `cover_walk_frontier_cap`,
`cover_walk_append_slots`, `cover_walk_append_min_mass`,
`cover_walk_band_weight`. Ingest no longer writes `path_key_index` rows. Old
stores keep the table and open unchanged; `/admin/compact-pki?drop=true`
followed by `/admin/vacuum` reclaims it. The relation=5 COVER edges are still
built at ingest (the launcher's graph panel counts them); nothing reads them
at query time. `tombstone/encoders-v0.13.1` is the last tree with both.

**Additive fusion and the legacy blend are gone in 0.14.0** ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)).
`[retrieval] fusion_mode = "additive"` and `blend_mode = "legacy"` still
parse so old configs load, but they warn once, show in `/admin/config-dump`
`deprecated_knobs_set`, and serve RRF with the `scale_relative` blend. Any
other `fusion_mode` value but `"rrf"` now fails at load. The cross-shard
global-IDF lexical splice (`CYMATIX_SHARD_GLOBAL_IDF`, #182) went too: it
only ran on additive per-shard scores, so the variable now just warns once
and the scalar per-shard IDF correction runs. This is the last of the
#593 removals; `tombstone/encoders-v0.13.1` is the last tree with all of
them.

**One consequence worth internalizing.** The dense-off default carries a disclosed p50
latency regression — dense's ANN gate was load-bearing as a candidate-list cap
— ×2.5–2.6 at 100k fragments, shrinking to ×1.09–1.38 at the 829k operating
point ([#374](https://github.com/mbachaud/Cymatix-Context/issues/374)); the
mitigation has not landed.

## New in 0.9.1

### `[budget] min_delivered_docs` — the delivered-seat floor

```toml
[budget]
min_delivered_docs = 12   # default since 2026-08-30 ([w24-floor-flip]); 0 = legacy eviction-only trim
```

- Guards **both** mechanisms that cost a document its seat. It lifts the
  classifier's per-rule assembly cap to at least N, and it makes the Stage-5
  budget trimmer shrink the largest parts (tail-truncated, header-preserving,
  marked `...[budget-trimmed]`) instead of evicting whole documents.
- The token budget still wins last: if every part is already at the truncation
  floor and the prompt still overflows, eviction resumes below the floor.
- Model-class caps (`small_moe = 4`) are a model-capability concern and stay
  untouched.
- **Measured at floor 12 on the 829k bed:** gold-document delivery
  **0.630 → 0.668**, **+18 / −0** needles — zero paired losses, and the map and
  final rank bases came back byte-identical per needle, so this is a pure
  delivery change ([#409](https://github.com/mbachaud/Cymatix-Context/pull/409)).
- **Graduated 0 → 12 in the same release** (the commit subject-tagged
  `[w24-floor-flip]`), gated on a cross-corpus confirm with zero paired
  delivered losses: EnronQA v2 **0.820 → 0.856** (+18/−0) and EnronQA padded
  597k **0.776 → 0.792** (+8/−0) alongside the 829k row; recall@12 / final
  recall@12 identical in every cell. `min_delivered_docs = 0` restores the
  legacy eviction-only trim byte-for-byte; the revert is one `git revert` of
  the flip commit.
- **What the receipts do not grade:** answer quality under a widened seat
  count. More documents in the window is not automatically a better answer,
  and twelve full-length documents per window costs real tokens — that lane is
  still owed.

### `[ingestion] entity_autolink_hub_cutoff` — bound the auto-link sweep

```toml
[ingestion]
entity_autolink_hub_cutoff = 200  # default since 0.9.2 (#425, closes #411); 0 = off = legacy linking
```

- Ingest-time entity auto-linking sweeps every `entity_graph` posting row of
  every probe entity before its per-insert `GROUP BY`. On hub-heavy corpora
  that is O(N²) per build: on a 289k-document EnronQA bed, `auto_link_by_entity`
  was **89.5% of writer wall time** — 148.9 ms/insert, versus 7.4 ms without
  the two MIME-header hubs.
- Above `0`, entities whose posting count exceeds the bound are dropped from
  the probe set before the `GROUP BY`. The count probe is `LIMIT`-bounded, so
  per-insert cost becomes O(n_entities × cutoff). The shipped `200` is the
  `PKI_NOISE_CUTOFF` precedent value (from the PKI tier, removed in 0.14.0). The knob shipped **off** in 0.9.1
  ([#412](https://github.com/mbachaud/Cymatix-Context/pull/412)); the flip to `200` lands in 0.9.2
  ([#425](https://github.com/mbachaud/Cymatix-Context/pull/425)) with both conditions on
  [#411](https://github.com/mbachaud/Cymatix-Context/issues/411) receipted — see the two bullets below.
- **Measured on a 500-document read-only replay at cutoff 200:** 0.53% of
  distinct entities held 56.9% of all postings; the per-link call went
  **210.5 ms → 0.62 ms (~340×)**
  ([#412](https://github.com/mbachaud/Cymatix-Context/pull/412)).
- **What the cutoff changes, and why it was gated:** which relation=5 COVER
  edges form — 4,842 → 2,867 on that bed. A store built with the cutoff on is
  not edge-identical to one built without it. Nothing reads those edges at
  query time (the W2.1 cover-walk arm was killed by its own receipt and removed
  in 0.14.0), but "inert" is not "absent" — which is why the flip waited for the retrieval-side
  measurement.
- **Flip condition 1 — retrieval null:** a paired EnronQA A/B (n=500; two beds
  differing only in the cutoff, gene-id sets identical) was null in both the
  0.9.0 and 0.9.1 configs — **0/500 per-needle delivered flips** (ledger row
  `2026-08-30-entity-hub-cutoff-retrieval-ab`, receipt
  `benchmarks/dogfood/receipts/entity_hub_cutoff_retrieval_ab_enronqa_2026-08-30.json`).
- **Flip condition 2 — the hubs survive tagger v2:** paired 500-document
  replays on content-identical 85k beds, one tagger-v1 and one tagger-v2
  (`benchmarks/dogfood/receipts/entity_hub_cutoff_reprobe_85k_taggerv1_2026-08-30.json`,
  `…_reprobe_85k_taggerv2_2026-08-31.json`, ledger row
  `2026-08-31-entity-hub-cutoff-reprobe-85k`). Tagger v2 removes 15.2% of
  distinct entities, but the natural hub population persists: at cutoff 200,
  **0.22% of entities still hold 30.1% of postings**, and the mean per-link
  call falls **4.15 → 0.42 ms**.
- **Opt out:** `entity_autolink_hub_cutoff = 0` restores byte-identical legacy
  linking. The bare `KnowledgeStore` constructor default stays `0`, and the
  bench builder reads the cutoff only from `CYMATIX_BFM_HUB_CUTOFF`.

### Wave-1 ranking defaults ([#407](https://github.com/mbachaud/Cymatix-Context/pull/407))

- `[retrieval] rrf_k` graduates **60 → 20**, tightening the rank-position
  discount so a high-ranked candidate from any single signal survives fusion.
  Set `60` to restore the Cormack 2009 default.
- `[retrieval] rerank_combinator_by_class` extends from `{multi_hop, default}`
  to **all five classifier classes**, all mapped to `eps_band`. Pass an
  explicit `{}` to restore global-combinator behavior.
- Together, on the 829k bed at n=470: delivered gold **0.555 → 0.630**,
  recall@12 **0.651 → 0.681**, paired **+18 / −4**, zero question-type
  regressions. The band also protects paraphrastic gold — the unbanded arm
  dropped semantic recall@12 0.32 → 0.16.
- Both halves ship as one commit, so the whole thing reverts with one
  `git revert`. Full context: [Pipeline](Pipeline).

### Tagger v2 ([#413](https://github.com/mbachaud/Cymatix-Context/pull/413)) — a behavior change, not a knob

- The CPU ingest tagger now rejects entities containing newlines or tabs, and
  no longer emits standard email/MIME header field names, `x-*` extension
  headers, or MIME transport artifacts as entities. It fixes the EnronQA
  entity-graph hub problem at the source.
- There is **no config knob**. The version is the module constant
  `TAGGER_VERSION` in `cymatix_context/tagger.py`, 2 since this change.
- **Comparability rule:** the tagger determines document boundaries and tags,
  so beds built under different tagger versions are **not cross-comparable**.
  Every bed built before 2026-08-30 is `tagger_version = 1`.
  `scripts/build_fixture_matrix.py` records the value in each bed's manifest
  and [`docs/benchmarks/BASELINES.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/benchmarks/BASELINES.md)
  requires matching versions for a cross-bed claim. See
  [Benchmarks and Receipts](Benchmarks-and-Receipts).
- **Tagger v3 (after 0.15.0): the same files give the same tags.** Topic tags
  that are equally frequent in a text keep the order in which they appear.
  In 0.15.0 and earlier their order was random for each process, and it also
  decided which tags were kept when a text had more than ten. Existing stores
  keep working and need no rebuild; a file gets its new tags when it is
  ingested again.

## Opt-in since 0.9.2

Every knob below ships off (or at a value that reproduces the released
behavior byte-for-byte). Releases 0.11.1, 0.11.2 and 0.11.3, and the
never-published 0.11.4 merge, each passed the 947k merged-stack witness with
0/470 per-needle differences; 0.11.0 shipped without one by owner decision,
since nothing on the retrieval or delivery path changed. **0.12.0 shipped
without a 947k witness, by owner waiver**: three of its fixes touch the
retrieval path (#537, #536, #533) and each merged on its own test-first
receipt, so treat 0.12.0 retrieval numbers as unwitnessed. See
[Roadmap and Releases](Roadmap-and-Releases).

### Full-text delivery and companions (0.10.0)

```toml
[budget]
full_text_delivery = false   # true = complete stored bodies plus same-source companions
companion_chunks = 4         # same-source chunks added after primary selection; 0 disables (0..32)
context_max_chars = 100000   # hard ceiling on serialized packet evidence
expression_tokens = 7000     # set 25000 for the full-text companion profile
```

- With `full_text_delivery = true`, `/context/packet` items carry the whole
  stored body, and up to `companion_chunks` question-ranked chunks from
  already-selected sources land in the packet's `companions` list. Primary
  scores and ordering are untouched.
- Oversized packets drop whole items (companions first) rather than clipping
  a body. This costs real downstream tokens: on the 947k ERB bed the 12 + 4
  companion profile averaged **15,917** tokens per packet against **8,345**
  for compressed delivery (1.9x).

### Matching parts (Rust version only)

```toml
[budget]
matching_parts = true   # each found file once, with the parts that match the question; false = every piece cut alike
```

- **On by default since 2026-12-27.** `/context` joins the stored pieces of each found
  file and fills `expression_tokens` with the parts that match the question. With
  `matching_parts = false`, as before and as in Python, it cuts every piece at the same
  length to fit. Text left out is marked `[...]`. A file of at most 4,000 characters
  comes whole when it fits, and rows of a table keep its head.
- It helps where files are long. On 59 EnterpriseRAG questions a model answered 33
  right instead of 25, for the same tokens; an earlier version of it had 30 instead of
  20 on 40 others. FinanceBench, whose files are single
  pages, and MultiHop-RAG gained nothing. See
  [the write-up](https://github.com/mbachaud/Cymatix-Context/blob/beta/docs/benchmarks/2026-12-26-matching-parts.md)
  and [the change of the default](https://github.com/mbachaud/Cymatix-Context/blob/beta/docs/benchmarks/2026-12-27-matching-parts-default.md).
- Where the found pieces are short, answers get longer, as unused budget is filled: 7% on
  average over 24 benchmarks, 60% at most. For shorter answers lower
  `expression_tokens`, or switch it off.
- `delivered_gene_ids` also lists neighbours whose text went along, so there can
  be more than `max_docs_per_turn`.
- `full_text_delivery = true` switches it off; a file that sets both to `true` is refused.
  `/context/packet` does not use it. The Python version does not know the key.

### Experimental migrations (0.10.0)

| Knob | Default | What `true` / the non-default does |
|---|---|---|
| `[budget] wire_format` | `"legacy"` | `"canonical"` renames owned JSON response fields to software terms across HTTP, CLI `--json` and MCP (`gene_id` → `document_id`, `do_not_answer_from_genome` → `do_not_answer_from_knowledge_store`, …). Request field names, SQL and the `/v1/*` proxy are unchanged. See [Lexicon](Lexicon) ([#417](https://github.com/mbachaud/Cymatix-Context/issues/417)) |
| `[budget] tier_seat_floor_enabled` | `true` | TIGHT and FOCUSED tier cuts also honor `min_delivered_docs` when eligible candidates exist ([#430](https://github.com/mbachaud/Cymatix-Context/issues/430)); default-on since 2026-12-02 ([#469](https://github.com/mbachaud/Cymatix-Context/issues/469)), `false` = legacy 6-seat FOCUSED cut |
| `[retrieval] harmonic_batching_enabled` | `false` | Oversized Tier-5 pools stream through connection-local temp storage instead of hitting SQLite's bind limit ([#431](https://github.com/mbachaud/Cymatix-Context/issues/431)) |

All three keep their benchmark gates open; none is a promoted default.

### `[[lanes]]`: several stores and engine builds at once (0.11.0)

```toml
[[lanes]]
name = "staging"
role = "staging"
port = 11441
genome_path = "genomes/staging/genome.db"
engine_path = "F:/path/to/a/worktree"   # serve this source tree instead of the installed package
genome_source = "snapshot:stable"       # serve a consistent copy of another lane's store
autostart = false
```

- One server serves one store. The launcher always runs the primary `stable`
  lane (from `[server] port` + `[knowledge_store] path`) and `bench` (from
  `[server] bench_*`); each `[[lanes]]` entry adds one more. Existing configs
  resolve unchanged.
- Validation rejects duplicate names or ports, shared store directories, and
  the reserved ports 11438 (launcher UI), 11440 (encoder daemon) and 8787
  (Headroom).
- `program = "path/to/cymatix-rs"` *(experimental, 0.15.0)* runs the lane
  with another server program instead of Python: `<program> serve --store ...
  --host ... --port ...`, plus `--config` when `config_path` is set. It is there
  to try the Rust version on a copy of a store. The program of 0.15.0 cannot
  ingest; one built from source after 0.15.0 can. `program`
  cannot be combined with `python_executable` or `engine_path`, and the primary
  lane cannot have one. If an enabled plugin controls access (sign-in, retrieval
  scope, audit, ingest policy), no extra lane starts, because such a program runs
  no plugins.
- `genome_source = "snapshot:<lane>"` serves an SQLite-backup copy, so a newer
  engine build never writes to a live store. A chat picks a lane with
  `cymatix mcp install --lane NAME`; `cymatix compare` diffs two lanes. See
  [CLI](CLI).

### `[sync]`: keep tracked folders fresh (0.11.0)

- An in-process worker walks `roots` every `interval_s`: new files are
  ingested, changed files re-ingested with their stale chunks
  soft-tombstoned, deleted files tombstoned. Before this, every ingest path
  left the old version of a changed file live beside the new one.
- Identical text in two tracked files is one chunk. The worker records which
  files hold each chunk, so deleting or editing one copy never hides a chunk
  the other still holds. A store synced by an older version re-ingests each
  tracked file once, throttled by `max_files_per_pass`, to record this.
- Synced documents belong to nobody, so every party finds them. If a party
  already owns the same text, sync stores an unowned copy beside it.
- Guards: a missing root is skipped, never read as "everything deleted"; if
  more than `max_delete_fraction` of tracked files vanish in one pass, the
  pass tombstones nothing until `POST /sync/rescan {"allow_mass_delete": true}`;
  `max_files_per_pass` throttles cold starts; a single-writer lease.
- State: `GET /sync/status`. Supersedes `[mem_sync]` for repo folders.

**Per-store settings and Freeze (0.11.2).** A store may carry a sidecar
`<store>.db.cymatix.json` with its own sync folders and a Freeze flag. A
store's own sync block overrides the global `[sync]` enabled / roots /
interval for that store only. Freeze opens the store read-only for knowledge
content, turns its sync off, and makes `/ingest` and `/consolidate` answer
**409**. With no sidecar nothing changes. Both are set from the dashboard's
Database panel.

### `[trace]`: packet trace (0.11.2, faster in 0.11.3, on by default from 0.13.2)

- **On by default** at the `"metadata"` level since 0.13.2
  (it was opt-in before). Set `enabled = false`, or `CYMATIX_TRACE_ENABLED`
  to anything but `1`, to write nothing.
- While on, each `/context` and `/context/packet` request
  appends one event to `packets.jsonl` under `path`, through an async writer.
  `"metadata"` holds keyed HMAC hashes, ids, ranks, scores and the verdict,
  never raw query or chunk text; `"full"` adds the raw text and is for local
  debugging only. `hash_chain` makes the file tamper-evident.
- Precedence is env > TOML > default per knob (`CYMATIX_TRACE_ENABLED`,
  `CYMATIX_TRACE_LEVEL`, `CYMATIX_TRACE_PATH`), resolved at use time like the
  OTel settings.
- Measured cost in 0.11.3: **0.19 ms p50 / 0.70 ms p95** of trace work per
  request at metadata level on the 947k store, down from 47 / 57 ms in 0.11.2.
- With the Rust program, `cymatix trace on|off|full` changes this section and
  a running Rust server follows: [CLI](CLI). `cymatix report` puts trace
  records into a file for a bug report.
- The packet id is returned whether or not tracing is on. Read-back routes and
  the id contract: [HTTP API](HTTP-API#packet-ids-and-traces). Schema:
  [`docs/specs/packet-trace-v0.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/specs/packet-trace-v0.md).

### `[ingestion]` fast-path ingest (0.13.2)

- **`tagger_impl = "rules"`** replaces the spaCy pipeline inside the CPU
  tagger with a regex and word-list tagger: no `cpu` extra, no model
  download, about 32x faster per chunk. On 0.13.1 and earlier, spaCy was the
  only tagger. Go back with `tagger_impl = "spacy"` or
  `CYMATIX_TAGGER_IMPL=spacy` (needs the `cpu` extra and `en_core_web_sm`).
  Any other value is an error: in TOML at config load; in the env var, a
  warning at load, then a `ValueError` at the first tagging.
- **The two taggers build different stores.** They write different tags,
  entities and codons (mean Jaccard against spaCy: 0.30 for entities, 0.15
  for codons, on 600 ERB chunks), and the stored `tagger_version` does not
  say which one ran. Re-ingest after switching, and record the value with any
  bed. Every published benchmark bed was built with spaCy; no retrieval
  receipt for the rules default exists yet.
- **`ingest_workers = 0`** sizes the multi-file `cymatix ingest` pool from
  the CPU count (`1` = serial, the 0.13.1 behaviour). Writes stay in one
  process in file order, so the store is the same as a serial ingest.
- **`defer_indexes = true`** drops the secondary indexes for a parallel
  `cymatix ingest` of 50 or more files and rebuilds them once at the end.
  `CYMATIX_DEFER_INDEXES=0` or `--no-defer-indexes` turns it off.
- **`build_sidecars_on_ingest = true`** builds `<db>.tagidx` and
  `<db>.tantivy` after `cymatix ingest` when the `cymatix_native` extension
  is installed, and does nothing without it. While `.tantivy` is fresh,
  queries read BM25 from it instead of SQLite FTS5; delivered recall moves
  per bed (the README board has both columns). After a later write, queries
  keep using it: documents changed since the build are hidden in it and
  searched in a small in-memory index instead, so new, edited and deleted
  documents are correct at once. Past 5,000 changed documents, or on a store
  that was already stale when it was first opened by a version with this
  change log, queries use FTS5 until the next rebuild. The tag index has no
  such overlay: after a write the tag tiers read SQL until it is rebuilt.
  `CYMATIX_BUILD_SIDECARS=0` or `--no-sidecars` skips the build;
  `CYMATIX_TANTIVY=0` keeps queries on FTS5.
- **`sidecar_refresh_quiet_s = 30.0`** (server only) rebuilds sidecars in a
  background thread once the store has had no document writes for that many
  seconds, whoever wrote: `/ingest`, MCP, `[sync]`, saved chat turns or
  another process. The tag index is rebuilt after any change (about 10 s at
  947k documents); the BM25 index only after 1,000 documents or 10% of the
  store changed (about 70 s more). It rests at least ten build times between
  builds and never creates a sidecar a store does not have. `0` turns it off,
  and so does `build_sidecars_on_ingest = false`. Turn it off when
  benchmarking a server you also write to.
- **`squeeze_tables = false`** (Rust version only). With `true`, a markdown table is
  stored with one space beside each cell instead of columns lined up with spaces.
  Turn it on for text that a PDF tool wrote, such as Docling. A table counts as one
  when it has a line of dashes below its head and every line begins with `|`. Code
  blocks, source code and all other text stay as they are. It works for
  `cymatix ingest`, `/ingest`, MCP ingest and `[sync]`.
  What is stored already does not change, and loading files again into the same store
  adds the new pieces beside the old ones: build a new store. `[sync]` replaces a
  file's pieces only once the file changes.
- `ingest_workers`, `defer_indexes` and the build after ingest apply only to
  the `cymatix ingest` CLI, once per run.
  Server `/ingest`, MCP ingest and `[sync]` use `tagger_impl` only.

### `[retrieval]` BM25-dominant fusion and coverage rerank (0.13.2)

These came in with [#599](https://github.com/mbachaud/Cymatix-Context/pull/599)
and [#602](https://github.com/mbachaud/Cymatix-Context/pull/602). They change
rankings on every store, so receipts taken on 0.13.1 and earlier are not
comparable without a rerun. The coverage rerank's ten-bed board is in the
CHANGELOG entry that added it (ERB 947k gold delivered .666 → .692, one bed
lost). The fusion weights and the raw-query BM25 terms cite a 10-bed probe and
an ERB 947k gain in their commit messages; those receipts are not linked from
the repo yet.

- **BM25 dominates the fusion.** `fts5_weight = 12.0` (was 3.0),
  `tag_exact_weight = 1.0` (was 3.0), `tag_prefix_weight = 0.5` (was 1.5) and
  `lex_anchor_weight = 0.75` (was 1.5). Set the old values in `[retrieval]` to
  go back.
- **BM25 terms come from the raw query text**, deduplicated (#602, not a
  config key). Terms the keyword extractor used to drop now reach FTS, so some
  queries that used to return nothing now deliver.
- **Model-free coverage rerank is on** (experimental): `rerank_enabled = true`
  with `rerank_model = "coverage"`. The #341 pre-cap rerank stage scores the
  head of the fused list by how much of the query (IDF-weighted) each
  candidate's full text covers, plus its fused position; no model loads, and
  the Rust kernel runs it when `cymatix_native` has it. On 0.13.1 and earlier
  the stage was off. Turn it off with `rerank_enabled = false`, or name a
  cross-encoder in `rerank_model` to get the old neural rerank.
- **Long-query FTS5 escape (opt-in).** With
  `long_query_fts5_fallback = true` and `long_query_fts5_min_terms = 10`, a
  query with 10 or more BM25 terms reads SQLite FTS5 even while a fresh
  `.tantivy` sidecar exists. FTS5 uses SQLite's default tokenizer (no
  stemming); what differs is its text, which also holds each document's
  source path and tags. Off by default since 2026-12-06: on the lean ERB
  947k bed it fired on 452 of 470 questions and raised p50 from 150 ms to
  3,119 ms at 10 workers, while turning it off cost a net 3 delivered
  needles (+7/−10). It only matters on stores that have
  the sidecar. `CYMATIX_SHORTLIST_RESCUE_MIN_TERMS` and
  `CYMATIX_SHORTLIST_RESCUE_FTS5_FALLBACK` override the two keys.
- **How packets rank (Rust version only).** `packet_combinator = "eps_band"`, the default
  since 2026-12-27, lets boosts for a word in the file path, for tags and for recent
  use decide only between nearly equal matches in `/context/packet`, as in
  `/context`. Before, they were added to the match and outweighed it. On 24
  benchmarks 57.7% instead of 54.4% of the packets hold a right piece; SWE-bench,
  FinanceBench and CodeRAG docs lose a few. With `learn_from_questions = true`, stores
  where a few documents answer most questions can also lose after heavy use. **The way back:**

  ```toml
  [retrieval]
  packet_combinator = "additive"
  ```

  It takes the names `rerank_combinator` takes; `""` follows that setting. A profile
  can set it. `/context`, `/fingerprint` and `/debug/preview` do not read it. The Python
  version does not know the key. See
  [the write-up](https://github.com/mbachaud/Cymatix-Context/blob/beta/docs/benchmarks/2026-12-27-packet-ranking.md).
- **Fiscal years (Rust version only, off).** With `fiscal_year_terms = true` a
  question for `FY2018`, `FY'18` or `FY18` also searches for `2018`, which is what
  filings print. On FinanceBench 35 instead of 25 of 150 questions got a right page.
  Only capital `FY` counts. The Python version does not know the key.
- **The filing a question names (Rust version only, off).** With
  `filing_search_enabled = true`, a question that gives both the owner and the year of a
  folder (`Best Buy` and `FY2024` for `BESTBUY_2024Q2_10Q/`) also ranks the pieces of
  that folder among themselves, and they join the result. The names are those of the
  folders in the store; no list of companies is kept. A question that fits no folder, or
  more than eight, is answered as before. FinanceBench: 53 instead of 24 of 150
  questions got a right page, and 134 instead of 119 with `rephrasings`. This is not
  the Python version's `filing_scope_enabled`, which leaves out all other folders.
- **Learning from questions (Rust version only, off).** With
  `learn_from_questions = true` each question marks the documents it found as used
  and links them with each other. Recent use and links count when the next question
  is ranked, so the same question can get another answer later. The Python version
  always does this. Off, questions are still logged, and what the store learned
  before still counts. `cymatix query --learn` learns whatever the setting says; a
  request with `read_only: true` never does. Saving chats is another matter: the
  environment variable `CYMATIX_DISABLE_LEARN=1` stops that. Answers can still
  change when documents do, with a session, which leaves out what it was sent and
  follows its topic, and with time: documents of the last two days rank a little
  higher.
- **A long query's title counts extra (from 0.14.2, #620).** For a multi-line
  query with at least `query_title_min_terms = 24` distinct search terms, such
  as a pasted bug report, the first line's BM25 score is added again, times
  `query_title_weight = 3.0`, so the body does not drown it out. The first
  line needs at least three search terms and at most half of the query's.
  After 0.15.0 it must also read like a title. A first line of more than 20
  words is a paragraph and gets no extra weight, and neither does a sentence
  that starts with I, we, you, please, hi or hello and ends in a full stop,
  such as "I will use the programming language pony."; 0.14.2 to 0.15.0
  boosted those too (`BASELINES.md` row `2026-12-24-title-lines-only`).
  Other queries are unaffected. Set the weight to 0 to turn it off; see
  `docs/benchmarks/BASELINES.md` row `2026-12-11-query-title-weight`.
- **New Tantivy sidecars use the v2 schema.** `tantivy_schema = "v2"` builds
  three fields: `body_exact` (as v1), `body_stem` (English stemmer) and `meta`
  (gene id plus source path parts), weighted at query time by
  `tantivy_exact_boost` / `tantivy_stem_boost` / `tantivy_meta_boost`
  (1.0 / 1.0 / 1.0). The schema is read when a sidecar is built; a search
  reads it from the index, so an existing v1 sidecar keeps serving v1 until it
  is rebuilt. It needs the ABI 10 native extension. On the 10-bed board with
  the long-query escape off, v2 delivered +160/−42 over 7,039 questions
  (9 beds up or flat, enronqa_padded −2; lean ERB 947k .726 → .762) at the
  first, ERB-tuned boosts 1.0 / 0.35 / 0.5; see `docs/benchmarks/BASELINES.md`
  row `2026-12-07-tantivy-v2-board`. A per-bed boost sweep on the same beds
  then moved the default to equal weights: delivered +122/−33 against
  1.0 / 0.35 / 0.5, no bed net-negative, lean ERB .762 → .770 (+9/−5), raw
  search latency unchanged (row `2026-12-07-tantivy-v2-boosts`). Raising
  `tantivy_meta_boost` further (2.0) helps code and file-path stores
  (CodeRAG docs, MULoc, SWE-bench) but cost lean ERB 36 questions, so it is
  a per-store choice. Set `tantivy_schema = "v1"` and rebuild to go back.
- **Two opt-ins, off by default:** `[retrieval] filing_scope_enabled` (a
  parent-folder entity and period pre-filter for filing or table corpora such
  as FinanceBench; `CYMATIX_FILING_SCOPE=1` also turns it on) and
  `[budget] tight_packet_enabled` (cuts the 12-document packet to 1 document
  on a sharp winner, 2 on a moderate one, and 0 when no candidate covers the
  query; `CYMATIX_TIGHT_PACKET=1` also turns it on).

### `[context] freshness_basis`: verify on the source (0.11.2)

- `"clock"` (default) decays freshness by age since last verification, so a
  static store turns all-stale about 15 days after ingest, and a source this
  machine cannot find reads as stale. On the 947k ERB bed that forced 470/470
  queries to `miss(stale)`.
- `"source"` asks the source instead: unchanged on disk = verified, changed =
  needs refresh, not on this disk = unknown (`stale_risk` for ordinary
  tasks), not stale. Any other value logs a warning and falls back to
  `"clock"`. See [Agent Contract](Agent-Contract).

### `[know] self_calibrate`: a store finds out by itself (Rust version only, off)

- **It does not keep 85% on every store.** On 34 stores it had never seen, what it
  called known was under 85% right on 6 of them on `/context` and on 8 on
  `/context/packet`. The worst, CoIR apps, was 5% right on 11% of its questions.
  The best match can stand out and still be wrong, and a store cannot see that.
  Check it as described next, or use `require_marks` below.
- **Every `know` it gives says `"basis": "estimated"`,** and so do the advice for agents
  and a note in the packet: nobody has checked it. A program that reads only `found`
  cannot tell it from a checked one.
- **Check it with about 30 answers.** `cymatix marks check` shows answers the store called
  known, 10 at a time; mark them with `right`, `wrong` or `unsure`. From 10 on, the
  estimate goes silent when the marks make it less than 70% likely that 80% of what
  it calls known is right, for `/context` and packets each on its own. More marks
  can bring it back. A check that goes well changes nothing: the answers were chosen
  because the store knew them, so they stay an estimate.
- 30 marks on random questions (`cymatix marks draw`) that speak clearly against it
  silence it as well. Where these are good enough for the strict rule below, the `know` says
  `"basis": "checked"`.
- When the store calibrates itself again, the marks are looked at again. Only answers the
  new estimate still calls known count for the check, and one that now holds documents nobody
  judged counts as wrong until it is marked again. With fewer than 10 left the
  store has not been checked.
- With `self_calibrate = true` a store estimates when its best match can be
  trusted. It needs no right answers and no language model, only 200 questions it
  was asked. It takes the newest 500 from its question log and, for
  `/context/packet`, from memory.
- It looks at every question again without the best match and its copies. If such
  answers look as good as the real ones, it never says `know`. Otherwise it says
  `know` where it expects about 85% to be right, and at most 15% of the answers without
  their best match would get there.
- Many stores cannot tell. Of 24 benchmark stores, 5 said `know` for 10% or more of
  their `/context` questions; 84% to 100% of those were right. One missed the
  target: SWE-bench, 72% right on 6% of its questions. A store that is mostly asked
  about things it does not have reaches 70% to 80%.
- Each store, so each lane, has its own: `<store>.know.json` holds numbers only, no
  question and no text. A `--read-only` server keeps it in memory. It is made again
  when the settings of the search or the program change, when the store has 10% more
  or fewer documents, and when there are twice as many questions.
- The calibration leaves out what the store learned from questions, such as which
  documents were used together. Answers still use it.
- A background thread does it and rests twice as long as it works.
- `GET /admin/config-dump` shows it under `know_calibration`: `cut` is `null` for a
  store that cannot tell.
- It needs the full-text index beside the store. A request with a
  `retrieval_profile`, or from somebody who may see only a part of the store, is
  judged as before.
- With `rephrasings` the verdict goes by what the question finds by itself, and that
  best match has to be in the answer. When it finds nothing there is no `know`.
- Only a `miss` with the reason `sparse` can become a `know`. A changed, replaced or
  missing source still wins, so a store without its source files needs
  `[context] freshness_basis = "source"`. Documents, order and text never change.
- Numbers: `docs/benchmarks/2026-12-26-know-self-calibration.md`, `-round-2.md`,
  `-marks.md` and `-no-marks.md`.

### `[know] require_marks`: people say which answers were right (Rust version only, off)

- With `require_marks = true` a store says `know` only because of answers somebody marked, from 30 marks on, and the
  `know` says `"basis": "checked"`. Before
  that it never does, whatever the other `[know]` settings are. It includes the calibration of `self_calibrate`, so it
  needs the same 200 questions and the full-text index.
- It aims at 85% right, with a probability of 90%. In a test on 12 stores it had not seen, with the benchmark's
  labels as marks, 97% of what it called known was right after 30 marks and 92% after 100. A store
  whose answers are mostly wrong stays silent for good. Marks that are wrong themselves make it quieter.
- **Thirty marks are the least.** In five live servers three cases of ten said `know` after 30 and four after 100.
  Numbers: `docs/benchmarks/2026-12-26-know-marks.md`.
- **Mark with** `cymatix marks draw`, then `cymatix marks right <question> <document>...`, `wrong <question>` or
  `unsure <question>`; `undo` takes one back and `status` shows how far you are. They ask the running server, which
  does it at `/admin/know/marks` ([HTTP API](HTTP-API)). A person should judge, not the agent that got the answer.
- `draw` picks up to 10 questions from the question log at random, with the documents of both kinds of
  answers. The next ones come when these are all marked, and a draw counts only then: leaving out the hard ones
  would make the store look good. `unsure` counts as wrong.
- Over HTTP you can also mark a question you choose. Such marks are kept apart and do not count, because chosen questions
  say nothing about the others. One that is drawn later counts from then on.
- Marks lie in the store, in the table `know_marks`, which is made with the first draw. They hold the question, the
  ids of the documents and the verdict. The newest 200 count.
- **When answers change,** an answer stays right while it holds a document you named, and wrong while it holds only documents
  you were shown. An id is made from the text, so a changed text is a new document. What the store learned from questions is left out
  here, so documents it brings along because of that open nothing. Otherwise the question is open again,
  counts as wrong until you mark it, and `draw` shows it first. The store checks this when it calibrates itself again
  (see above), when a mark changes, and when a document you named is gone.
- A frozen or read-only store takes no marks but uses those it has. Who may see only a part of the store can
  neither mark nor read marks.

### `[know] model = "lanes"`: a dense-free know confidence (0.11.1-0.11.2)

- `"legacy"` (default) is the shipped 5-feature logistic. `"lanes"` scores
  inputs every query has (score shape, `coordinate_confidence`, lane
  agreement), each with a missing indicator. The gates before confidence are
  unchanged.
- Fit it with `scripts/fit_know_lanes.py` (writes a `[know]` block, never
  edits `cymatix.toml`), then calibrate per store with
  `scripts/calibrate_know_store.py`, which writes `lanes_platt_a` /
  `lanes_platt_b` and an `emit_floor`, or refuses when held-out precision
  misses the target. `lanes_ce_model` (empty = off) adds cross-encoder
  features at one CE call per query.
- It stays opt-in: calibration does not transfer across corpora yet. Numbers
  and caveats: [Agent Contract](Agent-Contract#the-confidence-honesty-block).

### New in 0.11.4 (first published in 0.12.0)

0.11.4 was merged to `master` on 2026-10-26 but never tagged or published to
PyPI. Its contents shipped inside 0.12.0, so these knobs need a 0.12.0
install; a 0.11.3 install does not act on them.

**`[system_one]`: an external packet judge (experimental).**

```toml
[system_one]
enabled = false                   # true = 2 provider calls per /context/packet
url = "https://api.typesafe.ai/v1/systemone"
model = "jev-latest"
api_key_env = "TYPESAFE_API_KEY"  # the variable's name; the key is never read from TOML
know_threshold = 0.5
rerank_items = false              # true = 1 more call per item, reorders inside each bucket
max_item_chars = 8000
```

- When on, `/context/packet` gains a `system_one` block. Items are never
  dropped or moved across buckets, and know/miss is unchanged. A provider
  failure yields `{"available": false}`.
- **Privacy:** the query and each item's text go to `url`.
- `timeout_s` (30) and `min_interval_s` (0.3) bound the calls. Receipts:
  [Benchmarks and Receipts](Benchmarks-and-Receipts).

**Char-basis caps for small chunks (experimental).**

| Knob | Default | What a non-zero value does |
|---|---|---|
| `[budget] tier_tight_chars` / `tier_focused_chars` | `0` | The TIGHT / FOCUSED cut keeps ranked candidates while their content fits this many characters, instead of 3 / 6 documents. 4500 / 9000 reproduce the legacy cuts on 4000-char beds |
| `[budget] classifier_cap_ref_chars` | `0` | The classifier's per-class seat cap (2 / 5 / 6 / 8) becomes seats × N characters, never fewer than the legacy seats |

These matter only on beds chunked smaller than the default (the bench
builder's `CYMATIX_BFM_CHUNK_CHARS`). The c580 vs c4000 results, and why they
are not a default-flip receipt, are on
[Benchmarks and Receipts](Benchmarks-and-Receipts).

**Also in 0.11.4:**

- `[retrieval] dense_model = "google/embeddinggemma-2"` loads EmbeddingGemma 2
  text-only, with `dense_embedding_dim` 768 / 512 / 256 / 128. Install with
  `pip install "cymatix-context[gemma]"`. Dense stays off and BGE-M3 stays
  the default model. *(Removed in 0.14.0 with the whole dense path, the
  `gemma` extra included, #593.)*
- `[knowledge_store] cover_index_autobuild` *(legacy `[genome]`)* (default **`true`**) builds the
  `idx_genes_id_chromatin` and `idx_genes_authority` covering indexes in a
  background thread after a writable open of a store with 50k+ rows that
  lacks either. At 947k they hold the write lock for about 38 s and 106 s;
  readers are not blocked. `false` or
  `CYMATIX_COVER_INDEX_AUTOBUILD=0` turns it off, and
  `scripts/migrate_genes_cover_index.py` builds them explicitly. Results are
  identical with or without the indexes.

### `[plugins]`: optional add-ons (0.12.0)

```toml
[plugins]
enabled = true     # false = no discovery at all; nothing is imported
disabled = []      # plugin names to skip (reported as skipped)
required = []      # after 0.15.0: the server does not start without these
dir = ""           # "" = <user data dir>/cymatix/plugins
account_base = "https://cymatix.tech"   # from 0.14.1: Plugins page account service
```

- Add-ons come from installed packages (entry-point group
  `cymatix.plugins`) and from the plugin directory. They can add CLI
  commands, supervised services, launcher routes and panels, and tray menu
  items ([#542](https://github.com/mbachaud/Cymatix-Context/pull/542)).
  Core behaves the same with none installed, and retrieval is unchanged.
- **Directory plugins load only when signed.** Set
  `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1` to load unsigned ones. An exception in a
  plugin hook disables that plugin for the process and never affects core.
- **`required` is for plugins that control access.** Without it, deleting
  such a plugin's folder leaves a server that lets everybody in. With it, the
  server stops with an error that names the plugin and why it does not run.
- `cymatix plugins list` shows each plugin's source, signature check and
  status (see [CLI](CLI)). The launcher serves `GET /api/plugins` and
  `POST /api/plugins/{name}/actions/{id}`; the action route requires the
  header `X-Cymatix-Action: 1` and a loopback `Host`.
- Both trays (Python and Electron) show plugin menu items. A loaded plugin
  that reports a warn or error status turns a green tray icon amber, never
  red.

#### The Plugins page (from 0.14.1)

The launcher dashboard has a **Plugins** tab (the desktop tray also has a
**Plugins…** entry). It lists what `cymatix plugins list` shows, enables
and disables plugins by editing `disabled` in the `cymatix.toml` the
launcher reads (`CYMATIX_CONFIG`, else `./cymatix.toml`), and installs,
updates and uninstalls directory plugins. Plugins are discovered when the
launcher starts, so every change waits for a restart: the desktop app shows
a **Restart to apply** button that restarts the engine; under the headless
or browser launcher, restart `cymatix-launcher` yourself.

- **Signing in is optional.** Core works fully without it. A sign-in is a
  device flow against `account_base`: the page shows a code, opens the
  verify page in your browser, and polls until you approve. The account
  token is stored only in the OS keyring (service `cymatix`, key
  `account-token`), never in `cymatix.toml` or the logs. Sign-in needs the
  `keyring` package (in the `launcher` and `plugins` extras from 0.14.1)
  and a real OS keyring; without one the page says so and everything else
  still works.
- **Available** lists `{account_base}/api/plugins/catalog` (fetched with no
  credentials, cached ten minutes). A plugin that needs Pro shows *Sign in*
  when signed out, *Install* when signed in, and *Get Pro* once a download
  is refused with `no_entitlement`.
- **Install verifies before it unpacks.** The bundle is unpacked into a
  staging folder next to the plugin directory and checked with the same
  signature and file-hash code the loader runs (signed manifest, every file
  under `src/` listed and matching, no symlinks or path traversal, manifest
  name and version matching the request). Only then is it renamed into the
  plugin directory. A refused bundle leaves the plugin directory untouched.
  A signature is always required here; `CYMATIX_ALLOW_UNSIGNED_PLUGINS`
  does not apply. A plugin installed with pip shows *Installed with pip*
  and is updated or removed with pip.
- `account_base` must be `https://`, or plain `http://` to `localhost` /
  `127.0.0.1` for development. Any other value turns sign-in and the
  catalog off (the page shows why); core is unaffected.
- Launcher routes, all under `/api/plugin-manager/`: `GET state`,
  `GET catalog[?refresh=1]`, `POST account/signin/start`,
  `POST account/signin/poll`, `POST account/signin/cancel`,
  `POST account/signout`, `POST plugins/{name}/{enable|disable|install|update|uninstall}`.
  Every route needs a loopback client address and a loopback `Host`; every
  `POST` also needs `X-Cymatix-Action: 1`. The same holds for
  `/api/plugins/*`, for plugin panels on the dashboard and for the Benchmark
  tab's `/api/bench/*`. So a launcher started with a non-loopback `--host`
  serves its core dashboard to other machines but never its plugin or
  benchmark routes, even when `CYMATIX_LAUNCHER_TOKEN` is set and the caller
  sends it.

### `[retrieval_profiles.<name>]`: per-request retrieval profiles (experimental)

```toml
[retrieval_profiles.default]           # shipped; always exists, sets nothing
description = "shipped defaults (no override)"

[retrieval_profiles.mine]               # your own (none tuned ship yet)
description = "when to use it"
# <allowlisted key> = <value>
```

- A caller names a profile with `retrieval_profile` on `POST /context`,
  `POST /context/packet` (see [HTTP API](HTTP-API)) or the MCP tools
  `cymatix_context`, `cymatix_document_query` and `cymatix_context_packet`.
  That one request runs with the profile's values on the same store and
  Tantivy sidecar: no re-ingest, no restart. Every other request, including
  one running at the same moment, keeps the configured values. Naming
  nothing, `""` or `"default"` takes the unchanged path; an unknown name
  returns 400 with the allowed names.
- Keys are flat. Only query-time keys are accepted:
  - `[retrieval]`: `rrf_k`, `fts5_weight`, `tag_exact_weight`,
    `tag_prefix_weight`, `lex_anchor_weight`, `harmonic_weight`,
    `entity_graph_weight`, `fts5_candidate_depth`, `filing_scope_enabled`,
    `long_query_fts5_fallback`, `long_query_fts5_min_terms`,
    `query_title_weight`, `query_title_min_terms`,
    `rerank_enabled`, `rerank_depth`, `rerank_model`, `rerank_pair_text`,
    `rerank_cascade_depths`, `rerank_cascade_tau`, `rerank_combinator`,
    `rerank_band_delta`, `rerank_tier_weight`, `rerank_enabled_by_class`,
    `rerank_combinator_by_class`, `tantivy_exact_boost`,
    `tantivy_stem_boost`, `tantivy_meta_boost`, and in the Rust version
    `packet_combinator`.
  - `[budget]`: `max_genes_per_turn`, `expression_tokens`,
    `min_delivered_docs`, `tier_seat_floor_enabled`, `tight_packet_enabled`.
- Anything else fails the config load: unknown keys, `[ingestion]` keys,
  `tantivy_schema` (read when the sidecar is built), and `[retrieval]` keys
  bound once when the store opens (dense, SPLADE, `fusion_mode`, ...).
  Values are type-checked and run through the same validation as their
  section. `default` cannot set knobs.
- The rerank `*_by_class` maps win over `rerank_enabled` /
  `rerank_combinator` for the classes they name (the shipped
  `rerank_combinator_by_class` names all five), so a profile that wants a
  different combinator sets `rerank_combinator_by_class`.
- Session delivery: documents delivered under a named profile are elided only
  against that profile's own earlier deliveries (the register key is
  `<session_id>@profile:<name>`). A retry under another profile therefore
  gets its documents in full, and `GET /session/{id}/manifest` lists only the
  untagged deliveries.
- How it works: the profile is held in a per-thread context variable; the
  store and the context manager read their query-time values through it, so
  no shared state is written. Responses echo `retrieval_profile` when one was
  named.

## Security knobs

A loopback bind is **not** authentication — any process on the same host can
reach the port. Three knobs harden the surface; two are opt-in, one is now on
by default.

```toml
[server]
admin_token = "your-secret"              # 401s /admin/*, /ingest, /consolidate, /sync/rescan, /trace/* without the bearer
swap_db_roots = ["F:/cymatix/genomes"]   # 403s /admin/swap-db targets outside these roots

[budget]
neutralize_control_tags = true           # default since 2026-08-19 (#351) — set false to opt out
```

- **`admin_token`** (default `""` = no auth). When non-empty, every `/admin/*`
  route plus `/ingest`, `/consolidate`, `POST /sync/rescan` and the `/trace/*`
  routes demands `Authorization: Bearer <token>` and returns 401 otherwise.
  Read-only routes (`/stats`, `/health`, `/context`, `/sync/status`, …) stay
  open. The MCP proxy and `cymatix compare` send `$CYMATIX_ADMIN_TOKEN` as
  that bearer (0.11.0; ingest through MCP used to 401 when a token was set).
- **`swap_db_roots`** (default `[]` = unrestricted). When non-empty,
  `POST /admin/swap-db` only opens `.db` paths that resolve under one of the
  listed roots; anything else is rejected 403 before a store is opened. A root
  on a different drive than the target never matches.
- **`neutralize_control_tags`** (default `true` since 2026-08-19,
  [#351](https://github.com/mbachaud/Cymatix-Context/issues/351)). The assembly
  loop escapes a content-sourced `<cymatix:` to `&lt;cymatix:` so an ingested
  document cannot forge the genuine `<cymatix:no_match/>` / `<cymatix:slate>`
  control tags that downstream agents trust. The genuine no-match tag is
  emitted on a separate branch and is never escaped. The flip was
  receipt-gated: the escape runs strictly after retrieval, fusion, and rank
  publication, and the 141-needle 100k-carve A/B measured the delivered basis
  and **141/141 assembled windows byte-identical** across arms. Set `false` and
  documents legitimately containing the literal `<cymatix:` string ship
  verbatim.
  **Scope limit:** this closes control-tag forgery only. General indirect
  prompt injection through document text is inherent to context injection and
  is not addressed.
- **Startup warning.** When `[server] host` is non-loopback (not `127.0.0.1` /
  `localhost` / `::1`) while `admin_token` is empty, the app logs a prominent
  `NETWORK-EXPOSED ADMIN SURFACE` warning at startup. Warning only — the bind
  is honored unchanged.

## Environment variables

All process-level overrides use the `CYMATIX_` prefix and beat the TOML file.

| Variable | Overrides |
|---|---|
| `CYMATIX_CONFIG` | Path to the TOML file (default `./cymatix.toml`) |
| `CYMATIX_STORE_PATH` *(legacy `CYMATIX_GENOME_PATH`, which wins on conflict)* | `[knowledge_store] path`. `:memory:` for ephemeral runs |
| `CYMATIX_SERVER_PORT` | `[server] port` (read since 0.11.0; a non-integer value logs a warning and is ignored) |
| `CYMATIX_SERVER_UPSTREAM` / `CYMATIX_SERVER_UPSTREAM_TIMEOUT` | `[server] upstream` / `upstream_timeout` |
| `CYMATIX_HARDWARE_DEVICE` | One-shot device pin (`auto`/`cuda`/`rocm`/`mps`/`cpu`), consumed by `hardware.init_from_config()` |
| `CYMATIX_DEVICE` | Legacy: a hardware device name pins the device (unless `CYMATIX_HARDWARE_DEVICE` is set); any other value is the party name (unless `CYMATIX_PARTY_ID` is set). Never both |
| `CYMATIX_PARTY_ID` | `[session] default_party_id` (read by the loader since 2026-12-21), and the first source of the party name for attribution |
| `CYMATIX_USE_SHARDS`, `CYMATIX_SHARD_WORKERS`, `CYMATIX_SHARD_FETCH_FACTOR`, `CYMATIX_SHARD_COACT_RESERVE` | Sharded read-path routing and fan-out. Inert in blob mode |
| `CYMATIX_FILENAME_ANCHOR_ENABLED` | `[retrieval] filename_anchor_enabled` |
| `CYMATIX_ABSTAIN_DISABLE` | Forces `[budget] abstain_enabled` off without a redeploy |
| `CYMATIX_ENCODER_URL` | `[encoder_daemon] url` |
| `CYMATIX_BENCH_ENABLED` | `[server] bench_enabled` |
| `CYMATIX_HEADROOM_ROUTE_UPSTREAM_AUTO` | `[headroom] route_upstream`, per launch |
| `CYMATIX_MCP_FULL` | Exposes the full MCP tool surface — see [MCP and IDE Integration](MCP-and-IDE-Integration) |
| `CYMATIX_OTEL_*` | `[telemetry]` — see the precedence note below |
| `CYMATIX_TRACE_ENABLED`, `CYMATIX_TRACE_LEVEL`, `CYMATIX_TRACE_PATH` | `[trace] enabled` / `level` / `path`, resolved at use time like the OTel set |
| `CYMATIX_TAGGER_IMPL` | `[ingestion] tagger_impl` (`rules` / `spacy`) |
| `CYMATIX_DEFER_INDEXES`, `CYMATIX_BUILD_SIDECARS` | `[ingestion] defer_indexes` / `build_sidecars_on_ingest`; `0`, `false`, `off` or `no` turns it off |
| `CYMATIX_TAGIDX`, `CYMATIX_TANTIVY` | Query time: `0` stops queries reading the `.tagidx` / `.tantivy` sidecar |
| `CYMATIX_ADMIN_TOKEN` | Client side, not a server override: the bearer the MCP proxy and `cymatix compare` send. The server reads `[server] admin_token` |
| `CYMATIX_MCP_HTTP_TOKEN` | Optional bearer for `cymatix mcp serve --http` (0.12.0): when set, a request without `Authorization: Bearer <token>` gets 401 |
| `CYMATIX_MCP_ALLOW_NON_LOOPBACK`, `CYMATIX_MCP_FORWARD_AUTH` | Non-loopback `cymatix mcp serve --http` binds need `CYMATIX_MCP_ALLOW_NON_LOOPBACK=1` plus `CYMATIX_MCP_HTTP_TOKEN` or `CYMATIX_MCP_FORWARD_AUTH=1`. Forward-auth passes the caller's bearer to the upstream cymatix server, which validates it. Without a local token, a non-loopback forward-auth listener starts only if the upstream answers 401/403 to an unauthenticated `GET /stats` ([#618](https://github.com/mbachaud/Cymatix-Context/issues/618)) |
| `CYMATIX_TEST_NOW`, `CYMATIX_MATH=loops`, `CYMATIX_STAGE_DUMP=1` | Testing only, for comparing engines: freeze the query clock (Unix seconds), score with portable arithmetic instead of numpy, and allow a request with `"stage_dump": true` to get every retrieval stage back. Leave them unset in normal use. A dump exposes document ids and scores, and a server that requires sign-in never returns one |
| `CYMATIX_ALLOW_UNSIGNED_PLUGINS` | `1` loads unsigned directory plugins (0.12.0); otherwise only signed ones load |
| `CYMATIX_LAUNCHER_UPDATE_CHECK` | `1` (or `true` / `yes` / `on`) turns on the launcher's PyPI update check. **Off by default since 0.12.0** ([#481](https://github.com/mbachaud/Cymatix-Context/issues/481)); before, it was on unless set to `0` |

**The OTel rule is env-wins in both directions.** `CYMATIX_OTEL_ENABLED=0`
silences a `[telemetry] enabled = true`, and the tray launcher's auto-export of
`CYMATIX_OTEL_ENABLED=1` beats a `[telemetry] enabled = false` once the
observability stack's collector port is up. Resolution happens in
`otel.resolve_telemetry_settings()`, not in the TOML loader. See
[Observability](Observability).

```bash
CYMATIX_STORE_PATH=genomes/dogfood/genome.db cymatix-server
CYMATIX_OTEL_ENABLED=1 CYMATIX_OTEL_ENDPOINT=localhost:4317 cymatix-server
```

## When a change takes effect

- **Restart required** for most of the surface: `[compressor]`, `[hardware]`,
  `[server]`, `[knowledge_store]`, `[ingestion]`, `[cymatics]`, `[classifier]`,
  `[plr]`, `[abstain]`, `[mem_sync]`, `[sync]`, `[trace]`, `[synonyms]`,
  `[vault]`, `[headroom]`, the `[budget]` token caps, and the `[retrieval]`
  weights and mode. `[[lanes]]` is read by the launcher, so it needs a
  launcher restart.
- **`POST /admin/reload`** re-reads the file but keeps the running values of
  `[budget] wire_format` and `[retrieval] harmonic_batching_enabled`, which
  are installed at startup; a changed value is listed under
  `restart_required` in its response.
- **Read per `cymatix ingest` run:** `[ingestion] ingest_workers`,
  `defer_indexes`, `build_sidecars_on_ingest`.
- **Read per request:** `[budget] foveated_alpha` / `foveated_c_min` /
  `foveated_base_chars` (`[retrieval] fusion_mode` and `ann_threshold_mode`
  were too, until they were removed in 0.14.0, #593).
- **`POST /admin/refresh`** invalidates the retrieval-layer caches and the
  `[know]` calibration table. That route is one of the ones `admin_token`
  gates.
- When in doubt, restart. The hot-reload paths exist for the highest-churn
  knobs, not as a general contract.

*A note on names in code blocks: the shipped `cymatix.toml` on disk still uses
the legacy spellings (`[ribosome]`, `[genome]`, `genome.db`,
`max_genes_per_turn`), and this page reproduces them verbatim where it quotes
the file. Renaming the on-disk file and the SQL columns is a tracked Tier-3
change, deliberately not taken because it breaks every existing store and
consumer. The opt-in `[budget] wire_format = "canonical"` (0.10.0) renames
JSON response fields only; SQL and persistence are unchanged. See
[Lexicon](Lexicon).*

## Go deeper

- [`docs/config-reference.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/config-reference.md) — the canonical per-key reference: type, default, and the rationale for every knob, plus loading order and hot-reload semantics
- [`cymatix.toml`](https://github.com/mbachaud/Cymatix-Context/blob/master/cymatix.toml) — the shipped file, with the flip receipts written inline as comments
- [`docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md) — the four-scale receipts behind the dense and SPLADE flips
- [`CHANGELOG.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/CHANGELOG.md) — every default flip with its receipt path and disclosure
- [`docs/operator-runbooks.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/operator-runbooks.md) — backfill and calibration procedures with timings
- Next: [Retrieval Dimensions](Retrieval-Dimensions) · [HTTP API](HTTP-API) · [Benchmarks and Receipts](Benchmarks-and-Receipts) · [Observability](Observability)
