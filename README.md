# Cymatix Context

[![Website](https://img.shields.io/badge/website-cymatix.tech-ff9f43.svg)](https://cymatix.tech)
[![Discord](https://img.shields.io/badge/discord-join-5865F2.svg?logo=discord&logoColor=white)](https://discord.gg/pX7x7pA3Da)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![PyPI version](https://img.shields.io/pypi/v/cymatix-context.svg)](https://pypi.org/project/cymatix-context/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Tests: 5,900+](https://img.shields.io/badge/tests-5%2C900%2B-brightgreen.svg)](tests/)
[![Release: v0.14](https://img.shields.io/badge/release-v0.14-ff9f43.svg)](CHANGELOG.md)

> **Same query, same answer: deterministic RAG for agents.** Retrieves,
> weighs, and compresses your codebase and documents into a context window —
> without a single LLM call on the retrieval path.

One SQLite knowledge store on your own machine, a seven-stage pipeline, and an explicit `know` / `miss` contract on every response, so an agent can tell grounded context from a miss instead of guessing. *The engine's namesake cymatics stage — an MD5-binned 256-dimensional term spectrum — is a candidate-reordering signal that has **not yet been isolated** against hashed bag-of-words or random-bin controls; treat it as an experimental cheap feature, not a proven one.*

## Get started

Python 3.11+. The core install is dependency-light (FastAPI + SQLite, no torch, no model download) and tags with the fast rules-based ingest tagger out of the box. Everything else is opt-in; see [Dependencies](#dependencies). GPU detection and three worked workflows: [Getting Started](https://github.com/mbachaud/Cymatix-Context/wiki/Getting-Started) · [docs/SETUP.md](docs/SETUP.md).

```bash
pip install "cymatix-context[mcp]"                   # fast rules tagger + MCP, no torch or spaCy

cymatix ingest path/to/your/project/ --recursive     # 1. build the store (+ Rust sidecars if installed)
cymatix query "how does the splice step work?"       # 2. ask it — no server
cymatix packet "edit the splice step" --task-type edit --json   # 3. agent bundle
cymatix-server                                       # 4. proxy on 127.0.0.1:11437
```

On 0.13.1 and earlier, spaCy is the only tagger and ingest fails without it: install `cymatix-context[cpu,mcp]` and run `python -m spacy download en_core_web_sm`.

## Dependencies

**Core** (`pip install cymatix-context`): FastAPI, Uvicorn, httpx, Pydantic, filelock, PyYAML, packaging, and `opentelemetry-api<1.46`, which is pinned because 1.46 breaks FastAPI's request telemetry. SQLite comes with Python. That is enough for the CLI, the HTTP server, `/context`, `/context/packet` and the rules tagger.

**Native kernels** (optional, built from source): the Rust extension `cymatix_native` (native ABI 10) adds the Tantivy BM25 sidecar, the tag index sidecar and faster scoring. It is not on PyPI. Build it with a stable Rust toolchain: `pip install "maturin>=1.8,<2"`, then `pip install ./native` from a checkout ([native/README.md](native/README.md)). Without it, every path runs the pure-Python reference code and retrieves through SQLite FTS5.

<details>
<summary><strong>Extras, opt-in retrieval paths and ingest configuration</strong></summary>

<br>

**Extras.** Each extra is gated on a feature you turn on.

| Extra | What it turns on | What it pulls |
|---|---|---|
| `mcp` | The MCP server for Claude Code, Codex, Gemini CLI and Antigravity | `mcp` |
| `plr` | The packet confidence head (`[plr] enabled` ships on; without the extra, packets carry no `plr_confidence`) | numpy, joblib, scikit-learn |
| `rerank` | An in-process neural cross-encoder (`[retrieval] rerank_model` set to a model name). The shipped `coverage` rerank needs nothing | torch, transformers |
| `codec` | The launcher's optional Headroom proxy (`[headroom]`), run as a separate process. Retrieval does not use it | headroom-ai |
| `cpu` | The legacy spaCy tagger (`tagger_impl = "spacy"`); also run `python -m spacy download en_core_web_sm` | spaCy |
| `ast` | tree-sitter code chunking and the opt-in `symbol_graph` | tree-sitter + Python, Rust, JS, TS grammars |
| `nli` | The DeBERTa compressor backend and relation-graph NLI | torch, transformers |
| `otel` | OpenTelemetry traces, metrics and logs (`CYMATIX_OTEL_ENABLED=1`) | OTel SDK + OTLP exporter |
| `plugins` | Signature checks for directory plugins, and the OS keyring for the optional Cymatix account sign-in | cryptography, platformdirs, keyring |
| `launcher`, `launcher-native`, `launcher-tray` | The supervisor UI, its native window, and the system tray (pystray, LGPL-3) | jinja2, psutil, keyring, pywebview, pystray |
| `accel` | Faster JSON | orjson |
| `trace-export` | Parquet export for packet traces | datasets, pyarrow, jsonschema |
| `scorerift` | The ScoreRift bridge | scorerift |
| `all` | Everything above except `launcher-tray` and `dev` | |
| `embeddings` | Deprecated alias for `plr` + `rerank`, kept one release; dense, SPLADE and SEMA were removed in 0.14.0 | |

**Opt-in retrieval paths.** All off at shipped defaults; each is a `cymatix.toml` key.

| Path | How to turn it on | Cost or caveat |
|---|---|---|
| GPU cross-encoder (bge-reranker-v2-m3) | `[encoder_daemon] url` or `CYMATIX_ENCODER_URL`, pointed at the Rust rerank daemon in `native/rerank-daemon`; saved profile [`accuracy_bge_m3_qw_cascade.toml`](benchmarks/dogfood/erb/configs/accuracy_bge_m3_qw_cascade.toml) | Needs a GPU. Lean ERB .770 → .826, p50 about 2× higher; loses on CodeRAG library docs |
| FTS5 for long queries | `[retrieval] long_query_fts5_fallback = true` | Lean ERB p50 150 → 3,119 ms for 3 more delivered needles |
| Filing scope | `[retrieval] filing_scope_enabled = true` | Helps FinanceBench, hurts five other beds (EnronQA v2 .948 → .498) |
| Tight packet | `[budget] tight_packet_enabled = true` or `CYMATIX_TIGHT_PACKET=1` | Smaller packets |
| Full-text companion | `[budget] full_text_delivery = true` (see below) | About twice the tokens |
| Per-request profiles | `[retrieval_profiles.<name>]`, named per call (experimental) | Query-time keys only |
| Source freshness | `[context] freshness_basis = "source"` | Checks each document against its file on disk |
| `know` calibration | `scripts/calibrate_know_store.py`, `[know] model = "lanes"` | Needed before `know` fires (see the contract below) |
| LLM compressor | `[ribosome] enabled = true`, `backend = "litellm"` or `"deberta"` | Puts a model call on the splice step |
| External packet judge | `[system_one] enabled = true` (experimental) | Sends query and item text to the provider |
| Folder sync | `[sync] enabled = true` with `roots` | Re-ingests changed files and tombstones deleted ones |

`CYMATIX_TANTIVY=0` keeps queries on SQLite FTS5 even with a sidecar on disk, and `CYMATIX_NATIVE=0` turns the Rust extension off.

**Ingest configuration.** `[ingestion]` in `cymatix.toml`, read by `cymatix ingest`.

| Key | Default | What it does | Override |
|---|---|---|---|
| `backend` | `"cpu"` | `"cpu"` tags with rules or spaCy; `"ollama"` and `"hybrid"` tag with an LLM (slow) | |
| `tagger_impl` | `"rules"` | `"spacy"` is the legacy NER tagger (needs `cpu`). The two write different tags, so re-ingest after switching | `CYMATIX_TAGGER_IMPL` |
| `ingest_workers` | `0` | Worker processes for multi-file ingest; 0 sizes the pool to the machine, 1 is serial | `--workers N` |
| `defer_indexes` | `true` | Builds secondary indexes at the end of bulk parallel ingests | `--no-defer-indexes`, `CYMATIX_DEFER_INDEXES=0` |
| `build_sidecars_on_ingest` | `true` | Builds `<db>.tagidx` and `<db>.tantivy` after ingest when `cymatix_native` is installed | `--no-sidecars`, `CYMATIX_BUILD_SIDECARS=0` |
| `sidecar_refresh_quiet_s` | `30.0` | Server only: rebuilds existing sidecars in the background after this many seconds without document writes; 0 is never | `CYMATIX_BUILD_SIDECARS=0` |
| `entity_graph` | `true` | Entity-based co-activation links | |
| `entity_autolink_hub_cutoff` | `200` | Drops hub entities from auto-linking so ingest stays linear; 0 is the legacy unbounded probe | |
| `symbol_graph` | `false` | Code symbol-reference edges (needs `ast`) | |
| `[genome] cover_index_autobuild` | `true` | Builds two cover indexes in the background on a store of 50k+ rows | `CYMATIX_COVER_INDEX_AUTOBUILD=0` |

Useful `cymatix ingest` flags: `--recursive`, `--ext .md` (repeatable), `--exclude-dir NAME`, `--no-default-excludes` (by default `.venv`, `node_modules`, `.git` and build output are skipped), `--okf` for an OKF v0.1 bundle, `--json`. Every key and its flip date: [Configuration](https://github.com/mbachaud/Cymatix-Context/wiki/Configuration).

</details>

## Proof

Three numbers, each with a receipt:

- **Public leaderboard.** On [EnterpriseRAG-Bench](https://huggingface.co/spaces/onyx-dot-app/EnterpriseRAG-Bench-Leaderboard) (Onyx; every entry judged by GPT-5.4), Cymatix scores **Overall 33.93%** — Correctness 42.2%, Completeness 42.74%, Document Recall 50.7% — rank 23 of 26 as of the 2026-09-18 update. That entry was measured on **v0.6.3/0.6.4** (v0.6.3 is the frozen external-validation snapshot) with zero LLM calls on the retrieval path. Later versions have not been resubmitted.
- **Retrieval today.** On the 947,531-chunk EnterpriseRAG-Bench bed (lean build), the shipped v0.14 defaults deliver the gold document for **77.0%** of 470 questions with no model call, up from 68.1% on the same bed in v0.13.1. The single-stream p50 is **0.69 s**, measured on v0.13.3, whose output v0.14.0 reproduces question for question. That is our own retrieval-layer metric on our own bed build. It is related to the leaderboard's Document Recall column but is not the same thing, and it is not a judged end-to-end score, so it does not replace the leaderboard number. The older 66.8% figure (below) comes from a different build of the same corpus (the tagger-v1 blob bed), so the two numbers are not a before-and-after pair. Receipts: [v0.14.0 release board](benchmarks/native/receipts/board_v0140_release_2026-12-09.json), [sweep summary](benchmarks/native/receipts/sweep_retrieval_paths_2026-12-08.json) and the release rows in [BASELINES.md](docs/benchmarks/BASELINES.md).
- **Token cost.** On the 947k ERB corpus (blob bed, v0.10.0, 2026-09-29), a shipped-default packet is **8,345 tokens** on average (tokenizer-counted; see *Packet cost* below).

**Highlighted benchmarks (retrieval layer).** Each row is backed by a committed receipt. The beds differ, so never average across rows.

- *Delivered* means the gold document is inside the delivered window. This is not leaderboard nDCG@10.
- *Shipped*: retrieval runs entirely on the CPU (AMD Ryzen 7 5800X, 48 GB DDR4, Samsung 980 Pro NVMe), one question at a time.
- *Best profile* is the opt-in config that delivered the most gold on that bed in the [2026-12-08 sweep](docs/benchmarks/2026-12-08-retrieval-config-sweep.md). It was chosen on the same questions it is scored on, and most profiles add a cross-encoder running on an RTX 3080 Ti.
- **The shipped defaults stay the default:** the fast path, on CPU only, with no model. For accuracy-over-speed testing, the bge-m3 cascade is saved as [`accuracy_bge_m3_qw_cascade.toml`](benchmarks/dogfood/erb/configs/accuracy_bge_m3_qw_cascade.toml). Load it with `--config` or `CYMATIX_CONFIG`; it needs the GPU rerank daemon at `CYMATIX_ENCODER_URL`.

| Benchmark | Lane | n | Delivered, shipped | Latency p50 / p95 / p99 | Best profile: delivered (p50) |
|---|---|---:|---:|---:|---|
| **EnterpriseRAG-Bench (947k)** | enterprise docs | 470 | **0.770** | 688 / 1,739 / 2,565 ms | 0.826 (1.39 s), bge-m3 cascade |
| **SWE-bench** | code localization | 489 | **0.585** | 76 / 125 / 147 ms | 0.644 (607 ms), bge-m3 + FTS5 for long queries |
| **FinanceBench** | financial filings | 150 | **0.160** | 32 / 61 / 80 ms | 0.567 (414 ms), bge-m3 cascade + filing scope |
| **LoCoMo** | conversation memory | 2,378 | **0.563** | 6 / 8 / 13 ms | 0.646 (114 ms), bge-m3 cascade |
| **CosQA** | code search | 500 | **0.496** | 7 / 8 / 13 ms | 0.648 (359 ms), bge-m3 cascade |
| **MultiHop-RAG** | multi-hop QA | 2,255 | **0.971** | 25.1 ms p50 (10 workers) | not swept |
| **MuSiQue** | multi-hop QA | 2,417 | **0.818** | 22.4 ms p50 (10 workers) | not swept |
| **LongMemEval-S** | long-term memory | 470 | **0.979** | 16.6 ms p50 † | not swept |
| **BRIGHT** *(12 domains)* | reasoning retrieval | 1,384 | **0.077–0.569** | 33.1 ms – 2.13 s p50 (10 workers) | not swept |
| **CoIR** *(19 tasks)* | code retrieval | 161,708 | **0.030–0.844** | 17.8 ms – 1.53 s p50 (10 workers) | not swept |

Receipts:

- The first five rows were measured on v0.13.3 (`96e634a4`) and are in the [sweep summary receipt](benchmarks/native/receipts/sweep_retrieval_paths_2026-12-08.json). The [v0.14.0 release board](benchmarks/native/receipts/board_v0140_release_2026-12-09.json) reproduces their shipped column, and its bge-m3 cascade arm matches the sweep's cascade within one question per bed.
- The external rows (v0.13.1) are in [extbench_board_2026-12-04.json](benchmarks/native/receipts/extbench_board_2026-12-04.json). They ran with 10 ladder workers at once, so their latencies are not comparable with the single-stream rows.
- † LongMemEval-S gives each question its own small bed (145–170 chunks), and its latency is single-stream.

<details>
<summary><strong>Full board, v0.14</strong>: all 10 beds, shipped defaults with p50 / p95 / p99, and each bed's best profile</summary>

<br>

Single stream, 1 worker, nothing else on the host, shipped `cymatix.toml`, `PYTHONHASHSEED=0`, `CYMATIX_DISABLE_LEARN=1`, engine `96e634a4` (v0.13.3 plus wiki-only commits). The v0.14.0 release board (2026-12-09) re-ran all 10 beds at the v0.14 defaults and matched these delivered numbers, with one EnronQA padded question lost ([receipt](benchmarks/native/receipts/board_v0140_release_2026-12-09.json)). Its latencies ran two streams at once, so the latencies below stay the v0.13.3 single-stream ones.

- *Paired* counts questions that gained or lost delivered gold against shipped.
- The profiles were chosen on these same questions (exact McNemar p < 0.05 per added path), so read them as a ceiling for each bed, not as a held-out result.
- Profile latency includes a bge-reranker-v2-m3 fp16 cross-encoder on the GPU, through the Rust rerank daemon.

| Corpus | n | r@1 | Delivered | p50 / p95 / p99 ms | Best profile | Profile delivered | Paired | Profile p50 / p95 / p99 ms |
|---|---:|---:|---:|---:|---|---:|---:|---:|
| EnterpriseRAG-Bench, 947,531 chunks (lean) | 470 | 0.526 | **0.770** | 688 / 1,739 / 2,565 | bge-m3 `query_window` cascade | 0.826 | +40/−14 | 1,386 / 2,568 / 3,235 |
| EnronQA v2 | 500 | 0.662 | **0.948** | 22 / 95 / 114 | none significant | — | — | — |
| EnronQA, padded (596,707 chunks) | 500 | 0.510 | **0.886** | 87 / 677 / 840 | none significant | — | — | — |
| LoCoMo | 2,378 | 0.314 | **0.563** | 6 / 8 / 13 | bge-m3 `query_window` cascade | 0.646 | +223/−26 | 114 / 283 / 314 |
| MULoc | 680 | 0.144 | **0.409** | 160 / 348 / 440 | bge-m3 `query_window` cascade | 0.475 | +95/−50 | 1,639 / 2,187 / 3,572 |
| FinanceBench | 150 | 0.060 | **0.160** | 32 / 61 / 80 | cascade + `filing_scope_enabled` | 0.567 | +69/−8 | 414 / 942 / 1,081 |
| CodeRAG-Bench, solutions | 663 | 0.976 | **1.000** | 6 / 6 / 7 | none significant | — | — | — |
| SWE-bench | 489 | 0.215 | **0.585** | 76 / 125 / 147 | bge-m3 `query_window` top 50 + `long_query_fts5_fallback` | 0.644 | +73/−44 | 607 / 749 / 780 |
| CosQA | 500 | 0.180 | **0.496** | 7 / 8 / 13 | bge-m3 `query_window` cascade | 0.648 | +84/−8 | 359 / 570 / 646 |
| CodeRAG-Bench, library docs | 709 | 0.097 | **0.309** | 41 / 83 / 101 | `tantivy_meta_boost = 2.0` + SPLADE | 0.367 | +46/−5 | 373 / 480 / 521 |

These rows reproduce the v0.13.3 release board: delivered gold is identical on every question of all 10 beds.

These SWE-bench and MULoc rows predate v0.14.2, which gives a long query's title its weight back ([#634](https://github.com/mbachaud/Cymatix-Context/pull/634)) and delivers 0.706 and 0.500 at shipped defaults ([receipt](benchmarks/native/receipts/witness_v0142_2026-12-22.json)), above v0.13.1's 0.638 and 0.484. The weight was tuned on these same questions, so expect a smaller gain on new ones. The library-docs profile used SPLADE, which was removed in 0.14.0, so it can no longer be loaded.

The profiles do not combine into one config. `filing_scope_enabled` is FinanceBench's largest single gain, but it cuts EnronQA v2 from 0.948 to 0.498.

The weak rows are real: FinanceBench, CosQA and library-docs retrieval are open problems, not tuned-away ones.

Write-up, config paths and per-arm tables: [2026-12-08 retrieval config sweep](docs/benchmarks/2026-12-08-retrieval-config-sweep.md).

</details>

<details>
<summary><strong>Every retrieval path, baselined</strong>: 42 config arms on all 10 beds (what helps, what hurts, what does nothing)</summary>

<br>

Each arm changes one path from the shipped config. *Better* and *worse* count beds where it delivered significantly more or less gold (exact McNemar p < 0.05).

| Path | Beds better | Beds worse | Note |
|---|---:|---:|---|
| bge-reranker-v2-m3, `rerank_pair_text = "query_window"` | 6 | 1 | The best single path. It needs a GPU (p50 0.1–2.8 s co-loaded) |
| The same cascaded 24 → 50 → 200 | 5 | 1 | The most gold where it wins, at the highest latency |
| Any cross-encoder with the shipped `rerank_pair_text = "summary"` | 0–1 | 7–8 | Loses gold badly (LoCoMo 0.563 → 0.204). The shipped `coverage` reranker is model-free and unaffected |
| SPLADE (4 beds have vectors) | 2 | 0 | Adds 75–490 ms |
| SQLite FTS5 instead of the Tantivy sidecar | 1 | 3 | Also 1.2–5× slower |
| Legacy additive fusion | 0 | 7 | RRF stays |
| Rule classifier off | 0 | 5 | Without a class, the combinator falls back to additive |
| `filing_scope_enabled` | 1 | 5 | FinanceBench only |
| Successor representation, seeded edges, ray-trace, seat floor off, speed paths off | 0 | 0 | Identical output on every bed. The speed paths cut p50 by 1.3–1.8× |
| Eleven others (tag IDF, PKI, entity graph, COVER walk, cymatics, synonyms, lexical anchor, blend, `rrf_k = 60`, shortlist off, prefilter) | 0 | 0 | No significant change |

No default changed. Full tables and the paths that were not run (dense, SEMA, harmonic) are in the [write-up](docs/benchmarks/2026-12-08-retrieval-config-sweep.md). These arms ran on v0.13.3. SPLADE, legacy additive fusion, the legacy blend, PKI and the COVER walk were removed in 0.14.0 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)); their config keys still parse and warn once.

</details>

<details>
<summary><strong>Packet cost</strong>: tokens per packet on the 947k bed</summary>

<br>

**Packet cost at scale.** These are tokenizer-counted (tiktoken `o200k_base`) means over 500 EnterpriseRAG questions on the 947,531-chunk bed, using saved packets:

| Packet | Tokens per packet (mean / p90) |
|---|---|
| Shipped default: compressed, 12 seats, `expression_tokens = 7000` | **8,345** / 9,197 |
| Full text, 12 seats | 12,650 / 13,804 |
| Opt-in 12 + 4 companion profile | 15,917 / 17,398 |

The 7,000 budget is a characters-over-four estimate, so a full 12-seat packet runs about 19% over it. The shipped default cuts about a third of these queries to 6 seats (#430), so its real average is at or below the 12-seat row. See the [write-up](docs/benchmarks/2026-09-29-packet-token-cost.md) and its [receipt](https://github.com/mbachaud/Cymatix-Context/blob/e3825e4b0463069e5d23f4d0a9f429f9ba7d651e/benchmarks/dogfood/erb/receipts/packet_token_cost_947k_2026-09-29.json). Multi-turn session delivery elides documents a session has already received; its savings are an **unverified design estimate** pending the `cymatix_session_tokens_saved_total` counter.
</details>

<details>
<summary><strong>Earlier board: v0.13.0, FTS5 vs Tantivy</strong>, and the 947k blob-bed witness history (66.8%, v0.9.2 through v0.13.0)</summary>

<br>

**947k blob-bed witness (v0.9.2 → v0.13.0).** On the 947,531-chunk ERB blob bed, the shipped defaults of those releases delivered the gold document in **66.8%** of 470 questions. That is our own retrieval-layer metric on our own bed build — related to, but not the same as, the leaderboard's Document Recall column — and not a judged end-to-end score, so it does not replace the leaderboard number. Every release from v0.10.0 through v0.11.4 reproduced it exactly (0/470 per-needle differences). v0.12.0 shipped without this witness (owner waiver). v0.13.0 (`9c89fe14`, Rust ABI 8 loaded) reproduces it exactly again, along with every other board row below (2026-12-02, 0 per-needle differences across 7,039 needles on 10 beds). Receipts: [v0.10.0 witness](https://github.com/mbachaud/Cymatix-Context/blob/e3825e4b0463069e5d23f4d0a9f429f9ba7d651e/benchmarks/dogfood/receipts/sweep_v0100_witness_947k_2026-09-29.json) and the per-release witness rows in [BASELINES.md](docs/benchmarks/BASELINES.md).

**Internal benchmark board (retrieval layer, shipped defaults).** Every row is one committed receipt; beds differ, so compare rows only down a column's meaning, never as one averaged score. *Delivered* = gold document inside the delivered window; *r@12* = gold in the top-12 score map; *final r@12* = gold in the top-12 final order. *Retrieval p50 / p95* are retrieval-only CPU wall times on **AMD Ryzen 7 5800X, 48 GB DDR4, Samsung 980 Pro 1 TB NVMe** (RTX 3080 Ti installed; retrieval runs 100% CPU-only; Kompress OFF, `CYMATIX_NATIVE_SCAN_WORKERS=4`, `idx_genes_id_chromatin` + `idx_genes_authority`, Rust ABI v6 SQLite FTS5, `PYTHONHASHSEED=0`, `CYMATIX_DISABLE_LEARN=1`). *Tantivy* columns are the ABI v8 Block-Max WAND BM25 sidecar (`<db>.tantivy`, v0.13.0+, PR #560) on the same host, config and needles, from the 2026-12-02 v0.13.0 board run (one FTS5 receipt and one Tantivy receipt per bed, linked in the last column).

| Corpus | Lane | n | Delivered | r@12 | Final r@12 | Retrieval p50 | Retrieval p95 | Tantivy delivered | Tantivy p50 | Receipt |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| EnterpriseRAG-Bench, 947,531 chunks | enterprise docs | 470 | **0.668** | 0.681 | 0.683 | **3.55 s** | 6.15 s | 0.655 (+19/−25) | **1.32 s** | [v6 cover](benchmarks/native/receipts/erb470_kompress_off_native_v6_cover_2026-12-01.json) (reproduces [v0.10.0 witness](https://github.com/mbachaud/Cymatix-Context/blob/e3825e4b0463069e5d23f4d0a9f429f9ba7d651e/benchmarks/dogfood/receipts/sweep_v0100_witness_947k_2026-09-29.json), 0/470 diffs); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_erb947k_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_erb947k_tantivy_2026-12-02.json) |
| EnterpriseRAG-Bench, 100k carve | enterprise docs | 141 | **0.667** | 0.702 | 0.702 | — | — | — | — | [ladder](https://github.com/mbachaud/Cymatix-Context/blob/e3825e4b0463069e5d23f4d0a9f429f9ba7d651e/benchmarks/dogfood/erb/receipts/ladder_erb100k_beta_seed0_2026-09-04.json) |
| EnronQA v2 | email | 500 | **0.856** | 0.876 | 0.872 | **127.4 ms** | 317.1 ms | **0.868** (+19/−13) | **44.6 ms** | [v6 cover](benchmarks/native/receipts/board_enronqa_v2_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_enronqa_v2_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_enronqa_v2_tantivy_2026-12-02.json) |
| EnronQA, padded (596,707 chunks) | email | 500 | **0.792** | 0.808 | 0.816 | **719.3 ms** | 2,763.4 ms | **0.796** (+17/−15) | **197.2 ms** † | [v6 cover](benchmarks/native/receipts/board_enronqa_padded_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_enronqa_padded_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_enronqa_padded_tantivy_2026-12-02.json) |
| LoCoMo | conversation memory | 2,378 | **0.435** | 0.486 | 0.486 | **10.3 ms** | 16.5 ms | **0.461** (+124/−62) | **9.1 ms** | [v6 cover](benchmarks/native/receipts/board_locomo_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_locomo_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_locomo_tantivy_2026-12-02.json) |
| MULoc | multi-doc localization | 680 | **0.443** | 0.484 | 0.488 | **821.7 ms** | 1,977.7 ms | 0.365 (+16/−69) | **332.9 ms** † | [v6 cover](benchmarks/native/receipts/board_muloc_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_muloc_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_muloc_tantivy_2026-12-02.json) |
| FinanceBench | financial filings | 150 | **0.153** | 0.153 | 0.153 | **162.9 ms** | 264.9 ms | 0.133 (+0/−3) | **87.8 ms** | [v6 cover](benchmarks/native/receipts/board_financebench_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_financebench_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_financebench_tantivy_2026-12-02.json) |
| CodeRAG-Bench, solutions | code | 663 | **0.971** | 0.982 | 0.982 | **9.8 ms** | 12.9 ms | **0.976** (+7/−4) | **5.8 ms** | [v6 cover](benchmarks/native/receipts/board_coderag_solutions_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_coderag_solutions_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_coderag_solutions_tantivy_2026-12-02.json) |
| SWE-bench | code localization | 489 | **0.599** | 0.638 | 0.640 | **310.5 ms** | 637.5 ms | 0.526 (+15/−51) | **138.9 ms** | [v6 cover](benchmarks/native/receipts/board_swebench_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_swebench_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_swebench_tantivy_2026-12-02.json) |
| CosQA | code search | 500 | **0.286** | 0.362 | 0.358 | **11.6 ms** | 15.5 ms | **0.306** (+42/−32) | **9.1 ms** | [v6 cover](benchmarks/native/receipts/board_cosqa_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_cosqa_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_cosqa_tantivy_2026-12-02.json) |
| CodeRAG-Bench, library docs | code docs | 709 | **0.212** | 0.227 | 0.227 | **124.2 ms** | 230.7 ms | **0.238** (+47/−28) | **82.4 ms** | [v6 cover](benchmarks/native/receipts/board_coderag_docs_native_v6_cover_2026-12-01.json); v0.13.0 [FTS5](benchmarks/native/receipts/board10_v0130_coderag_docs_fts5_2026-12-02.json) · [Tantivy](benchmarks/native/receipts/board10_v0130_coderag_docs_tantivy_2026-12-02.json) |

*Tantivy sidecar note (v0.13.0+, PR #560):* building `<db>.tantivy` with `native.bm25_build_from_sqlite` took 18.5 s on the 947k ERB bed. *Tantivy delivered* shows paired needle gains/losses against the FTS5 arm on the same needles. The sidecar raises delivered recall on 6 of 10 corpora (LoCoMo +2.6 pp, CodeRAG docs +2.7 pp, CosQA +2.0 pp, EnronQA v2 +1.2 pp, CodeRAG solutions +0.5 pp, EnronQA padded +0.4 pp) and cuts p50 latency 2–3×. It trails SQLite FTS5 on the other four (MULoc −7.8 pp, SWE-bench −7.4 pp, FinanceBench −2.0 pp, ERB 947k −1.3 pp), mostly on long code-issue queries, which PR #560 attributes to Tantivy's `ln(1+…)` IDF and quantized `fieldnorm`. From 0.13.2, `cymatix ingest` builds both sidecars by default when `cymatix_native` is installed, so a store built that way retrieves like the Tantivy column while `.tantivy` is fresh; after later writes it stays in use, with the changed documents searched from memory, and the server rebuilds it in the background (`[ingestion] sidecar_refresh_quiet_s`). `CYMATIX_TANTIVY=0` keeps queries on FTS5 even with a sidecar on disk; `--no-sidecars` skips the build but leaves an existing sidecar in place. † The MULoc and EnronQA padded runs shared the host with an ingest profiling job, so treat those two Tantivy latencies as upper bounds.

The 947k row is the v0.10.0 release witness (`a5a5dbef`). It exactly reproduces the v0.9.2 witness, which in turn exactly reproduced the frozen floor-12 reference. The v0.11.1, v0.11.2, v0.11.3 and v0.11.4 release witnesses each reproduced it again (EXACT_REPRODUCE, +0/−0 delivered; v0.11.3 and v0.11.4 ran with packet tracing on). v0.11.4 was never tagged or published to PyPI; its contents shipped in v0.12.0. v0.12.0 has no witness row: the owner waived it, and three of its changes touch the retrieval path (#537 per-thread score read-back, #536 serialized `:memory:` connection, #533 `corpus_size()` memo invalidation). #537 and #536 state that single-threaded and file-backed results are unchanged, and #533 changes only queries run within 60 s of an in-process write, but treat v0.12.0 retrieval numbers as unwitnessed until a row lands in BASELINES.md. Their raw ladders live in the private receipts archive; the rows in [BASELINES.md](docs/benchmarks/BASELINES.md) record commit, config hash and bed identity. The other rows are the beta witness sweep at `21606a0` (2026-09-04, shipped `cymatix.toml`, `PYTHONHASHSEED=0`, `CYMATIX_DISABLE_LEARN=1`). The 2026-12-01 v6 cover receipts re-ran every row on the native path, and the 2026-12-02 v0.13.0 board run (`9c89fe14`, ABI 8, shipped `cymatix.toml`, Kompress OFF) reproduced all ten v6 rows exactly: identical delivered lists on every needle. That clears the v0.12.0 caveat above for v0.13.0. Receipt links point at commit `e3825e4b`, the last commit that tracked the receipt trees before they moved to the archive. MULoc moves by a few needles between hash seeds (0.443–0.449 across receipts). The weak rows are real: FinanceBench, CosQA and library-docs retrieval are open problems, not tuned-away ones.
</details>

<details>
<summary><strong>External public benchmarks</strong>: all 34 beds (12 BRIGHT domains, 19 CoIR tasks, MultiHop-RAG, MuSiQue, LongMemEval-S)</summary>

<br>

**External public benchmarks (retrieval layer, shipped defaults, December 2026).** 33 beds built locally from public Hugging Face datasets (BRIGHT, CoIR, MultiHop-RAG, MuSiQue) plus LongMemEval-S under its standard protocol (one bed per question). The builders are `scripts/build_{bright,coir,multihoprag,musique,longmemeval}_corpus.py` with the matching `build_fixture_matrix.py` profiles; the derived question and gold files are regenerated by them, not committed.

These rows use the board's metrics (*Delivered*, *r@12*, *final r@12*). They are **not** the nDCG@10 that the BRIGHT and CoIR leaderboards report, so do not set them next to leaderboard scores.

Latency here is per-question wall time with **10 ladder workers running at once** (`ablation_ladder.py --workers 10`). It is not comparable to the single-stream latencies in the table above.

The stack is the v0.13.1 tree with its native extension built from the same tree (ABI 9). It ran with the shipped `cymatix.toml`, the `.tagidx` sidecar on every bed, the lean bed profile, `PYTHONHASHSEED=0` and `CYMATIX_DISABLE_LEARN=1`, on the same host as above.

| Family | Bed | Chunks | n | Delivered | r@12 | Final r@12 | p50 (10 workers) | p95 (10 workers) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| BRIGHT | aops | 176,651 | 111 | **0.144** | 0.144 | 0.144 | 296.0 ms | 1,019.7 ms |
| BRIGHT | biology | 49,579 | 103 | **0.369** | 0.369 | 0.369 | 61.2 ms | 480.8 ms |
| BRIGHT | earth science | 118,694 | 116 | **0.569** | 0.569 | 0.569 | 105.8 ms | 953.9 ms |
| BRIGHT | economics | 41,215 | 103 | **0.311** | 0.311 | 0.311 | 102.5 ms | 371.4 ms |
| BRIGHT | leetcode | 431,258 | 142 | **0.373** | 0.373 | 0.373 | 2,131.1 ms | 3,397.9 ms |
| BRIGHT | pony | 6,183 | 112 | **0.393** | 0.393 | 0.375 | 33.1 ms | 219.9 ms |
| BRIGHT | psychology | 44,775 | 101 | **0.317** | 0.317 | 0.317 | 79.1 ms | 361.5 ms |
| BRIGHT | robotics | 40,675 | 101 | **0.396** | 0.396 | 0.396 | 133.5 ms | 1,397.9 ms |
| BRIGHT | stackoverflow | 68,565 | 117 | **0.410** | 0.410 | 0.410 | 245.7 ms | 1,093.3 ms |
| BRIGHT | sustainable living | 50,794 | 108 | **0.333** | 0.333 | 0.333 | 100.1 ms | 464.5 ms |
| BRIGHT | theoremqa questions | 176,651 | 194 | **0.077** | 0.077 | 0.077 | 333.1 ms | 684.4 ms |
| BRIGHT | theoremqa theorems | 24,253 | 76 | **0.105** | 0.105 | 0.105 | 54.7 ms | 312.9 ms |
| CoIR | APPS | 8,852 | 3,765 | **0.030** | 0.030 | 0.030 | 69.6 ms | 109.2 ms |
| CoIR | CodeFeedback multi-turn | 66,867 | 13,277 | **0.667** | 0.667 | 0.668 | 1,533.2 ms | 3,780.1 ms |
| CoIR | CodeFeedback single-turn | 145,830 | 31,306 | **0.754** | 0.754 | 0.755 | 979.1 ms | 2,001.2 ms |
| CoIR | CodeTrans contest | 1,092 | 221 | **0.611** | 0.611 | 0.606 | 17.8 ms | 63.1 ms |
| CoIR | CodeTrans DL | 283 | 180 | **0.811** | 0.811 | 0.822 | 23.8 ms | 108.2 ms |
| CoIR | CodeSearchNet Go | 182,440 | 8,122 | **0.723** | 0.723 | 0.723 | 226.2 ms | 545.9 ms |
| CoIR | CodeSearchNet Java | 180,896 | 10,955 | **0.392** | 0.392 | 0.392 | 356.4 ms | 790.2 ms |
| CoIR | CodeSearchNet JavaScript | 64,875 | 3,291 | **0.455** | 0.455 | 0.454 | 126.7 ms | 294.6 ms |
| CoIR | CodeSearchNet PHP | 267,769 | 14,014 | **0.467** | 0.467 | 0.467 | 977.0 ms | 2,016.2 ms |
| CoIR | CodeSearchNet Python | 280,792 | 14,917 | **0.844** | 0.844 | 0.844 | 717.5 ms | 1,879.0 ms |
| CoIR | CodeSearchNet Ruby | 27,631 | 1,261 | **0.515** | 0.515 | 0.515 | 47.0 ms | 135.2 ms |
| CoIR | CodeSearchNet-CCR Go | 179,861 | 8,122 | **0.425** | 0.425 | 0.425 | 213.5 ms | 785.2 ms |
| CoIR | CodeSearchNet-CCR Java | 178,976 | 10,954 | **0.546** | 0.546 | 0.546 | 200.9 ms | 662.6 ms |
| CoIR | CodeSearchNet-CCR JavaScript | 64,854 | 3,291 | **0.684** | 0.684 | 0.683 | 105.1 ms | 255.2 ms |
| CoIR | CodeSearchNet-CCR PHP | 264,836 | 14,008 | **0.494** | 0.494 | 0.495 | 669.2 ms | 1,297.8 ms |
| CoIR | CodeSearchNet-CCR Python | 280,125 | 14,918 | **0.702** | 0.702 | 0.702 | 930.9 ms | 2,053.7 ms |
| CoIR | CodeSearchNet-CCR Ruby | 26,998 | 1,261 | **0.703** | 0.703 | 0.702 | 31.4 ms | 87.9 ms |
| CoIR | StackOverflow QA | 21,131 | 1,994 | **0.705** | 0.705 | 0.703 | 117.9 ms | 300.4 ms |
| CoIR | synthetic Text-to-SQL | 99,603 | 5,851 | **0.635** | 0.635 | 0.636 | 43.3 ms | 190.1 ms |
| MultiHop-RAG | MultiHop-RAG | 1,951 | 2,255 | **0.971** | 0.971 | 0.971 | 25.1 ms | 35.4 ms |
| MuSiQue | MuSiQue | 21,100 | 2,417 | **0.818** | 0.820 | 0.819 | 22.4 ms | 40.1 ms |
| LongMemEval | LongMemEval-S, standard protocol (one bed per question) | 145–170 per bed | 470 | **0.979** | 0.979 | 0.979 | 16.6 ms † | 40.7 ms † |

Notes on the external table:

- **Receipt.** The summary receipt is [extbench_board_2026-12-04.json](benchmarks/native/receipts/extbench_board_2026-12-04.json). It holds per-bed aggregates and the sha256 of every full per-question receipt; the full receipts (up to 126 MB each) are in the private receipts archive.
- **Re-check.** 19 of these beds were first scored one question at a time on the stack before #585. The `--workers 10` rerun on v0.13.1 matched those runs on every rank, recall and delivered set: 0 per-question differences across 18,067 questions.
- **The weak rows are real.** BRIGHT is built so that keyword retrieval fails on reasoning-heavy queries, and the theorem and math sets (theoremqa, aops) are where a model-free lexical stack is weakest. CoIR APPS (natural-language problem → solution code) is the same kind of gap.
- **LongMemEval (†).** Each question gets its own small bed (145–170 chunks), so its 0.979 measures finding the evidence session inside one user's history, not search at corpus scale. Its latencies are single-stream, one question per bed.
</details>

<details>
<summary><strong>Experimental: chunk size, 580 vs 4,000 characters</strong> (October 2026)</summary>

<br>

Shipped beds cut files into chunks of up to 4,000 characters (c4000). The grain-size ladder rebuilt the same corpora at 580 characters (c580) and asked whether smaller chunks deliver more gold. Every row is single-seed (`PYTHONHASHSEED=0`) and joined by query text. The beds are tagger v2 with lean bench writes and dense/SPLADE off. c580 runs the opt-in `grain_c580_classcap.toml` profile: classifier caps sized in characters (`classifier_cap_ref_chars`), ladder k=83. Two c4000 controls run on the same c4000 bed: the same character-capped policy (`grain_c4000_classcap.toml`, k=12) and the shipped `cymatix.toml`.

| Corpus | n | c580 classcap | c4000 classcap (paired) | c4000 shipped (paired) | chars/packet, c580 vs shipped | Receipts |
|---|---:|---:|---:|---:|---:|---|
| EnterpriseRAG-Bench, 947k | 470 | **0.638** | 0.619 (+34/−25) | — | 19.0k vs 17.4k¹ | [matched](benchmarks/dogfood/grain_ladder/erb_matched_c580_vs_c4000_classcap_2026-10-19.json) |
| EnronQA v2 | 500 | **0.886** | 0.816 (+54/−19) | 0.836 (+43/−18) | 20.3k vs 21.1k | [classcap](benchmarks/dogfood/grain_ladder/enronqa_matched_c580_vs_c4000_classcap_2026-10-20.json), [shipped](benchmarks/dogfood/grain_ladder/enronqa_matched_c580_vs_c4000_shipped_2026-10-20.json) |
| LoCoMo | 2,366 | **0.608** | 0.486 (+289/−0) | 0.435 (+410/−0) | 16.0k vs 3.7k | [classcap](benchmarks/dogfood/grain_ladder/locomo_matched_c580_vs_c4000_classcap_2026-10-20.json), [shipped](benchmarks/dogfood/grain_ladder/locomo_matched_c580_vs_c4000_shipped_2026-10-20.json) |
| CosQA | 500 | **0.618** | 0.362 (+128/−0) | 0.286 (+166/−0) | 20.3k vs 6.0k | [classcap](benchmarks/dogfood/grain_ladder/cosqa_matched_c580_vs_c4000_classcap_2026-10-20.json), [shipped](benchmarks/dogfood/grain_ladder/cosqa_matched_c580_vs_c4000_shipped_2026-10-20.json) |
| SWE-bench | 489 | 0.554 | 0.374 (+102/−14) | **0.599** (c580 +39/−61) | 10.1k vs 25.6k | [classcap](benchmarks/dogfood/grain_ladder/swebench_matched_c580_vs_c4000_classcap_2026-10-20.json), [shipped](benchmarks/dogfood/grain_ladder/swebench_matched_c580_vs_c4000_shipped_2026-10-20.json) |
| MULoc | 680 | 0.418 | 0.257 (+125/−16) | **0.444** (c580 +41/−59) | 9.1k vs 25.6k | [classcap](benchmarks/dogfood/grain_ladder/muloc_matched_c580_vs_c4000_classcap_2026-10-20.json), [shipped](benchmarks/dogfood/grain_ladder/muloc_matched_c580_vs_c4000_shipped_2026-10-20.json) |
| BEIR SciFact | 300 | **0.727** | 0.703 (+20/−13)² | — | 8.3k vs 12.9k² | [summary](benchmarks/dogfood/grain_ladder/summary_2026-10-15_charcap.json) |
| BEIR NFCorpus | 323 | **0.687** | 0.659 (+17/−8)² | — | 8.2k vs 11.7k² | [summary](benchmarks/dogfood/grain_ladder/summary_2026-10-15_charcap.json) |

Paired counts are c580 wins/losses: needles where only one side delivered gold. ¹ ERB compares against the c4000 classcap bed, not the shipped witness bed (tagger v1, 0.668). Against that witness, c580 classcap is 0.638 (+25/−39) ([receipt](benchmarks/dogfood/grain_ladder/erb_full_c580_classcap_vs_c4000_reference_2026-10-17.json)). ² The BEIR rows use the 10-15 char-capped c4000 control (`grain_c4000_charcap.toml`) instead of a classcap control.

What this shows, and what it does not:

- **Most of the large gains come from packet size, not chunk size.** On LoCoMo and CosQA the c580 packet carries 4–5× the characters of the shipped packet. On ERB, with packets of similar size, c580 vs c4000 is +34/−25: net +9 of 470, inside single-seed noise. Most of the earlier +46/−24 against the tagger-v1 reference came from tagger v2 and classifier caps, not from grain ([receipt](benchmarks/dogfood/grain_ladder/erb_full_c580_classcap_vs_c4000_reference_2026-10-17.json)).
- **On the code beds c580 loses to the shipped config.** Its packets underfill (about 10k vs 25.6k characters), so SWE-bench and MULoc deliver less gold than shipped c4000. The c4000 classcap control sits far below shipped there, so the classcap pairs overstate c580 on code.
- **Latency moves both ways.** ERB p50 wall rose from 12.0 s to 46.9 s (3.9×; the c580 bed holds about 5.1M chunks). EnronQA fell from 2.3 s to 0.4 s, and SWE-bench from 6.9 s to 2.9 s against shipped.
- **Without char caps, c580 loses.** At the legacy seat caps, c580 delivered 0.590 vs 0.713 on SciFact and 0.591 vs 0.666 on NFCorpus ([summary](benchmarks/dogfood/grain_ladder/summary_2026-10-15.json)). Lean c580 with char caps lost on ERB, +28/−49 ([receipt](benchmarks/dogfood/grain_ladder/erb_full_c580_vs_c4000_reference_2026-10-16.json)).

**Nothing changed at the shipped defaults.** The knobs (`tier_tight_chars`, `tier_focused_chars`, `classifier_cap_ref_chars`, `CYMATIX_BFM_CHUNK_CHARS`) are opt-in and unreceipted for a default flip. Gaps: one seed, raw ladder JSONs held locally (the committed files are the paired comparisons), and the ERB c580 run predates the pinned scoring clock. Harness: [`benchmarks/dogfood/grain_ladder/`](benchmarks/dogfood/grain_ladder/).
</details>

<details>
<summary><strong>Experimental: an external packet judge</strong> (System One / Jev)</summary>

<br>

The opt-in `[system_one]` hook (default off; it sends the query and item text to the provider) was tested with TypeSafe's Jev on the c4000 classcap ERB packets. These rows judge the same packets and are not retrieval results:

- **Packet know/miss:** Jev AUROC **0.900** on ERB 947k, against 0.703 for cymatix `top_score` and 0.50 for the know/miss contract (which calls every ERB packet a miss). [Write-up](docs/benchmarks/2026-10-23-jev-system-one-packet-judge.md).
- **Answers from packets (Sonnet 5.5):** reordering items by Jev changed nothing measurable (96/100 paired labels identical). As a gate on committed answers, Jev reached AUROC 0.774 against 0.535 for `top_score`. [Write-up](docs/benchmarks/2026-10-23-sonnet-answer-jev-erb.md).
- **Crater needles (gold never delivered):** a search loop over the 947k bed, with Jev judging each search result, answered 34/50 with Sonnet 5.5 and 33/50 with Opus 5.5, against 0/50 one-shot. The gap between models is inside run-to-run variance. Write-ups: [Sonnet](docs/benchmarks/2026-10-23-sonnet-crater-search-jev.md), [Opus](docs/benchmarks/2026-10-25-opus-crater-search-jev.md).
</details>

<details>
<summary><strong>Opt-in: full-text companion profile</strong> (v0.10.0+)</summary>

<br>

Experimental. It keeps complete stored chunks and appends up to four question-ranked chunks from the same selected sources. It needs **v0.10.0 or later**; earlier versions log an unknown-key warning and ignore these settings. Enable it explicitly in `cymatix.toml`:

```toml
[budget]
full_text_delivery = true
expression_tokens = 25000
companion_chunks = 4
context_max_chars = 100000
```

For packet API/CLI/MCP calls, request `max_genes=12` (CLI: `--max-docs 12`). Structured packets expose supplements in `companions`, with their own freshness labels. It costs roughly twice the tokens of the default packet (see the table above); the compressed defaults are unchanged. [Settings, experimental evidence, and limitations](docs/research/2026-09-14-companion-release-settings.md).
</details>

Release-by-release history (the 0.9.x default flips and their paired receipts), the modeled May 2026 token-economics table, older end-to-end runs, the sharded gap ([#275](https://github.com/mbachaud/Cymatix-Context/issues/275)), and the dense-off latency disclosure ([#374](https://github.com/mbachaud/Cymatix-Context/issues/374)) all live on [Benchmarks and Receipts](https://github.com/mbachaud/Cymatix-Context/wiki/Benchmarks-and-Receipts).

## Pipeline

Seven stages per turn, all LLM-free except the optional splice. Stage by stage, and where the model boundary actually sits: [Pipeline](https://github.com/mbachaud/Cymatix-Context/wiki/Pipeline).

```
  query
    ▼
  0. Classify   rule-based: decoder mode + assembly cap
    ▼
  1. Extract    heuristic keyword + entity extraction
    ▼
  2. Retrieve   BM25 (Tantivy sidecar, or SQLite FTS5) + tags + synonyms
    │           + co-activation + SR + cymatics 256-bin spectrum scoring,
    ▼           fused by RRF
  3. Re-rank    model-free coverage rerank (default) or opt-in cross-encoder
    ▼
  4. Splice     query-aware trim (model-free) or LLM compressor (opt-in)
    ▼
  5. Assemble   token budget + legibility headers (fired tiers, confidence
  + Stage 7     ◆/◇/⬦, compression ratio) + freshness gate (stale/cold/
    ▼           superseded → miss) + session delivery (elide seen docs)
  6. Persist    query+response → knowledge store (background)
    ▼
  know { } or miss { }
```

## Surfaces

Three ways in, same retrieval primitives, same JSON shapes. Direct MCP needs neither the model proxy nor the tray — a healthy headless server is sufficient. Configuration lives in `cymatix.toml`; env vars use the `CYMATIX_*` prefix. Reference: [CLI](https://github.com/mbachaud/Cymatix-Context/wiki/CLI) · [HTTP API](https://github.com/mbachaud/Cymatix-Context/wiki/HTTP-API) · [MCP and IDE Integration](https://github.com/mbachaud/Cymatix-Context/wiki/MCP-and-IDE-Integration) · [Configuration](https://github.com/mbachaud/Cymatix-Context/wiki/Configuration).

| Surface | Best for | Example |
|---|---|---|
| **CLI** | Scripts, CI, cold-start agents | `cymatix document get abc123 --json` *(legacy: `cymatix gene get`)* |
| **MCP** | Claude Code, Codex, Gemini CLI, Antigravity | `python -m cymatix_context.mcp_server` (stdio, default) or `cymatix mcp serve --http` (loopback streamable HTTP, v0.12.0+) · [client guides](docs/clients/cymatix-context.md) |
| **HTTP** | Continue IDE, `OPENAI_BASE_URL` redirect | `POST /context/packet` |

**MCP over HTTP (v0.12.0+).** `cymatix mcp serve --http [--port 11441] [--profile lean|full|remote-read]` binds loopback only and refuses non-loopback `Host`/`Origin` headers. Set `CYMATIX_MCP_HTTP_TOKEN` to require a bearer token. The `remote-read` profile exposes only the eight retrieval and document-read tools. Over HTTP, session delivery elision is off, so remote clients never share a working set.

**Plugins (v0.12.0+).** Optional add-ons, found through the `cymatix.plugins` entry-point group or a plugin directory, can add CLI commands, supervised services, launcher panels and tray items. Directory plugins load only when signed (the `plugins` extra does the check). A plugin that raises is disabled for the process and never affects core, and retrieval is unchanged with or without plugins. `cymatix plugins list` shows what loaded; configure with `[plugins]` in `cymatix.toml`. See [Configuration](https://github.com/mbachaud/Cymatix-Context/wiki/Configuration).

## The know/miss contract

- **`know { found, confidence }`** — the context is grounded; the agent may answer.
- **`miss { reason, escalate_to }`** — don't answer from the knowledge store; escalate, or refetch from `refresh_targets`. The freshness gate downgrades stale / cold / superseded results into a `miss`.
- **The shape is stable; `know` needs calibration.** At shipped settings the confidence never reaches the emit floor, so every response is a `miss` until you calibrate your store ([#535](https://github.com/mbachaud/Cymatix-Context/issues/535); how-to in [SETUP.md](docs/SETUP.md#confidence-calibration-optional-recommended-after-stage-1-bench-output-exists)). Until then, an uncalibrated `miss(reason="sparse")` does not mean nothing was found — act on the `miss` reason and the delivered context. Full semantics: [Agent Contract](https://github.com/mbachaud/Cymatix-Context/wiki/Agent-Contract).

<details>
<summary><strong>Gotchas</strong>: checked against v0.14.2, December 2026</summary>

<br>

**Setup**

- **Knowledge store path** is `genomes/main/genome.db`, not the project root. Delete it to start fresh; it auto-creates on first use.
- **The published numbers used the native extension.** Every board above retrieved through the Tantivy sidecar. A plain `pip install` has no `cymatix_native`, so it retrieves through SQLite FTS5 and delivers different gold on some beds (see the FTS5 vs Tantivy board). Build `./native` to match the receipts.
- **A write makes the Tantivy sidecar stale.** Any write after ingest sends queries back to SQLite FTS5 until the next `cymatix ingest` rebuilds the sidecar.
- **On 0.14.0 and earlier, `codec` (or `all`) turns on Kompress.** Those releases run Headroom's Kompress compressors in the splice stage whenever `headroom-ai` is importable, while every board ran with them off; set `CYMATIX_DISABLE_HEADROOM=1` there to match the receipts. Kompress is removed in 0.14.1 ([#632](https://github.com/mbachaud/Cymatix-Context/pull/632)): the splice is always the model-free trim, and the variable does nothing.
- **Old configs warn on removed keys.** Dense, SPLADE, SEMA, the cold tier, additive fusion, PKI and the COVER walk were removed in 0.14.0. Their keys still parse, warn once and are ignored; delete them.

**Retrieval behavior**

- **The synonym map is critical.** "No relevant context" usually means the query keywords don't map to the tags assigned at ingest; add them under `[synonyms]`.
- **A static store goes stale on the clock.** `freshness_basis = "clock"` (the default) decays by age, so a store nobody re-ingests turns all-stale about 15 days after ingest and the freshness gate demotes it. Set `freshness_basis = "source"` to check each document against its file instead.
- **`know` needs calibration.** At shipped settings every response is a `miss`; see the contract below.
- **Long queries and the hash seed.** On 0.14.0, queries with more than about 60 terms can rank differently under different `PYTHONHASHSEED` values (CodeRAG library docs, SWE-bench, MULoc). Fixed in 0.14.1 ([#631](https://github.com/mbachaud/Cymatix-Context/pull/631)); on 0.14.0, set `PYTHONHASHSEED=0` for reproducible runs.
- **Session delivery** (`session_delivery_enabled = true`) elides already-delivered documents per session; the ~40% multi-turn saving is an unverified design estimate. Pass `ignore_delivered: true` in the `/context` body for benchmarks.
- **Sharded stores.** From 0.14.1 a sharded store delivers about as much as a single store on the three beds compared (gold document delivered, sharded against single: CodeRAG docs 221 / 212 of 709, SWE-bench 296 / 286 of 489, CodeRAG solutions 663 / 663; [#649](https://github.com/mbachaud/Cymatix-Context/pull/649)). Queries are several times slower: median 433 ms against 69 ms on SWE-bench. It needs the native extension and a current text index on every shard; without them the older, weaker merge runs. The ~31pp recall@10 gap measured earlier on the xl bed ([#275](https://github.com/mbachaud/Cymatix-Context/issues/275)) has not been re-run. Prefer a single store when query speed matters. On 0.14.0 and earlier, sharded stores refuse most queries.

**Ingest and benchmarks**

- **The tagger changes the store.** The rules tagger (default from 0.13.2) and spaCy write different tags, entities and codons. Re-ingest after switching, and pin `tagger_impl` when comparing stores; every published bed was built with spaCy.
- **LLM tagging is not repeatable in parallel.** With `backend = "ollama"` or `"hybrid"`, parallel tagging writes different content than sequential tagging of the same files, even at temperature 0. Ingest sequentially when stores must compare.
- **The cover-index build holds the write lock.** On a store of 50k+ rows, the first start builds two indexes in the background and blocks writes for about 2.5 minutes at 947k chunks. Set `CYMATIX_COVER_INDEX_AUTOBUILD=0` and run `scripts/migrate_genes_cover_index.py` to choose when.
- **Bench scripts default to Windows paths.** Many scripts under `scripts/` and `benchmarks/` default to `F:\Projects\...`; pass corpus and bed paths explicitly elsewhere.

**Agents and IDEs**

- **The agent prompt fragment is load-bearing.** Without it, frontier models confabulate past a `miss`. Import `cymatix_context.agent_prompt.full_fragment()`.
- **Continue IDE:** use Chat mode, not Agent mode. The proxy does not route tools.

</details>

## Observability

Optional Grafana/Tempo/Loki sidecar: `scripts\setup-grafana-telem.ps1` (Windows) or `scripts/setup-grafana-telem.sh` (Linux/macOS), dashboards at `localhost:3000`. Full surface: [docs/architecture/OBSERVABILITY.md](docs/architecture/OBSERVABILITY.md) · [wiki: Observability](https://github.com/mbachaud/Cymatix-Context/wiki/Observability).

## Documentation

The **[wiki](https://github.com/mbachaud/Cymatix-Context/wiki)** is the narrative documentation — 15 pages, [Troubleshooting](https://github.com/mbachaud/Cymatix-Context/wiki/Troubleshooting) included, also rendered at <https://cymatixcontext.com/wiki/>. Questions, and arguments about the receipts: [Discord](https://discord.gg/pX7x7pA3Da).

| Repo doc | What it is |
|---|---|
| [docs/SETUP.md](docs/SETUP.md) | The canonical install path, with every nuance |
| [docs/config-reference.md](docs/config-reference.md) | Every `cymatix.toml` key, default, and flip date |
| [docs/api/endpoints.md](docs/api/endpoints.md) | Full HTTP schema |
| [docs/clients/cli.md](docs/clients/cli.md) | Full CLI reference |
| [docs/benchmarks/BASELINES.md](docs/benchmarks/BASELINES.md) | The receipt ledger and its comparability rules |
| [wiki: Lexicon](https://github.com/mbachaud/Cymatix-Context/wiki/Lexicon) | Biology-to-software lexicon ([docs/ROSETTA.md](docs/ROSETTA.md) is now a stub that points there) |

## Readiness checklist

The package is classified **Beta**. What holds today, and what does not yet:

- [x] **Retrieval at shipped defaults** runs on the CPU with no model call, and is reproducible: v0.14.0 matched the beta before its removals on every one of 7,039 questions across 10 beds.
- [x] **CLI, HTTP API and MCP over stdio** share one set of retrieval primitives and JSON shapes.
- [x] **Ingest** with the rules tagger, an auto-sized worker pool and sidecar builds, no model download.
- [x] **5,900+ automated tests** that need no external services.
- [x] **Published receipts** for every number in this README, including the losses.
- [ ] **`know` / `miss`:** the shape is stable, but `know` needs per-store calibration before it fires.
- [ ] **Native Rust kernels** are experimental ([#552](https://github.com/mbachaud/Cymatix-Context/issues/552)) and ship as source only, with no wheels.
- [x] **Code beds:** SWE-bench and MULoc deliver more than on v0.13.1 again, from 0.14.2 ([#634](https://github.com/mbachaud/Cymatix-Context/pull/634)); the setting was tuned on those same questions.
- [x] **Hash-seed independence** for very long queries, from 0.14.1 ([#631](https://github.com/mbachaud/Cymatix-Context/pull/631)).
- [ ] **Weak beds:** FinanceBench, CosQA, library docs and the BRIGHT reasoning sets are open problems.
- [ ] **Sharded path:** delivers about as much as a single store from 0.14.1 ([#649](https://github.com/mbachaud/Cymatix-Context/pull/649)), but queries are several times slower.
- [ ] **Public leaderboard:** the EnterpriseRAG-Bench entry was measured on v0.6.3 and has not been resubmitted.
- [ ] **Experimental surfaces:** the cymatics stage (not yet isolated against controls), packet trace, per-request retrieval profiles, the full-text companion profile and the external packet judge.

## License and built on

**License.** Cymatix Context is [Apache-2.0](LICENSE); see [NOTICE](NOTICE) for third-party attributions. The core install pulls only permissive dependencies (MIT, BSD or Apache-2.0). Among the extras, `launcher-tray` is the known exception: pystray is LGPL-3, installed only when you ask for that extra and never bundled in the wheel, so `all` leaves it out. `scorerift` installs a separate package under its own license. Model weights you load for opt-in paths (the spaCy pipeline, a cross-encoder) carry their own licenses; check each model card. The native extension is Apache-2.0 and compiles in Tantivy (MIT), PyO3 (Apache-2.0 or MIT) and rusqlite (MIT) with a bundled SQLite (public domain).

**Built on:**

- [SQLite](https://sqlite.org/) with FTS5 BM25: the knowledge store and the pure-Python retrieval path.
- [Tantivy](https://github.com/quickwit-oss/tantivy) through [PyO3](https://pyo3.rs/): the BM25 sidecar in the optional native extension.
- [Headroom](https://github.com/chopratejas/headroom): the optional compression proxy the launcher can run (`codec` extra).
- [spaCy](https://spacy.io/): the opt-in legacy NER tagger.
- [bge-reranker-v2-m3](https://huggingface.co/BAAI/bge-reranker-v2-m3) on [ONNX Runtime](https://onnxruntime.ai/): the opt-in GPU cross-encoder, served by the Rust rerank daemon.
- The Howard 2005 temporal context model and the Stachenfeld 2017 successor representation literature.

[BGE-M3](https://huggingface.co/BAAI/bge-m3) dense recall (off by default since 2026-08-15), SPLADE and the SEMA encoder shipped through 0.13.x and were removed in 0.14.0. Headroom's [Kompress](https://huggingface.co/chopratejas/kompress-base) splice compressors shipped through 0.14.0 and were removed in 0.14.1 ([#632](https://github.com/mbachaud/Cymatix-Context/pull/632)).
