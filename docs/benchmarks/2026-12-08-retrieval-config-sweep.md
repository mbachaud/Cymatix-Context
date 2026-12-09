# Retrieval config sweep: every retrieval path, baselined (2026-12-08)

Point-in-time record. It baselines each retrieval configuration path on its own, three combined hybrids, and one per-benchmark profile.
It covers all 10 board beds and reports accuracy with p50 / p95 / p99 latency.

**Summary.**

- **The shipped defaults reproduce the v0.13.3 release board.** On all 10 beds, the same gold was delivered for every question (0 gains, 0 losses). First-gold rank moved on at most 1 question per bed; the remaining differences are non-gold tie order.
- **Most switches do nothing on these beds.** Five arms gave identical retrieval output (every rank and delivered list) on every bed: successor representation, seeded edges, ray-trace, the seat floor and the speed paths. Eleven more changed delivered gold significantly on no bed.
- **Cross-encoders only help with `query_window` pair text.** With the shipped `rerank_pair_text = "summary"`, both cross-encoders lose gold on 7–8 of 10 beds (LoCoMo delivered 0.563 → 0.204 with bge-m3). Switched to `query_window`, bge-reranker-v2-m3 delivers more gold on 6 beds and less on 1. This needs a GPU (or a long wait on CPU).
- **Per-benchmark profiles lift delivered on 7 of 10 beds:**
  - FinanceBench 0.160 → 0.567
  - CosQA 0.496 → 0.648
  - LoCoMo 0.563 → 0.646
  - MULoc 0.409 → 0.475
  - SWE-bench 0.585 → 0.644
  - CodeRAG docs 0.309 → 0.367
  - lean ERB 947k 0.770 → 0.826

  Each costs 2–15× the shipped p50, and the profiles were chosen on the same questions they are scored on (see [Limits](#limits)).
- **Two paths hurt almost everywhere:**
  - the legacy additive fusion: 7 beds worse, 0 better;
  - the rule classifier turned off: 5 worse, 0 better. Without a class, the rerank combinator falls back to additive, so this arm matched `combinator_additive` on every metric on all 10 beds.

## Receipt

| Field | Value |
|---|---|
| Engine | `96e634a4`: beta tip at the time, which is v0.13.3 `bab78941` plus two wiki-only commits. Native ABI 10, built from the v0.13.x tree. Beta has since moved 3 commits ahead (#625, per-request retrieval profiles); none of this sweep ran on it |
| Config | Shipped `cymatix.toml` (sha256 `7977046dcc06…`). Each arm is a full copy with only its own keys changed. Every changed knob was read back through `load_config` from this tree before launch (`arm_readback.json`), and so was each profile TOML |
| Beds | The 10-bed release board: 9 snapshots from `board10-v0130-2026-12-02`, plus the lean ERB 947k bed (`erb_947k_lean_spacy_oct.db`). All are spaCy-tagged (tagger v2). Each bed was copied, and a fresh v2 Tantivy sidecar was built on the copy |
| Needles | `needles_resolved_*_full.json` / `gold_by_needle_*.json`: the same files the v0.13.3 board used, 7,039 questions in total |
| Harness | `benchmarks/dogfood/erb/ablation_ladder.py`, run with:<ul><li>one `--config` per arm, `--k 12 --limit 0 --per-query --cover-index prebuild`</li><li>`read_only` + `ignore_delivered`</li><li>`PYTHONHASHSEED=0`, `CYMATIX_DISABLE_LEARN=1`, `CYMATIX_NATIVE_SCAN_WORKERS=4`, `OMP/MKL_NUM_THREADS=6`</li></ul>The encoder daemon was off except in arms that name it |
| Host | AMD Ryzen 7 5800X (16 threads), 48 GB, NVMe, RTX 3080 Ti.<ul><li>Retrieval runs on the CPU.</li><li>The cross-encoder arms score on the GPU through the Rust ORT rerank daemon (`native/rerank-daemon`, PR #603 build, onnxruntime-gpu 1.32, `CUDAExecutionProvider`), reached through `CYMATIX_ENCODER_URL`.</li><li>Two daemons: MiniLM-L6 ONNX on `:11460` (max-length 512), and bge-reranker-v2-m3 fp16 ONNX on `:11461` (max-length 768, batch 24).</li><li>An arm whose log shows an in-process fallback or a breaker trip is voided.</li><li>On CodeRAG solutions, MiniLM on the daemon matched MiniLM on CPU torch within fp16 noise (+3/−4 delivered, r@12 0.649 vs 0.647), at p50 23 ms against 338 ms.</li></ul> |
| Load | **Sweep tables:** two streams ran at once (ERB 947k alone, and the other nine beds). About a quarter of the arms ran with 4 ladder workers, which is the *w* column in the per-bed tables. Those latencies were measured under co-load, so compare them only within a bed and at equal *w*. **Solo pass:** the shipped baseline and each bed's profile were rerun one at a time, 1 worker, nothing else on the host. Those are the latencies to cite |
| Summary receipt | [`sweep_retrieval_paths_2026-12-08.json`](../../benchmarks/native/receipts/sweep_retrieval_paths_2026-12-08.json). It holds:<ul><li>per-bed aggregates for every arm, the solo pass and the daemon A/B;</li><li>paired counts against baseline;</li><li>each profile's knobs;</li><li>the sha256 of every full per-question receipt.</li></ul>The full receipts are in the private receipts archive |

Metrics:

- *r@k* means the first gold document is at rank ≤ k in the final order. *Delivered* means gold is inside the delivered window.
- *+gain/−loss* counts needles whose gold delivery flipped against baseline on the same bed. *p* is the exact two-sided McNemar test on those flips.
- *Identical* means no needle changed rank or delivered list.
- Latency is per-question wall time inside `build_context`: retrieval and assembly, with no model call. Percentiles are nearest-rank.

## The retrieval config paths

Stage by stage, these are the knobs and switches that change what retrieval returns or how fast it returns it.
Shipped values are in bold. Arm names in `code` are the sweep arms.

**First stage (lexical candidates)**

- Tantivy v2 BM25 sidecar (**on** when `<db>.tantivy` is fresh). `CYMATIX_TANTIVY=0` falls back to SQLite FTS5 (`fts5_only`)
- `[retrieval] long_query_fts5_fallback` (**false**): queries of `long_query_fts5_min_terms` (**10**) or more terms read FTS5 (`long_query_fts5`)
- `[retrieval] tantivy_schema` (**v2**), plus `tantivy_exact_boost` / `tantivy_stem_boost` / `tantivy_meta_boost` (**1.0** each) (`tantivy_exact_x2`, `tantivy_meta_x2`)
- `fts5_weight` (**12.0**), `fts5_candidate_depth` (**0** = auto); the pre-0.13.2 weights as one arm (`weights_v0131`)

**Tier lanes (fused with the first stage)**

- Tag exact and tag prefix lanes: `tag_exact_weight` (**1.0**) and `tag_prefix_weight` (**0.5**) (`no_tag_lanes`); `tag_idf_enabled` (**false**) (`tag_idf`); `tag_df_cap`
- Lexical anchor: `lex_anchor_weight` (**0.75**) (`no_lex_anchor`)
- Filename anchor: `filename_anchor_enabled` (**true**), `filename_anchor_weight` (**4.0**) (`no_filename_anchor`)
- Synonym expansion: `[synonyms]` map (`no_synonyms`)
- Cymatics spectrum: `[cymatics] enabled` (**true**) (`no_cymatics`)
- PKI path-key index: `pki_enabled` (**false**) (`pki_on`)
- SPLADE sparse expansion: `[ingestion] splade_enabled` (**false**) (`splade_on`; only beds with `splade_terms`)
- Dense BGE-M3: `dense_embedding_enabled` (**false**): not run, since no bed has vectors
- Successor representation: `sr_enabled` (**false**) (`sr_on`)
- Entity graph: `entity_graph_retrieval_enabled` (**false**) (`entity_graph_on`)
- Seeded co-activation edges: `seeded_edges_enabled` (**false**) (`seeded_edges_on`)
- Ray-trace theta: `ray_trace_theta` (**false**) (`ray_trace_on`)
- COVER walk: `cover_walk_enabled` (**false**) (`cover_walk_on`)
- Harmonic Tier 5: has no query-time switch, and no bed has `harmonic_links`

**Fusion**

- `fusion_mode` (**rrf**; legacy `additive`) (`fusion_additive`), `rrf_k` (**20**) (`rrf_k_60`), `rrf_gate_*` (**off**)
- `blend_mode` (**scale_relative**; `off` / `legacy`) (`blend_off`)

**Candidate pool**

- BM25 shortlist: `bm25_shortlist_enabled` (**true**), `bm25_shortlist_size` (**50**) (`shortlist_200`, `shortlist_off`)
- BM25 prefilter: `bm25_prefilter_enabled` (**false**), `bm25_prefilter_size` (**200**) (`prefilter_200`)
- Filing scope: `filing_scope_enabled` (**false**) (`filing_scope`)

**Rerank**

- `rerank_enabled` (**true**) with `rerank_model` (**coverage**, model-free) (`rerank_off`), or a cross-encoder model name: MiniLM-L6 (`rerank_xenc`), bge-reranker-v2-m3 (`rerank_bge_m3`)
- `rerank_pair_text` (**summary**; `query_window` scores the source id plus a query-centred body window) (`rerank_xenc_qw`, `rerank_bge_m3_qw`)
- `rerank_depth` (**50**), `rerank_cascade_depths` (**[]**) / `rerank_cascade_tau` (**3.6**) (`rerank_xenc_cascade`, `rerank_bge_m3_cascade_qw`: 24 → 50 → 200 with a 200 shortlist, the 2026-12-06 recipe)
- `rerank_combinator_by_class` (**eps_band** for all classes) (`combinator_additive`)

**Assembly and delivery** (ranking unchanged, delivered window changes)

- `[classifier] enabled` (**true**) (`no_classifier`)
- `[budget] min_delivered_docs` (**12**) (`min_delivered_0`), `tier_seat_floor_enabled` (**true**) (`no_seat_floor`), `tight_packet_enabled` (**false**) (`tight_packet`)
- `[abstain]` gates, `expression_tokens`, `decoder_mode`

**Output-identical speed paths** (env, default on): `CYMATIX_SHORTLIST_SCOPE`, `CYMATIX_COMPACT_TIERS`, `CYMATIX_TAGIDX` (`.tagidx` sidecar), `CYMATIX_TIER_SQL_OVERLAP`. The `speed_paths_off` arm turns all four off.

**Hybrids**

- `hybrid_all_on`: every off-by-default lane on, plus bge-m3 over a 200 shortlist with summary pair text
- `hybrid_lexical_bge`: the shipped lexical stack plus that same bge-m3 rerank
- `hybrid_all_on_qw`: every lane on, plus the bge-m3 `query_window` cascade

**Not run, and why**

| Path | Why it was not run |
|---|---|
| Dense BGE-M3 lane (`dense_embedding_enabled`) | No bed carries `embedding_dense_v2` vectors (`bed_caps.jsonl`), so the arm is null by construction. It needs `scripts/backfill_bgem3_v2.py` first, which takes hours on 947k |
| SEMA boost and cold tier | No bed carries SEMA embeddings; null by construction |
| Harmonic Tier 5 | No bed has a `harmonic_links` table, and the tier has no query-time switch (`ablation_ladder` `DROPPED_ARMS`) |
| Tantivy v1 schema | Needs a second sidecar build per bed; v1 is legacy, superseded by v2 in 0.13.x |
| PLR (piecewise linear reranker) | Not on the `build_context` path; it decorates `/context/packet` only |
| `[system_one]` external judge | Sends query and item text to a third-party API, so it is out of scope for a local sweep |
| `splade_on` on 6 beds | Only 4 beds carry SPLADE vectors (CodeRAG solutions, CosQA, CodeRAG docs, SWE-bench) |
| `pki_on` on lean ERB | The lean bed has no `path_key_index` |
| `rerank_xenc_cascade` on 8 beds | A smoke run on CodeRAG solutions matched `rerank_xenc` exactly, because the depth step only fires when scores sit below tau. It ran on CodeRAG solutions and lean ERB only, and matched `rerank_xenc` on both |

## Results

### Shipped defaults: accuracy and latency (solo pass)

1 worker, nothing else on the host, shipped `cymatix.toml`. Latency is per-question `build_context` wall time in ms.

| Bed | n | r@1 | r@12 | Delivered | p50 | p95 | p99 |
|---|---:|---:|---:|---:|---:|---:|---:|
| LoCoMo | 2,378 | 0.314 | 0.563 | 0.563 | 6 | 8 | 13 |
| CodeRAG solutions | 663 | 0.976 | 1.000 | 1.000 | 6 | 6 | 7 |
| CosQA | 500 | 0.180 | 0.498 | 0.496 | 7 | 8 | 13 |
| CodeRAG docs | 709 | 0.097 | 0.309 | 0.309 | 41 | 83 | 101 |
| FinanceBench | 150 | 0.060 | 0.160 | 0.160 | 32 | 61 | 80 |
| EnronQA v2 | 500 | 0.662 | 0.948 | 0.948 | 22 | 95 | 114 |
| SWE-bench | 489 | 0.215 | 0.585 | 0.585 | 76 | 125 | 147 |
| MULoc | 680 | 0.144 | 0.409 | 0.409 | 160 | 348 | 440 |
| EnronQA padded (596,707 chunks) | 500 | 0.510 | 0.888 | 0.886 | 87 | 677 | 840 |
| lean ERB 947k | 470 | 0.526 | 0.770 | 0.770 | 688 | 1,739 | 2,565 |

These match the v0.13.3 release board (BASELINES row `2026-12-08-v0133-release-board`):

- **Delivered gold:** identical on every question of all 10 beds.
- **First-gold rank:** moved on 1 question on CodeRAG docs and 1 on EnronQA v2.
- **Delivered lists:** differ only in non-gold tie order, on up to 30 questions per bed (EnronQA padded).
- **Exact on everything:** CodeRAG solutions, CosQA and lean ERB match to the document id.

The one EnronQA padded difference between the solo run (0.886) and the sweep (0.888) is a single question whose gold sits in a tie at the window edge.

### Per-benchmark profiles

**How a profile is chosen.** Start from baseline. Add every single-path arm that delivered significantly more gold on that bed (exact McNemar p < 0.05, gain > loss). Keep the best one from each group of mutually exclusive paths. Then rerun the merged profile.

**Mutually exclusive groups:**

- the rerankers
- the fusion variants
- the first-stage variants
- the candidate-pool variants, which also exclude the cascade (it sets its own 200 shortlist)
- the delivery variants
- SPLADE with any daemon reranker

**Latency** is from the solo pass: 1 worker, cross-encoder on the GPU daemon. *Paired* is the profile against the solo baseline.

| Bed | Profile adds | Delivered: shipped → profile | r@1: shipped → profile | Paired (p) | Shipped p50 / p95 / p99 | Profile p50 / p95 / p99 |
|---|---|---|---|---|---|---|
| FinanceBench | bge-m3 `query_window` cascade + `filing_scope` | 0.160 → **0.567** | 0.060 → 0.220 | +69/−8 (< 0.001) | 32 / 61 / 80 | 414 / 942 / 1,081 |
| CosQA | bge-m3 `query_window` cascade | 0.496 → **0.648** | 0.180 → 0.328 | +84/−8 (< 0.001) | 7 / 8 / 13 | 359 / 570 / 646 |
| LoCoMo | bge-m3 `query_window` cascade | 0.563 → **0.646** | 0.314 → 0.461 | +223/−26 (< 0.001) | 6 / 8 / 13 | 114 / 283 / 314 |
| MULoc | bge-m3 `query_window` cascade | 0.409 → **0.475** | 0.144 → 0.147 | +95/−50 (< 0.001) | 160 / 348 / 440 | 1,639 / 2,187 / 3,572 |
| SWE-bench | bge-m3 `query_window` (top 50) + `long_query_fts5_fallback` | 0.585 → **0.644** | 0.215 → 0.160 | +73/−44 (0.009) | 76 / 125 / 147 | 607 / 749 / 780 |
| CodeRAG docs | `tantivy_meta_boost = 2.0` + SPLADE | 0.309 → **0.367** | 0.097 → 0.100 | +46/−5 (< 0.001) | 41 / 83 / 101 | 373 / 480 / 521 |
| lean ERB 947k | bge-m3 `query_window` cascade | 0.770 → **0.826** | 0.526 → 0.621 | +40/−14 (< 0.001) | 688 / 1,739 / 2,565 | 1,386 / 2,568 / 3,235 |
| CodeRAG solutions | nothing significant | 1.000 | 0.976 | — | 6 / 6 / 7 | same as shipped |
| EnronQA v2 | nothing significant | 0.948 | 0.662 | — | 22 / 95 / 114 | same as shipped |
| EnronQA padded | nothing significant | 0.886 | 0.510 | — | 87 / 677 / 840 | same as shipped |

**The shipped defaults stay the default.** The bge-m3 `query_window` cascade (the ERB, CosQA, LoCoMo and MULoc profile) is saved for accuracy-over-speed testing as [`benchmarks/dogfood/erb/configs/accuracy_bge_m3_qw_cascade.toml`](../../benchmarks/dogfood/erb/configs/accuracy_bge_m3_qw_cascade.toml). Its body is byte-identical to the measured arm file (sha256 `35bd7200…`), under a header that lists its four changed keys, its results and its daemon requirements. Load the whole file with `--config` or `CYMATIX_CONFIG`, and set `CYMATIX_ENCODER_URL` to the GPU rerank daemon.

Read these with care:

- **Each profile is tuned to its own bed.** `filing_scope` is FinanceBench's biggest single gain (+38/−7), but it cuts EnronQA v2 from 0.948 to 0.498 and ERB from 0.770 to 0.504. There is no one profile for all ten beds.
- **On SWE-bench the profile trades top rank for coverage.** Delivered rises, but r@1 falls from 0.215 to 0.160.
- **Not every profile fits a per-request profile on beta.** Beta's #625 `[retrieval_profiles.<name>]` overlays can carry the rerank model, pair text, cascade depths and tau, `filing_scope_enabled`, `long_query_fts5_fallback` and the Tantivy boosts. They cannot carry:
  - `bm25_shortlist_size`, which the cascade profiles set to 200;
  - SPLADE;
  - the encoder daemon URL.

  These are read when the store is built or the process starts. So a cascade profile served per request runs on the 50-document shortlist, which this sweep did not measure.

### What each path does across the 10 beds

Counts are beds where the arm delivered significantly more or less gold than baseline (exact McNemar p < 0.05).
Full numbers are in the per-bed tables below.

| Path (arm) | Beds better | Beds worse | Note |
|---|---|---|---|
| bge-m3 `query_window`, top 50 (`rerank_bge_m3_qw`) | 6 | 1 (CodeRAG docs) | The best single path. Co-loaded p50 is 0.1–2.8 s with the GPU daemon |
| bge-m3 `query_window` cascade (`rerank_bge_m3_cascade_qw`) | 5 | 1 (CodeRAG docs) | Most gold where it wins; p95 up to 9.9 s co-loaded |
| MiniLM `query_window` (`rerank_xenc_qw`) | 3 | 2 | |
| bge-m3 / MiniLM, `summary` pair text (`rerank_bge_m3`, `rerank_xenc`) | 1 / 0 | 8 / 7 | The shipped pair text throws gold away: LoCoMo 0.563 → 0.204, EnronQA v2 0.948 → 0.592 |
| SPLADE (`splade_on`) | 2 (CosQA, CodeRAG docs) | 0 | Ran on 4 beds; adds 75–490 ms at p50 |
| `tantivy_meta_x2` | 1 (CodeRAG docs) | 1 (ERB) | |
| `shortlist_200` | 1 (CosQA) | 1 (LoCoMo) | |
| FTS5 instead of Tantivy (`fts5_only`, `long_query_fts5`) | 1 (SWE-bench) | 3 / 2 | Also 1.2–5× slower at p50 |
| `filing_scope` | 1 (FinanceBench) | 5 | Bed-specific |
| `rerank_off` (model-free coverage rerank off) | 1 (CosQA) | 2 (LoCoMo, MULoc) | |
| `tantivy_exact_x2` | 0 | 4 | |
| `weights_v0131` (pre-0.13.2 lane weights) | 0 | 3 | Confirms the 0.13.2 weight flip |
| `fusion_additive` (legacy) | 0 | 7 | Confirms RRF |
| `combinator_additive`, `no_classifier` | 0 | 5 | Identical to each other on all 10 beds |
| `no_tag_lanes`, `no_filename_anchor` | 0 | 1 (MULoc) | |
| `tight_packet`, `min_delivered_0` | 0 | 9 / 7 | Ranking is unchanged; they deliver fewer documents (about 2, and 3.5–10.7 per question) |
| `hybrid_all_on`, `hybrid_lexical_bge` | 1 (FinanceBench) | 8 | Inherit the `summary` pair-text loss |
| `hybrid_all_on_qw` | 5 | 1 | About the same gold as the cascade arm alone; the extra lanes add nothing, and on the big beds cost up to 4× (ERB p50 11.5 s vs 2.9 s, co-loaded) |
| `sr_on`, `seeded_edges_on`, `ray_trace_on`, `no_seat_floor`, `speed_paths_off` | 0 | 0 | **Identical output on every bed** |
| `no_lex_anchor`, `no_cymatics`, `no_synonyms`, `tag_idf`, `pki_on`, `entity_graph_on`, `cover_walk_on`, `blend_off`, `rrf_k_60`, `shortlist_off`, `prefilter_200` | 0 | 0 | Small rank or tie moves, no significant gold change |

**The speed paths are output-identical and they matter.** On the 8 beds where both arms ran with 1 worker, turning them off raised p50 1.3–1.8× on 7. On LoCoMo the per-question time is already about 10 ms, so co-load noise dominates there (0.86×).

**What turned up, without a default change:**

- **Pair text is the biggest lever.** `rerank_pair_text = "summary"` makes every cross-encoder arm a net loss. Anyone who sets a cross-encoder `rerank_model` today gets that. The shipped default reranker, `coverage`, is model-free and unaffected.
- **No default changes in this PR.** A default flip to `query_window` for model rerankers needs its own receipt and PR.
- **Inert switches are not candidates for removal yet.** On these beds:
  - `sr_on`, `seeded_edges_on` and `ray_trace_on` change nothing.
  - `entity_graph_on` and `cover_walk_on` move no gold.

  That is evidence about these beds only.

### Reproducibility

- **Sweep baseline against the v0.13.3 board:** 0 gold flips on 10 beds (above).
- **Solo pass against the sweep:** every arm's first-gold ranks match, apart from tie jitter. The one gold flip is the EnronQA padded edge tie. The bge-m3 profiles show up to 3 first-gold rank changes per bed, from fp16 GPU numerics.
- **Rerun on the same daemon:** the CosQA profile on the same daemon matched the solo receipt to the document id.

### Rerank daemon: length-sorted batches and TensorRT (CosQA, 2026-12-09)

The cascade sends 24, 50 and 200 pairs per question. The 2026-12-08 daemon pads every batch of 24 to its longest pair.

**Length-sorted batches.** Branch `perf/rerank-daemon-length-sort`, commit `db95e3be`: the daemon scores a request's pairs in length order, then returns them in request order.

| CosQA profile, 500 questions, 1 worker | Delivered | r@1 | p50 | p95 | p99 |
|---|---:|---:|---:|---:|---:|
| Current daemon (rerun) | 0.648 | 0.328 | 376 | 591 | 686 |
| Length-sorted batches | 0.648 | 0.328 | **297** | **448** | **488** |

- **Gold is unchanged.** First-gold rank changed on 0 of 500 questions. 18 questions delivered a different non-gold document.
- **Scores shift slightly.** fp16 scores move by up to 0.1 logit when pairs land in different batches.
- **Direct check on real CosQA text (60 queries):**
  - 24 pairs (one batch): bit-identical scores at equal speed.
  - 50 pairs: p50 1.5× faster.
  - 200 pairs: p50 1.7× faster (568 → 331 ms).
  - Top-1 agreed on 180 of 180 requests.

**TensorRT FP16 (ORT 1.32 TensorRT EP, TensorRT 10.16).** The provider loads (`nvinfer_10.dll` is in the process), but there are two blockers:

- **The model splits between providers.** The fp16 export uses ORT-fused `Attention` and `FastGelu` nodes, which TensorRT cannot parse, so each of the 24 layers bounces between TensorRT and CUDA.
- **Every new input shape rebuilds the engine.** Each new batch × length shape costs 175–210 s. Cascade traffic is a new shape on nearly every request.

On a repeated shape it ran 45 ms against 61 ms on CUDA (about 1.35×). It is not usable until the daemon pins shape profiles and caches engines.

The daemon's `/health` endpoint reports the provider it asked for, not the one that loaded. Check `nvidia-smi` and the loaded modules before trusting it: a restart without the CUDA and cuDNN DLLs on PATH ran on the CPU while `/health` still said CUDA.

### Per-bed tables

<details>
<summary>All arms, all 10 beds (co-loaded sweep latencies; <em>w</em> = ladder workers)</summary>

#### locomo (n=2378)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 13 | 17 | 21 | 1 |  |  |  |
| fts5_only | 0.302 | 0.425 | 0.541 | 0.376 | 0.542 | 12.0 | 15 | 23 | 26 | 1 | +23/-74 | 0.000 | no |
| long_query_fts5 | 0.314 | 0.439 | 0.564 | 0.391 | 0.563 | 12.0 | 11 | 19 | 23 | 1 | +2/-1 | 1.000 | no |
| tantivy_exact_x2 | 0.308 | 0.434 | 0.554 | 0.383 | 0.553 | 12.0 | 11 | 13 | 18 | 1 | +3/-26 | 0.000 | no |
| tantivy_meta_x2 | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 8.6 | 14 | 22 | 4 | +0/-0 | 1.000 | no |
| weights_v0131 | 0.291 | 0.409 | 0.551 | 0.365 | 0.551 | 12.0 | 11 | 16 | 29 | 4 | +24/-52 | 0.002 | no |
| fusion_additive | 0.302 | 0.420 | 0.558 | 0.376 | 0.554 | 12.0 | 11 | 16 | 25 | 1 | +27/-49 | 0.015 | no |
| rrf_k_60 | 0.308 | 0.427 | 0.560 | 0.383 | 0.559 | 12.0 | 9.3 | 12 | 14 | 1 | +5/-14 | 0.064 | no |
| blend_off | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 6.7 | 9.0 | 11 | 1 | +1/-0 | 1.000 | no |
| rerank_off | 0.275 | 0.425 | 0.556 | 0.364 | 0.556 | 12.0 | 7.0 | 9.6 | 12 | 1 | +19/-37 | 0.022 | no |
| rerank_xenc | 0.028 | 0.064 | 0.223 | 0.067 | 0.224 | 12.0 | 22 | 38 | 45 | 1 | +72/-878 | 0.000 | no |
| rerank_bge_m3 | 0.029 | 0.060 | 0.202 | 0.062 | 0.204 | 12.0 | 63 | 85 | 95 | 1 | +68/-923 | 0.000 | no |
| rerank_xenc_qw | 0.407 | 0.526 | 0.619 | 0.476 | 0.619 | 12.0 | 29 | 46 | 54 | 1 | +169/-37 | 0.000 | no |
| rerank_bge_m3_qw | 0.462 | 0.574 | 0.638 | 0.524 | 0.638 | 12.0 | 117 | 200 | 223 | 1 | +193/-16 | 0.000 | no |
| rerank_bge_m3_cascade_qw | 0.461 | 0.578 | 0.647 | 0.526 | 0.646 | 12.0 | 165 | 451 | 618 | 1 | +223/-26 | 0.000 | no |
| combinator_additive | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 10 | 13 | 15 | 1 | +0/-0 | 1.000 | no |
| no_tag_lanes | 0.310 | 0.440 | 0.564 | 0.389 | 0.564 | 12.0 | 9.8 | 13 | 14 | 1 | +4/-2 | 0.688 | no |
| no_lex_anchor | 0.312 | 0.440 | 0.563 | 0.389 | 0.563 | 12.0 | 9.3 | 13 | 14 | 1 | +2/-2 | 1.000 | no |
| no_filename_anchor | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 9.7 | 13 | 15 | 1 | +0/-0 | 1.000 | yes |
| no_cymatics | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 7.5 | 11 | 14 | 1 | +1/-0 | 1.000 | no |
| no_synonyms | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 9.5 | 13 | 15 | 1 | +0/-0 | 1.000 | no |
| tag_idf | 0.313 | 0.438 | 0.563 | 0.390 | 0.563 | 12.0 | 9.3 | 13 | 15 | 1 | +0/-0 | 1.000 | no |
| pki_on | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 9.7 | 13 | 16 | 1 | +0/-0 | 1.000 | yes |
| sr_on | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 13 | 24 | 30 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.314 | 0.441 | 0.563 | 0.391 | 0.562 | 12.0 | 11 | 15 | 20 | 1 | +1/-3 | 0.625 | no |
| seeded_edges_on | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 9.3 | 13 | 19 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 9.5 | 13 | 15 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.314 | 0.439 | 0.555 | 0.389 | 0.563 | 12.0 | 10 | 14 | 16 | 1 | +0/-0 | 1.000 | no |
| shortlist_200 | 0.311 | 0.436 | 0.556 | 0.386 | 0.556 | 12.0 | 11 | 17 | 21 | 1 | +0/-17 | 0.000 | no |
| shortlist_off | 0.314 | 0.438 | 0.562 | 0.390 | 0.562 | 12.0 | 10 | 15 | 18 | 1 | +0/-3 | 0.250 | no |
| prefilter_200 | 0.308 | 0.434 | 0.560 | 0.385 | 0.560 | 12.0 | 11 | 14 | 15 | 1 | +4/-11 | 0.118 | no |
| filing_scope | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 9.4 | 13 | 16 | 1 | +0/-0 | 1.000 | yes |
| tight_packet | 0.314 | 0.439 | 0.563 | 0.390 | 0.393 | 1.9 | 8.9 | 12 | 15 | 1 | +0/-405 | 0.000 | no |
| no_seat_floor | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 9.2 | 12 | 15 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.314 | 0.439 | 0.563 | 0.390 | 0.501 | 7.3 | 9.1 | 12 | 14 | 1 | +0/-147 | 0.000 | no |
| no_classifier | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 9.1 | 12 | 14 | 1 | +0/-0 | 1.000 | no |
| speed_paths_off | 0.314 | 0.439 | 0.563 | 0.390 | 0.563 | 12.0 | 11 | 15 | 18 | 1 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.026 | 0.049 | 0.144 | 0.049 | 0.145 | 12.0 | 88 | 189 | 219 | 1 | +52/-1047 | 0.000 | no |
| hybrid_lexical_bge | 0.026 | 0.049 | 0.144 | 0.049 | 0.144 | 12.0 | 83 | 182 | 211 | 1 | +52/-1049 | 0.000 | no |
| hybrid_all_on_qw | 0.461 | 0.578 | 0.647 | 0.526 | 0.646 | 12.0 | 149 | 370 | 488 | 1 | +224/-26 | 0.000 | no |
| profile_locomo | 0.461 | 0.578 | 0.647 | 0.526 | 0.646 | 12.0 | 613 | 3633 | 5027 | 4 | +223/-26 | 0.000 | no |

#### coderag_solutions (n=663)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 7.2 | 11 | 14 | 1 |  |  |  |
| fts5_only | 0.971 | 0.998 | 1.000 | 0.985 | 1.000 | 12.0 | 9.1 | 13 | 14 | 1 | +0/-0 | 1.000 | no |
| long_query_fts5 | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 7.5 | 11 | 13 | 1 | +0/-0 | 1.000 | no |
| tantivy_exact_x2 | 0.977 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.0 | 7.5 | 9.0 | 1 | +0/-0 | 1.000 | no |
| tantivy_meta_x2 | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 7.5 | 13 | 24 | 4 | +0/-0 | 1.000 | no |
| weights_v0131 | 0.950 | 0.994 | 1.000 | 0.972 | 0.997 | 12.0 | 7.3 | 13 | 28 | 4 | +0/-2 | 0.500 | no |
| fusion_additive | 0.949 | 0.992 | 1.000 | 0.971 | 0.985 | 12.0 | 6.1 | 8.4 | 10 | 1 | +0/-10 | 0.002 | no |
| rrf_k_60 | 0.970 | 0.998 | 1.000 | 0.984 | 1.000 | 12.0 | 6.4 | 8.3 | 9.7 | 1 | +0/-0 | 1.000 | no |
| blend_off | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 5.1 | 7.6 | 8.6 | 1 | +0/-0 | 1.000 | no |
| rerank_off | 0.897 | 0.992 | 1.000 | 0.945 | 1.000 | 12.0 | 5.4 | 7.7 | 9.4 | 1 | +0/-0 | 1.000 | no |
| rerank_xenc | 0.377 | 0.451 | 0.649 | 0.437 | 0.650 | 12.0 | 23 | 49 | 61 | 1 | +0/-232 | 0.000 | no |
| rerank_xenc_cascade | 0.377 | 0.451 | 0.649 | 0.437 | 0.650 | 12.0 | 54 | 130 | 158 | 4 | +0/-232 | 0.000 | no |
| rerank_bge_m3 | 0.633 | 0.771 | 0.903 | 0.716 | 0.903 | 12.0 | 83 | 183 | 234 | 1 | +0/-64 | 0.000 | no |
| rerank_xenc_qw | 0.976 | 0.998 | 1.000 | 0.987 | 1.000 | 12.0 | 149 | 288 | 297 | 4 | +0/-0 | 1.000 | no |
| rerank_bge_m3_qw | 0.989 | 1.000 | 1.000 | 0.994 | 1.000 | 12.0 | 769 | 1488 | 2021 | 4 | +0/-0 | 1.000 | no |
| rerank_bge_m3_cascade_qw | 0.988 | 1.000 | 1.000 | 0.994 | 1.000 | 12.0 | 349 | 1979 | 2664 | 4 | +0/-0 | 1.000 | no |
| combinator_additive | 0.976 | 1.000 | 1.000 | 0.988 | 0.989 | 11.9 | 6.7 | 10 | 11 | 1 | +0/-7 | 0.016 | no |
| no_tag_lanes | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.6 | 8.7 | 10 | 1 | +0/-0 | 1.000 | no |
| no_lex_anchor | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.5 | 7.8 | 9.3 | 1 | +0/-0 | 1.000 | no |
| no_filename_anchor | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.6 | 8.3 | 9.8 | 1 | +0/-0 | 1.000 | yes |
| no_cymatics | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 5.3 | 6.8 | 8.4 | 1 | +0/-0 | 1.000 | no |
| no_synonyms | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.5 | 8.7 | 11 | 1 | +0/-0 | 1.000 | no |
| tag_idf | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.5 | 8.9 | 11 | 1 | +0/-0 | 1.000 | no |
| pki_on | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.7 | 9.0 | 11 | 1 | +0/-0 | 1.000 | no |
| splade_on | 0.974 | 1.000 | 1.000 | 0.987 | 1.000 | 12.0 | 83 | 121 | 149 | 1 | +0/-0 | 1.000 | no |
| sr_on | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 7.7 | 13 | 17 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 7.6 | 11 | 13 | 1 | +0/-0 | 1.000 | no |
| seeded_edges_on | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.8 | 9.3 | 10 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.6 | 8.7 | 11 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.7 | 8.7 | 10 | 1 | +0/-0 | 1.000 | no |
| shortlist_200 | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 10 | 19 | 27 | 1 | +0/-0 | 1.000 | no |
| shortlist_off | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.8 | 9.0 | 11 | 1 | +0/-0 | 1.000 | no |
| prefilter_200 | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 8.5 | 12 | 16 | 1 | +0/-0 | 1.000 | no |
| filing_scope | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.5 | 9.0 | 11 | 1 | +0/-0 | 1.000 | yes |
| tight_packet | 0.976 | 1.000 | 1.000 | 0.988 | 0.998 | 1.8 | 6.3 | 7.8 | 9.3 | 1 | +0/-1 | 1.000 | no |
| no_seat_floor | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.3 | 7.8 | 9.1 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 10.5 | 6.4 | 8.1 | 9.2 | 1 | +0/-0 | 1.000 | no |
| no_classifier | 0.976 | 1.000 | 1.000 | 0.988 | 0.989 | 11.9 | 6.6 | 8.6 | 10 | 1 | +0/-7 | 0.016 | no |
| speed_paths_off | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 9.4 | 14 | 19 | 1 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.624 | 0.760 | 0.891 | 0.707 | 0.890 | 12.0 | 441 | 1064 | 1390 | 4 | +0/-73 | 0.000 | no |
| hybrid_lexical_bge | 0.624 | 0.760 | 0.891 | 0.707 | 0.890 | 12.0 | 443 | 1063 | 1424 | 4 | +0/-73 | 0.000 | no |
| hybrid_all_on_qw | 0.988 | 1.000 | 1.000 | 0.994 | 1.000 | 12.0 | 349 | 1979 | 2617 | 4 | +0/-0 | 1.000 | no |
| profile_coderag_solutions | 0.976 | 1.000 | 1.000 | 0.988 | 1.000 | 12.0 | 6.5 | 9.9 | 23 | 4 | +0/-0 | 1.000 | yes |

#### cosqa (n=500)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 9.5 | 13 | 18 | 1 |  |  |  |
| fts5_only | 0.162 | 0.302 | 0.494 | 0.257 | 0.490 | 12.0 | 11 | 16 | 22 | 1 | +18/-21 | 0.749 | no |
| long_query_fts5 | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 8.9 | 13 | 16 | 1 | +0/-0 | 1.000 | yes |
| tantivy_exact_x2 | 0.174 | 0.308 | 0.484 | 0.263 | 0.484 | 12.0 | 9.7 | 13 | 16 | 1 | +2/-8 | 0.109 | no |
| tantivy_meta_x2 | 0.182 | 0.322 | 0.498 | 0.271 | 0.496 | 12.0 | 13 | 19 | 30 | 4 | +0/-0 | 1.000 | no |
| weights_v0131 | 0.106 | 0.186 | 0.418 | 0.175 | 0.414 | 12.0 | 12 | 19 | 31 | 4 | +3/-44 | 0.000 | no |
| fusion_additive | 0.100 | 0.178 | 0.396 | 0.167 | 0.370 | 12.0 | 11 | 15 | 17 | 1 | +0/-63 | 0.000 | no |
| rrf_k_60 | 0.142 | 0.274 | 0.484 | 0.233 | 0.482 | 12.0 | 8.8 | 13 | 15 | 1 | +2/-9 | 0.065 | no |
| blend_off | 0.180 | 0.322 | 0.498 | 0.270 | 0.498 | 12.0 | 7.0 | 9.8 | 13 | 1 | +1/-0 | 1.000 | no |
| rerank_off | 0.158 | 0.332 | 0.522 | 0.266 | 0.520 | 12.0 | 7.0 | 9.8 | 12 | 1 | +15/-3 | 0.008 | no |
| rerank_xenc | 0.166 | 0.318 | 0.482 | 0.258 | 0.480 | 12.0 | 25 | 41 | 47 | 1 | +43/-51 | 0.470 | no |
| rerank_bge_m3 | 0.218 | 0.360 | 0.540 | 0.310 | 0.538 | 12.0 | 82 | 98 | 107 | 1 | +59/-38 | 0.042 | no |
| rerank_xenc_qw | 0.224 | 0.382 | 0.550 | 0.321 | 0.548 | 12.0 | 41 | 71 | 83 | 1 | +48/-22 | 0.003 | no |
| rerank_bge_m3_qw | 0.332 | 0.498 | 0.648 | 0.434 | 0.644 | 12.0 | 156 | 270 | 331 | 1 | +80/-6 | 0.000 | no |
| rerank_bge_m3_cascade_qw | 0.328 | 0.502 | 0.652 | 0.434 | 0.648 | 12.0 | 612 | 1116 | 1329 | 1 | +84/-8 | 0.000 | no |
| combinator_additive | 0.080 | 0.134 | 0.344 | 0.132 | 0.294 | 11.1 | 8.8 | 12 | 15 | 1 | +0/-101 | 0.000 | no |
| no_tag_lanes | 0.182 | 0.324 | 0.504 | 0.275 | 0.504 | 12.0 | 9.2 | 12 | 16 | 1 | +4/-0 | 0.125 | no |
| no_lex_anchor | 0.182 | 0.324 | 0.496 | 0.273 | 0.498 | 12.0 | 8.8 | 12 | 13 | 1 | +1/-0 | 1.000 | no |
| no_filename_anchor | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 8.9 | 13 | 15 | 1 | +0/-0 | 1.000 | yes |
| no_cymatics | 0.180 | 0.322 | 0.498 | 0.270 | 0.498 | 12.0 | 7.8 | 11 | 15 | 1 | +1/-0 | 1.000 | no |
| no_synonyms | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 9.4 | 13 | 16 | 1 | +0/-0 | 1.000 | no |
| tag_idf | 0.184 | 0.320 | 0.496 | 0.272 | 0.494 | 12.0 | 11 | 14 | 17 | 1 | +0/-1 | 1.000 | no |
| pki_on | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 9.5 | 13 | 17 | 1 | +0/-0 | 1.000 | no |
| splade_on | 0.180 | 0.338 | 0.516 | 0.277 | 0.514 | 12.0 | 111 | 146 | 171 | 1 | +13/-4 | 0.049 | no |
| sr_on | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 16 | 21 | 28 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.176 | 0.320 | 0.496 | 0.267 | 0.494 | 12.0 | 11 | 15 | 19 | 1 | +0/-1 | 1.000 | no |
| seeded_edges_on | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 9.2 | 13 | 16 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 9.2 | 13 | 16 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.180 | 0.322 | 0.482 | 0.268 | 0.496 | 12.0 | 9.7 | 14 | 17 | 1 | +0/-0 | 1.000 | no |
| shortlist_200 | 0.206 | 0.342 | 0.512 | 0.294 | 0.512 | 12.0 | 13 | 19 | 26 | 1 | +8/-0 | 0.008 | no |
| shortlist_off | 0.184 | 0.324 | 0.498 | 0.273 | 0.496 | 12.0 | 12 | 16 | 19 | 1 | +0/-0 | 1.000 | no |
| prefilter_200 | 0.174 | 0.318 | 0.496 | 0.265 | 0.494 | 12.0 | 11 | 14 | 16 | 1 | +2/-3 | 1.000 | no |
| filing_scope | 0.182 | 0.324 | 0.498 | 0.271 | 0.496 | 12.0 | 9.1 | 13 | 16 | 1 | +1/-1 | 1.000 | no |
| tight_packet | 0.180 | 0.322 | 0.498 | 0.270 | 0.246 | 1.9 | 9.2 | 12 | 15 | 1 | +0/-125 | 0.000 | no |
| no_seat_floor | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 9.4 | 13 | 18 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.180 | 0.322 | 0.498 | 0.270 | 0.482 | 10.7 | 9.1 | 12 | 16 | 1 | +0/-7 | 0.016 | no |
| no_classifier | 0.080 | 0.134 | 0.344 | 0.132 | 0.294 | 11.1 | 8.9 | 12 | 16 | 1 | +0/-101 | 0.000 | no |
| speed_paths_off | 0.180 | 0.322 | 0.498 | 0.270 | 0.496 | 12.0 | 13 | 16 | 22 | 1 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.220 | 0.352 | 0.522 | 0.307 | 0.518 | 12.0 | 188 | 298 | 310 | 1 | +59/-48 | 0.334 | no |
| hybrid_lexical_bge | 0.220 | 0.352 | 0.522 | 0.307 | 0.518 | 12.0 | 180 | 289 | 304 | 1 | +59/-48 | 0.334 | no |
| hybrid_all_on_qw | 0.328 | 0.502 | 0.652 | 0.434 | 0.652 | 12.0 | 412 | 959 | 1243 | 1 | +86/-8 | 0.000 | no |
| profile_cosqa | 0.328 | 0.502 | 0.652 | 0.434 | 0.648 | 12.0 | 1341 | 2125 | 2416 | 4 | +84/-8 | 0.000 | no |

#### coderag_docs (n=709)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 62 | 126 | 146 | 1 |  |  |  |
| fts5_only | 0.069 | 0.151 | 0.244 | 0.120 | 0.244 | 12.0 | 107 | 188 | 249 | 1 | +7/-53 | 0.000 | no |
| long_query_fts5 | 0.071 | 0.152 | 0.255 | 0.124 | 0.255 | 12.0 | 111 | 191 | 260 | 1 | +4/-42 | 0.000 | no |
| tantivy_exact_x2 | 0.078 | 0.172 | 0.269 | 0.135 | 0.271 | 12.0 | 65 | 132 | 153 | 1 | +1/-28 | 0.000 | no |
| tantivy_meta_x2 | 0.106 | 0.197 | 0.347 | 0.170 | 0.347 | 12.0 | 74 | 149 | 171 | 4 | +34/-7 | 0.000 | no |
| weights_v0131 | 0.051 | 0.121 | 0.285 | 0.107 | 0.283 | 12.0 | 75 | 151 | 182 | 4 | +12/-30 | 0.008 | no |
| fusion_additive | 0.034 | 0.072 | 0.197 | 0.067 | 0.185 | 12.0 | 91 | 179 | 220 | 1 | +22/-110 | 0.000 | no |
| rrf_k_60 | 0.087 | 0.158 | 0.300 | 0.142 | 0.298 | 12.0 | 50 | 103 | 118 | 1 | +8/-16 | 0.152 | no |
| blend_off | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 50 | 102 | 131 | 1 | +0/-0 | 1.000 | no |
| rerank_off | 0.118 | 0.178 | 0.315 | 0.166 | 0.315 | 12.0 | 60 | 134 | 164 | 1 | +16/-12 | 0.572 | no |
| rerank_xenc | 0.042 | 0.092 | 0.214 | 0.084 | 0.213 | 12.0 | 123 | 194 | 237 | 1 | +46/-114 | 0.000 | no |
| rerank_bge_m3 | 0.039 | 0.078 | 0.223 | 0.076 | 0.221 | 12.0 | 258 | 511 | 634 | 1 | +48/-110 | 0.000 | no |
| rerank_xenc_qw | 0.052 | 0.114 | 0.245 | 0.100 | 0.243 | 12.0 | 137 | 225 | 269 | 1 | +40/-87 | 0.000 | no |
| rerank_bge_m3_qw | 0.073 | 0.133 | 0.251 | 0.118 | 0.251 | 12.0 | 503 | 593 | 652 | 1 | +49/-90 | 0.001 | no |
| rerank_bge_m3_cascade_qw | 0.065 | 0.121 | 0.262 | 0.114 | 0.262 | 12.0 | 1446 | 1957 | 2150 | 1 | +58/-91 | 0.009 | no |
| combinator_additive | 0.099 | 0.168 | 0.316 | 0.153 | 0.306 | 12.0 | 64 | 131 | 157 | 1 | +9/-11 | 0.824 | no |
| no_tag_lanes | 0.090 | 0.169 | 0.313 | 0.147 | 0.313 | 12.0 | 64 | 122 | 141 | 1 | +4/-1 | 0.375 | no |
| no_lex_anchor | 0.097 | 0.169 | 0.312 | 0.150 | 0.310 | 12.0 | 58 | 108 | 130 | 1 | +2/-1 | 1.000 | no |
| no_filename_anchor | 0.100 | 0.171 | 0.307 | 0.152 | 0.306 | 12.0 | 54 | 109 | 130 | 1 | +3/-5 | 0.727 | no |
| no_cymatics | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 64 | 132 | 150 | 1 | +0/-0 | 1.000 | no |
| no_synonyms | 0.096 | 0.166 | 0.309 | 0.149 | 0.309 | 12.0 | 66 | 135 | 162 | 1 | +0/-0 | 1.000 | no |
| tag_idf | 0.094 | 0.162 | 0.310 | 0.148 | 0.310 | 12.0 | 69 | 136 | 161 | 1 | +3/-2 | 1.000 | no |
| pki_on | 0.097 | 0.169 | 0.310 | 0.151 | 0.309 | 12.0 | 73 | 148 | 168 | 1 | +4/-4 | 1.000 | no |
| splade_on | 0.092 | 0.188 | 0.344 | 0.160 | 0.344 | 12.0 | 466 | 634 | 713 | 1 | +29/-4 | 0.000 | no |
| sr_on | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 189 | 402 | 471 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 86 | 157 | 179 | 1 | +0/-0 | 1.000 | no |
| seeded_edges_on | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 60 | 123 | 144 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 63 | 129 | 159 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.097 | 0.166 | 0.272 | 0.147 | 0.312 | 12.0 | 76 | 143 | 159 | 1 | +2/-0 | 0.500 | no |
| shortlist_200 | 0.096 | 0.165 | 0.313 | 0.150 | 0.312 | 12.0 | 80 | 155 | 182 | 1 | +4/-2 | 0.688 | no |
| shortlist_off | 0.097 | 0.166 | 0.307 | 0.150 | 0.307 | 12.0 | 110 | 219 | 275 | 1 | +1/-2 | 1.000 | no |
| prefilter_200 | 0.086 | 0.171 | 0.299 | 0.145 | 0.298 | 12.0 | 63 | 132 | 154 | 1 | +4/-12 | 0.077 | no |
| filing_scope | 0.094 | 0.168 | 0.312 | 0.149 | 0.312 | 12.0 | 72 | 159 | 192 | 1 | +7/-5 | 0.774 | no |
| tight_packet | 0.097 | 0.166 | 0.309 | 0.150 | 0.144 | 2.0 | 61 | 128 | 148 | 1 | +0/-117 | 0.000 | no |
| no_seat_floor | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 64 | 136 | 157 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.097 | 0.166 | 0.309 | 0.150 | 0.238 | 6.9 | 65 | 134 | 153 | 1 | +0/-50 | 0.000 | no |
| no_classifier | 0.099 | 0.168 | 0.316 | 0.153 | 0.306 | 12.0 | 65 | 131 | 152 | 1 | +9/-11 | 0.824 | no |
| speed_paths_off | 0.097 | 0.166 | 0.309 | 0.150 | 0.309 | 12.0 | 104 | 206 | 257 | 1 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.034 | 0.062 | 0.154 | 0.060 | 0.155 | 12.0 | 873 | 1880 | 2434 | 1 | +45/-154 | 0.000 | no |
| hybrid_lexical_bge | 0.034 | 0.061 | 0.154 | 0.059 | 0.155 | 12.0 | 770 | 1824 | 2183 | 1 | +45/-154 | 0.000 | no |
| hybrid_all_on_qw | 0.065 | 0.117 | 0.261 | 0.114 | 0.261 | 12.0 | 2166 | 3877 | 4292 | 1 | +57/-91 | 0.006 | no |
| profile_coderag_docs | 0.100 | 0.219 | 0.367 | 0.179 | 0.367 | 12.0 | 565 | 741 | 804 | 4 | +46/-5 | 0.000 | no |

#### financebench (n=150)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 47 | 100 | 122 | 1 |  |  |  |
| fts5_only | 0.067 | 0.093 | 0.153 | 0.090 | 0.153 | 12.0 | 140 | 238 | 278 | 1 | +2/-3 | 1.000 | no |
| long_query_fts5 | 0.067 | 0.080 | 0.153 | 0.086 | 0.153 | 12.0 | 132 | 239 | 266 | 1 | +1/-2 | 1.000 | no |
| tantivy_exact_x2 | 0.060 | 0.093 | 0.147 | 0.084 | 0.147 | 12.0 | 45 | 97 | 133 | 1 | +0/-2 | 0.500 | no |
| tantivy_meta_x2 | 0.060 | 0.087 | 0.173 | 0.087 | 0.173 | 12.0 | 57 | 116 | 146 | 4 | +2/-0 | 0.500 | no |
| weights_v0131 | 0.047 | 0.100 | 0.160 | 0.083 | 0.160 | 12.0 | 52 | 117 | 149 | 4 | +1/-1 | 1.000 | no |
| fusion_additive | 0.053 | 0.087 | 0.153 | 0.078 | 0.153 | 12.0 | 79 | 167 | 219 | 1 | +3/-4 | 1.000 | no |
| rrf_k_60 | 0.053 | 0.080 | 0.160 | 0.082 | 0.160 | 12.0 | 51 | 108 | 151 | 1 | +0/-0 | 1.000 | no |
| blend_off | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 42 | 102 | 138 | 1 | +0/-0 | 1.000 | no |
| rerank_off | 0.073 | 0.087 | 0.167 | 0.093 | 0.167 | 12.0 | 39 | 78 | 88 | 1 | +2/-1 | 1.000 | no |
| rerank_xenc | 0.047 | 0.087 | 0.147 | 0.073 | 0.147 | 12.0 | 74 | 124 | 155 | 1 | +8/-10 | 0.815 | no |
| rerank_bge_m3 | 0.073 | 0.127 | 0.207 | 0.106 | 0.207 | 12.0 | 133 | 181 | 211 | 1 | +10/-3 | 0.092 | no |
| rerank_xenc_qw | 0.087 | 0.100 | 0.227 | 0.114 | 0.227 | 12.0 | 232 | 312 | 333 | 1 | +14/-4 | 0.031 | no |
| rerank_bge_m3_qw | 0.153 | 0.193 | 0.253 | 0.183 | 0.253 | 12.0 | 635 | 1021 | 1056 | 1 | +15/-1 | 0.001 | no |
| rerank_bge_m3_cascade_qw | 0.173 | 0.227 | 0.367 | 0.224 | 0.367 | 12.0 | 1481 | 2587 | 2956 | 1 | +32/-1 | 0.000 | no |
| combinator_additive | 0.060 | 0.080 | 0.180 | 0.089 | 0.173 | 11.7 | 43 | 91 | 107 | 1 | +3/-1 | 0.625 | no |
| no_tag_lanes | 0.060 | 0.080 | 0.153 | 0.084 | 0.153 | 12.0 | 43 | 85 | 109 | 1 | +0/-1 | 1.000 | no |
| no_lex_anchor | 0.060 | 0.080 | 0.147 | 0.083 | 0.147 | 12.0 | 41 | 71 | 94 | 1 | +0/-2 | 0.500 | no |
| no_filename_anchor | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 46 | 89 | 152 | 1 | +0/-0 | 1.000 | yes |
| no_cymatics | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 40 | 90 | 101 | 1 | +0/-0 | 1.000 | no |
| no_synonyms | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 44 | 86 | 120 | 1 | +0/-0 | 1.000 | no |
| tag_idf | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 51 | 97 | 131 | 1 | +0/-0 | 1.000 | no |
| pki_on | 0.060 | 0.080 | 0.153 | 0.084 | 0.153 | 12.0 | 46 | 95 | 122 | 1 | +0/-1 | 1.000 | no |
| sr_on | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 198 | 424 | 572 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 102 | 183 | 201 | 1 | +0/-0 | 1.000 | no |
| seeded_edges_on | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 44 | 94 | 128 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 48 | 98 | 127 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.060 | 0.080 | 0.140 | 0.082 | 0.160 | 12.0 | 57 | 111 | 151 | 1 | +0/-0 | 1.000 | no |
| shortlist_200 | 0.060 | 0.087 | 0.147 | 0.085 | 0.147 | 12.0 | 59 | 112 | 166 | 1 | +0/-2 | 0.500 | no |
| shortlist_off | 0.060 | 0.080 | 0.153 | 0.083 | 0.153 | 12.0 | 78 | 169 | 227 | 1 | +0/-1 | 1.000 | no |
| prefilter_200 | 0.060 | 0.080 | 0.160 | 0.085 | 0.167 | 12.0 | 41 | 61 | 79 | 1 | +1/-0 | 1.000 | no |
| filing_scope | 0.093 | 0.167 | 0.367 | 0.154 | 0.367 | 11.9 | 47 | 97 | 128 | 1 | +38/-7 | 0.000 | no |
| tight_packet | 0.060 | 0.080 | 0.160 | 0.084 | 0.073 | 2.0 | 43 | 86 | 115 | 1 | +0/-13 | 0.000 | no |
| no_seat_floor | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 44 | 87 | 122 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.060 | 0.080 | 0.160 | 0.084 | 0.133 | 8.0 | 46 | 92 | 117 | 1 | +0/-4 | 0.125 | no |
| no_classifier | 0.060 | 0.080 | 0.180 | 0.089 | 0.173 | 11.7 | 47 | 103 | 121 | 1 | +3/-1 | 0.625 | no |
| speed_paths_off | 0.060 | 0.080 | 0.160 | 0.084 | 0.160 | 12.0 | 81 | 155 | 226 | 1 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.080 | 0.147 | 0.280 | 0.133 | 0.280 | 12.0 | 479 | 771 | 892 | 1 | +27/-9 | 0.004 | no |
| hybrid_lexical_bge | 0.080 | 0.147 | 0.280 | 0.134 | 0.280 | 12.0 | 293 | 393 | 465 | 1 | +27/-9 | 0.004 | no |
| hybrid_all_on_qw | 0.173 | 0.227 | 0.367 | 0.224 | 0.367 | 12.0 | 1735 | 2885 | 3495 | 1 | +32/-1 | 0.000 | no |
| profile_financebench | 0.220 | 0.367 | 0.567 | 0.319 | 0.567 | 11.9 | 1342 | 3530 | 3692 | 4 | +69/-8 | 0.000 | no |

#### enronqa_v2 (n=500)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 31 | 138 | 160 | 1 |  |  |  |
| fts5_only | 0.642 | 0.842 | 0.940 | 0.752 | 0.940 | 12.0 | 112 | 244 | 309 | 1 | +1/-5 | 0.219 | no |
| long_query_fts5 | 0.644 | 0.844 | 0.946 | 0.753 | 0.946 | 12.0 | 103 | 242 | 309 | 1 | +1/-2 | 1.000 | no |
| tantivy_exact_x2 | 0.650 | 0.836 | 0.948 | 0.755 | 0.948 | 12.0 | 31 | 130 | 166 | 1 | +1/-1 | 1.000 | no |
| tantivy_meta_x2 | 0.656 | 0.842 | 0.946 | 0.759 | 0.946 | 12.0 | 40 | 165 | 202 | 4 | +0/-1 | 1.000 | no |
| weights_v0131 | 0.572 | 0.784 | 0.938 | 0.696 | 0.938 | 12.0 | 38 | 164 | 194 | 4 | +1/-6 | 0.125 | no |
| fusion_additive | 0.394 | 0.588 | 0.816 | 0.512 | 0.796 | 12.0 | 44 | 214 | 254 | 1 | +2/-78 | 0.000 | no |
| rrf_k_60 | 0.634 | 0.842 | 0.948 | 0.747 | 0.948 | 12.0 | 33 | 142 | 165 | 1 | +0/-0 | 1.000 | no |
| blend_off | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 31 | 138 | 168 | 1 | +0/-0 | 1.000 | no |
| rerank_off | 0.558 | 0.838 | 0.948 | 0.710 | 0.948 | 12.0 | 28 | 127 | 157 | 1 | +1/-1 | 1.000 | no |
| rerank_xenc | 0.226 | 0.348 | 0.576 | 0.314 | 0.576 | 12.0 | 58 | 162 | 201 | 1 | +4/-190 | 0.000 | no |
| rerank_bge_m3 | 0.236 | 0.374 | 0.594 | 0.330 | 0.592 | 12.0 | 114 | 223 | 276 | 1 | +5/-183 | 0.000 | no |
| rerank_xenc_qw | 0.640 | 0.818 | 0.932 | 0.742 | 0.932 | 12.0 | 250 | 326 | 379 | 4 | +10/-18 | 0.185 | no |
| rerank_bge_m3_qw | 0.736 | 0.904 | 0.952 | 0.821 | 0.952 | 12.0 | 1261 | 1634 | 2061 | 4 | +13/-11 | 0.839 | no |
| rerank_bge_m3_cascade_qw | 0.736 | 0.902 | 0.958 | 0.822 | 0.958 | 12.0 | 985 | 5365 | 6515 | 4 | +14/-9 | 0.405 | no |
| combinator_additive | 0.576 | 0.764 | 0.922 | 0.686 | 0.876 | 10.0 | 31 | 131 | 173 | 1 | +0/-36 | 0.000 | no |
| no_tag_lanes | 0.658 | 0.846 | 0.948 | 0.763 | 0.948 | 12.0 | 31 | 123 | 154 | 1 | +0/-0 | 1.000 | no |
| no_lex_anchor | 0.660 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 30 | 104 | 132 | 1 | +0/-0 | 1.000 | no |
| no_filename_anchor | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 31 | 135 | 151 | 1 | +0/-0 | 1.000 | no |
| no_cymatics | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 27 | 132 | 156 | 1 | +0/-0 | 1.000 | no |
| no_synonyms | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 30 | 135 | 153 | 1 | +0/-0 | 1.000 | no |
| tag_idf | 0.656 | 0.850 | 0.948 | 0.761 | 0.948 | 12.0 | 32 | 133 | 159 | 1 | +0/-0 | 1.000 | no |
| pki_on | 0.660 | 0.848 | 0.948 | 0.762 | 0.948 | 12.0 | 34 | 149 | 206 | 1 | +0/-0 | 1.000 | no |
| sr_on | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 105 | 575 | 659 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.662 | 0.850 | 0.948 | 0.763 | 0.948 | 12.0 | 102 | 244 | 276 | 1 | +0/-0 | 1.000 | no |
| seeded_edges_on | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 32 | 139 | 167 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 31 | 130 | 161 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.662 | 0.844 | 0.934 | 0.761 | 0.948 | 12.0 | 63 | 176 | 205 | 1 | +0/-0 | 1.000 | no |
| shortlist_200 | 0.656 | 0.850 | 0.948 | 0.760 | 0.948 | 12.0 | 34 | 133 | 150 | 1 | +0/-0 | 1.000 | no |
| shortlist_off | 0.660 | 0.844 | 0.948 | 0.762 | 0.948 | 12.0 | 52 | 275 | 346 | 1 | +0/-0 | 1.000 | no |
| prefilter_200 | 0.664 | 0.846 | 0.948 | 0.764 | 0.948 | 12.0 | 31 | 89 | 100 | 1 | +0/-0 | 1.000 | no |
| filing_scope | 0.358 | 0.442 | 0.498 | 0.406 | 0.498 | 9.1 | 31 | 144 | 170 | 1 | +0/-225 | 0.000 | no |
| tight_packet | 0.662 | 0.844 | 0.948 | 0.763 | 0.762 | 1.9 | 33 | 145 | 179 | 1 | +0/-93 | 0.000 | no |
| no_seat_floor | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 34 | 150 | 174 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.662 | 0.844 | 0.948 | 0.763 | 0.938 | 10.5 | 36 | 155 | 199 | 1 | +0/-5 | 0.062 | no |
| no_classifier | 0.576 | 0.764 | 0.922 | 0.686 | 0.876 | 10.0 | 36 | 160 | 194 | 1 | +0/-36 | 0.000 | no |
| speed_paths_off | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 51 | 270 | 312 | 1 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.218 | 0.344 | 0.502 | 0.299 | 0.506 | 12.0 | 606 | 1345 | 1582 | 1 | +3/-224 | 0.000 | no |
| hybrid_lexical_bge | 0.218 | 0.344 | 0.502 | 0.299 | 0.504 | 12.0 | 413 | 690 | 792 | 1 | +3/-225 | 0.000 | no |
| hybrid_all_on_qw | 0.736 | 0.902 | 0.958 | 0.822 | 0.958 | 12.0 | 1304 | 6574 | 7350 | 4 | +13/-8 | 0.383 | no |
| profile_enronqa_v2 | 0.662 | 0.844 | 0.948 | 0.763 | 0.948 | 12.0 | 32 | 125 | 160 | 4 | +0/-0 | 1.000 | no |

#### swebench (n=489)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.215 | 0.370 | 0.585 | 0.315 | 0.585 | 12.0 | 104 | 173 | 200 | 1 |  |  |  |
| fts5_only | 0.227 | 0.405 | 0.613 | 0.337 | 0.616 | 12.0 | 220 | 433 | 510 | 1 | +33/-18 | 0.049 | no |
| long_query_fts5 | 0.227 | 0.405 | 0.613 | 0.337 | 0.616 | 12.0 | 241 | 490 | 657 | 1 | +33/-18 | 0.049 | no |
| tantivy_exact_x2 | 0.219 | 0.360 | 0.564 | 0.313 | 0.564 | 12.0 | 128 | 202 | 228 | 1 | +3/-13 | 0.021 | no |
| tantivy_meta_x2 | 0.227 | 0.380 | 0.579 | 0.326 | 0.579 | 12.0 | 107 | 169 | 195 | 4 | +7/-10 | 0.629 | no |
| weights_v0131 | 0.207 | 0.358 | 0.589 | 0.308 | 0.589 | 12.0 | 103 | 163 | 182 | 4 | +28/-26 | 0.892 | no |
| fusion_additive | 0.170 | 0.327 | 0.554 | 0.275 | 0.558 | 12.0 | 264 | 528 | 761 | 1 | +41/-54 | 0.218 | no |
| rrf_k_60 | 0.237 | 0.387 | 0.585 | 0.338 | 0.583 | 12.0 | 115 | 249 | 351 | 1 | +10/-11 | 1.000 | no |
| blend_off | 0.215 | 0.370 | 0.585 | 0.315 | 0.585 | 12.0 | 93 | 151 | 174 | 1 | +0/-0 | 1.000 | no |
| rerank_off | 0.243 | 0.374 | 0.583 | 0.336 | 0.585 | 12.0 | 97 | 164 | 182 | 1 | +2/-2 | 1.000 | no |
| rerank_xenc | 0.145 | 0.303 | 0.538 | 0.250 | 0.534 | 12.0 | 233 | 354 | 394 | 1 | +54/-79 | 0.037 | no |
| rerank_bge_m3 | 0.115 | 0.254 | 0.521 | 0.219 | 0.521 | 12.0 | 552 | 817 | 906 | 1 | +45/-76 | 0.006 | no |
| rerank_xenc_qw | 0.157 | 0.331 | 0.581 | 0.273 | 0.583 | 12.0 | 596 | 712 | 741 | 4 | +54/-55 | 1.000 | no |
| rerank_bge_m3_qw | 0.162 | 0.370 | 0.630 | 0.294 | 0.634 | 12.0 | 2775 | 3263 | 3387 | 4 | +63/-39 | 0.022 | no |
| rerank_bge_m3_cascade_qw | 0.145 | 0.315 | 0.618 | 0.269 | 0.618 | 12.0 | 5844 | 6890 | 7120 | 4 | +72/-56 | 0.185 | no |
| combinator_additive | 0.219 | 0.384 | 0.611 | 0.325 | 0.599 | 11.7 | 109 | 187 | 228 | 1 | +28/-21 | 0.392 | no |
| no_tag_lanes | 0.223 | 0.358 | 0.581 | 0.317 | 0.581 | 12.0 | 82 | 128 | 143 | 1 | +2/-4 | 0.688 | no |
| no_lex_anchor | 0.219 | 0.368 | 0.579 | 0.317 | 0.579 | 12.0 | 79 | 125 | 147 | 1 | +1/-4 | 0.375 | no |
| no_filename_anchor | 0.209 | 0.354 | 0.579 | 0.305 | 0.579 | 12.0 | 89 | 145 | 167 | 1 | +2/-5 | 0.453 | no |
| no_cymatics | 0.215 | 0.370 | 0.585 | 0.315 | 0.585 | 12.0 | 105 | 183 | 216 | 1 | +0/-0 | 1.000 | no |
| no_synonyms | 0.219 | 0.374 | 0.579 | 0.317 | 0.579 | 12.0 | 105 | 164 | 192 | 1 | +0/-3 | 0.250 | no |
| tag_idf | 0.227 | 0.374 | 0.583 | 0.324 | 0.581 | 12.0 | 95 | 160 | 196 | 1 | +1/-3 | 0.625 | no |
| pki_on | 0.223 | 0.389 | 0.585 | 0.324 | 0.585 | 12.0 | 114 | 201 | 245 | 1 | +3/-3 | 1.000 | no |
| splade_on | 0.217 | 0.372 | 0.599 | 0.322 | 0.593 | 12.0 | 594 | 776 | 858 | 1 | +11/-7 | 0.481 | no |
| sr_on | 0.215 | 0.370 | 0.585 | 0.315 | 0.585 | 12.0 | 394 | 605 | 679 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.217 | 0.370 | 0.589 | 0.316 | 0.589 | 12.0 | 128 | 214 | 244 | 1 | +2/-0 | 0.500 | no |
| seeded_edges_on | 0.215 | 0.370 | 0.585 | 0.315 | 0.585 | 12.0 | 113 | 186 | 215 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.215 | 0.370 | 0.585 | 0.315 | 0.585 | 12.0 | 110 | 174 | 196 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.215 | 0.370 | 0.558 | 0.312 | 0.585 | 12.0 | 122 | 183 | 218 | 1 | +2/-2 | 1.000 | no |
| shortlist_200 | 0.221 | 0.372 | 0.585 | 0.319 | 0.583 | 12.0 | 126 | 192 | 217 | 1 | +0/-1 | 1.000 | no |
| shortlist_off | 0.215 | 0.368 | 0.585 | 0.315 | 0.585 | 12.0 | 177 | 315 | 358 | 1 | +0/-0 | 1.000 | no |
| prefilter_200 | 0.217 | 0.364 | 0.575 | 0.316 | 0.579 | 12.0 | 77 | 131 | 146 | 1 | +2/-5 | 0.453 | no |
| filing_scope | 0.207 | 0.350 | 0.550 | 0.299 | 0.550 | 11.8 | 121 | 195 | 234 | 1 | +6/-23 | 0.002 | no |
| tight_packet | 0.215 | 0.370 | 0.585 | 0.315 | 0.309 | 2.0 | 107 | 175 | 193 | 1 | +0/-135 | 0.000 | no |
| no_seat_floor | 0.215 | 0.370 | 0.585 | 0.315 | 0.585 | 12.0 | 111 | 180 | 204 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.215 | 0.370 | 0.585 | 0.315 | 0.389 | 3.9 | 105 | 170 | 191 | 1 | +0/-96 | 0.000 | no |
| no_classifier | 0.219 | 0.384 | 0.611 | 0.325 | 0.599 | 11.7 | 116 | 185 | 208 | 1 | +28/-21 | 0.392 | no |
| speed_paths_off | 0.215 | 0.370 | 0.585 | 0.315 | 0.585 | 12.0 | 192 | 342 | 400 | 1 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.086 | 0.178 | 0.415 | 0.161 | 0.413 | 12.0 | 2847 | 4160 | 4358 | 1 | +47/-131 | 0.000 | no |
| hybrid_lexical_bge | 0.086 | 0.178 | 0.415 | 0.161 | 0.413 | 12.0 | 1630 | 3056 | 3312 | 1 | +48/-132 | 0.000 | no |
| hybrid_all_on_qw | 0.141 | 0.323 | 0.616 | 0.268 | 0.613 | 12.0 | 6352 | 7870 | 8280 | 4 | +72/-58 | 0.254 | no |
| profile_swebench | 0.160 | 0.370 | 0.644 | 0.295 | 0.644 | 12.0 | 1713 | 2049 | 2177 | 4 | +73/-44 | 0.009 | no |

#### muloc (n=680)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.144 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 206 | 462 | 526 | 1 |  |  |  |
| fts5_only | 0.165 | 0.276 | 0.416 | 0.236 | 0.416 | 11.9 | 547 | 1238 | 1393 | 1 | +28/-23 | 0.576 | no |
| long_query_fts5 | 0.165 | 0.276 | 0.416 | 0.236 | 0.416 | 11.9 | 558 | 1230 | 1404 | 1 | +28/-23 | 0.576 | no |
| tantivy_exact_x2 | 0.141 | 0.260 | 0.394 | 0.215 | 0.393 | 11.9 | 213 | 454 | 523 | 1 | +3/-14 | 0.013 | no |
| tantivy_meta_x2 | 0.151 | 0.274 | 0.424 | 0.230 | 0.424 | 11.9 | 229 | 471 | 570 | 4 | +17/-7 | 0.064 | no |
| weights_v0131 | 0.146 | 0.254 | 0.418 | 0.220 | 0.415 | 11.9 | 228 | 471 | 555 | 4 | +21/-17 | 0.627 | no |
| fusion_additive | 0.143 | 0.235 | 0.387 | 0.208 | 0.396 | 11.9 | 340 | 736 | 881 | 1 | +41/-50 | 0.402 | no |
| rrf_k_60 | 0.156 | 0.282 | 0.412 | 0.230 | 0.410 | 11.9 | 213 | 440 | 552 | 1 | +8/-7 | 1.000 | no |
| blend_off | 0.144 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 202 | 441 | 523 | 1 | +0/-0 | 1.000 | no |
| rerank_off | 0.154 | 0.260 | 0.401 | 0.223 | 0.394 | 11.9 | 200 | 430 | 543 | 1 | +1/-11 | 0.006 | no |
| rerank_xenc | 0.146 | 0.251 | 0.400 | 0.213 | 0.400 | 11.9 | 289 | 553 | 644 | 1 | +58/-64 | 0.651 | no |
| rerank_bge_m3 | 0.082 | 0.169 | 0.357 | 0.151 | 0.357 | 11.9 | 484 | 860 | 934 | 1 | +43/-78 | 0.002 | no |
| rerank_xenc_qw | 0.132 | 0.226 | 0.385 | 0.198 | 0.384 | 11.9 | 423 | 722 | 882 | 4 | +50/-67 | 0.139 | no |
| rerank_bge_m3_qw | 0.157 | 0.299 | 0.449 | 0.246 | 0.449 | 11.9 | 1945 | 2344 | 2490 | 4 | +59/-32 | 0.006 | no |
| rerank_bge_m3_cascade_qw | 0.147 | 0.291 | 0.475 | 0.242 | 0.475 | 11.9 | 6500 | 8469 | 8850 | 4 | +95/-50 | 0.000 | no |
| combinator_additive | 0.146 | 0.262 | 0.418 | 0.222 | 0.400 | 11.2 | 201 | 431 | 513 | 1 | +32/-38 | 0.550 | no |
| no_tag_lanes | 0.138 | 0.244 | 0.399 | 0.210 | 0.399 | 11.9 | 181 | 396 | 475 | 1 | +0/-7 | 0.016 | no |
| no_lex_anchor | 0.138 | 0.247 | 0.400 | 0.211 | 0.401 | 11.9 | 175 | 369 | 435 | 1 | +1/-6 | 0.125 | no |
| no_filename_anchor | 0.149 | 0.253 | 0.400 | 0.218 | 0.400 | 11.9 | 196 | 414 | 496 | 1 | +0/-6 | 0.031 | no |
| no_cymatics | 0.144 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 195 | 416 | 494 | 1 | +0/-0 | 1.000 | no |
| no_synonyms | 0.151 | 0.251 | 0.410 | 0.222 | 0.410 | 11.9 | 190 | 402 | 479 | 1 | +2/-1 | 1.000 | no |
| tag_idf | 0.149 | 0.253 | 0.410 | 0.221 | 0.412 | 11.9 | 198 | 422 | 521 | 1 | +4/-2 | 0.688 | no |
| pki_on | 0.143 | 0.257 | 0.410 | 0.219 | 0.410 | 11.9 | 229 | 524 | 626 | 1 | +2/-1 | 1.000 | no |
| sr_on | 0.144 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 831 | 1698 | 2064 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.146 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 255 | 514 | 607 | 1 | +0/-0 | 1.000 | no |
| seeded_edges_on | 0.144 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 200 | 427 | 502 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.144 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 201 | 424 | 518 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.144 | 0.253 | 0.393 | 0.216 | 0.410 | 11.9 | 211 | 449 | 538 | 1 | +2/-1 | 1.000 | no |
| shortlist_200 | 0.151 | 0.254 | 0.407 | 0.221 | 0.407 | 11.9 | 224 | 454 | 541 | 1 | +1/-2 | 1.000 | no |
| shortlist_off | 0.146 | 0.254 | 0.409 | 0.218 | 0.409 | 11.9 | 391 | 880 | 1074 | 1 | +0/-0 | 1.000 | no |
| prefilter_200 | 0.144 | 0.257 | 0.406 | 0.219 | 0.403 | 11.9 | 127 | 252 | 302 | 1 | +3/-7 | 0.344 | no |
| filing_scope | 0.135 | 0.238 | 0.390 | 0.206 | 0.390 | 11.7 | 200 | 425 | 510 | 1 | +1/-14 | 0.001 | no |
| tight_packet | 0.144 | 0.253 | 0.409 | 0.218 | 0.224 | 2.0 | 189 | 414 | 495 | 1 | +0/-126 | 0.000 | no |
| no_seat_floor | 0.144 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 202 | 433 | 530 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.144 | 0.253 | 0.409 | 0.218 | 0.238 | 3.5 | 192 | 417 | 517 | 1 | +0/-116 | 0.000 | no |
| no_classifier | 0.146 | 0.262 | 0.418 | 0.222 | 0.400 | 11.2 | 200 | 431 | 535 | 1 | +32/-38 | 0.550 | no |
| speed_paths_off | 0.144 | 0.253 | 0.409 | 0.218 | 0.409 | 11.9 | 370 | 822 | 1061 | 1 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.068 | 0.159 | 0.334 | 0.136 | 0.334 | 11.9 | 1937 | 3662 | 3979 | 1 | +76/-127 | 0.000 | no |
| hybrid_lexical_bge | 0.066 | 0.157 | 0.334 | 0.135 | 0.334 | 11.9 | 1145 | 2113 | 2187 | 1 | +75/-126 | 0.000 | no |
| hybrid_all_on_qw | 0.150 | 0.296 | 0.478 | 0.245 | 0.479 | 11.9 | 6754 | 9461 | 10391 | 4 | +98/-50 | 0.000 | no |
| profile_muloc | 0.147 | 0.291 | 0.475 | 0.242 | 0.475 | 11.9 | 5407 | 6824 | 7060 | 4 | +95/-50 | 0.000 | no |

#### enronqa_padded (n=500)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 115 | 906 | 1184 | 1 |  |  |  |
| fts5_only | 0.530 | 0.748 | 0.886 | 0.651 | 0.886 | 12.0 | 621 | 1992 | 2460 | 4 | +7/-8 | 1.000 | no |
| long_query_fts5 | 0.522 | 0.744 | 0.896 | 0.648 | 0.896 | 12.0 | 589 | 1991 | 2427 | 4 | +7/-3 | 0.344 | no |
| tantivy_exact_x2 | 0.518 | 0.728 | 0.886 | 0.641 | 0.886 | 12.0 | 139 | 1035 | 1277 | 4 | +2/-3 | 1.000 | no |
| tantivy_meta_x2 | 0.500 | 0.718 | 0.888 | 0.630 | 0.888 | 12.0 | 137 | 1039 | 1318 | 4 | +2/-2 | 1.000 | no |
| weights_v0131 | 0.468 | 0.658 | 0.888 | 0.591 | 0.886 | 12.0 | 135 | 1180 | 1389 | 4 | +5/-6 | 1.000 | no |
| fusion_additive | 0.304 | 0.442 | 0.732 | 0.406 | 0.688 | 12.0 | 229 | 1878 | 2343 | 4 | +11/-111 | 0.000 | no |
| rrf_k_60 | 0.498 | 0.710 | 0.886 | 0.625 | 0.886 | 12.0 | 109 | 853 | 1070 | 4 | +0/-1 | 1.000 | no |
| blend_off | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 106 | 837 | 1048 | 4 | +0/-0 | 1.000 | no |
| rerank_off | 0.480 | 0.722 | 0.888 | 0.618 | 0.890 | 12.0 | 106 | 848 | 1044 | 4 | +3/-2 | 1.000 | no |
| rerank_xenc | 0.208 | 0.308 | 0.510 | 0.282 | 0.510 | 12.0 | 136 | 861 | 1100 | 4 | +8/-197 | 0.000 | no |
| rerank_bge_m3 | 0.204 | 0.316 | 0.538 | 0.287 | 0.538 | 12.0 | 268 | 969 | 1136 | 4 | +10/-185 | 0.000 | no |
| rerank_xenc_qw | 0.450 | 0.708 | 0.852 | 0.586 | 0.852 | 12.0 | 235 | 916 | 1135 | 4 | +16/-34 | 0.015 | no |
| rerank_bge_m3_qw | 0.514 | 0.758 | 0.906 | 0.647 | 0.904 | 12.0 | 1323 | 2017 | 2344 | 4 | +22/-14 | 0.243 | no |
| rerank_bge_m3_cascade_qw | 0.518 | 0.760 | 0.914 | 0.652 | 0.912 | 12.0 | 1003 | 4381 | 4923 | 4 | +24/-12 | 0.065 | no |
| combinator_additive | 0.436 | 0.642 | 0.850 | 0.562 | 0.790 | 10.1 | 134 | 1032 | 1287 | 4 | +1/-50 | 0.000 | no |
| no_tag_lanes | 0.512 | 0.738 | 0.888 | 0.640 | 0.888 | 12.0 | 128 | 856 | 1038 | 4 | +0/-0 | 1.000 | no |
| no_lex_anchor | 0.514 | 0.732 | 0.888 | 0.641 | 0.888 | 12.0 | 131 | 965 | 1136 | 4 | +0/-0 | 1.000 | no |
| no_filename_anchor | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 129 | 1012 | 1278 | 4 | +0/-0 | 1.000 | yes |
| no_cymatics | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 144 | 1073 | 1323 | 4 | +0/-0 | 1.000 | no |
| no_synonyms | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 156 | 1278 | 1680 | 4 | +0/-0 | 1.000 | no |
| tag_idf | 0.516 | 0.732 | 0.888 | 0.642 | 0.888 | 12.0 | 212 | 1749 | 2923 | 4 | +0/-0 | 1.000 | no |
| pki_on | 0.510 | 0.722 | 0.888 | 0.638 | 0.888 | 12.0 | 160 | 1190 | 1694 | 4 | +0/-0 | 1.000 | no |
| sr_on | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 931 | 9135 | 11681 | 4 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 2065 | 3194 | 3601 | 4 | +0/-0 | 1.000 | no |
| seeded_edges_on | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 145 | 1069 | 1366 | 4 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 138 | 1036 | 1288 | 4 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.510 | 0.724 | 0.876 | 0.637 | 0.888 | 12.0 | 175 | 1102 | 1315 | 4 | +0/-0 | 1.000 | no |
| shortlist_200 | 0.514 | 0.732 | 0.888 | 0.640 | 0.888 | 12.0 | 156 | 1092 | 1340 | 4 | +1/-1 | 1.000 | no |
| shortlist_off | 0.512 | 0.726 | 0.888 | 0.639 | 0.888 | 12.0 | 281 | 2684 | 3270 | 4 | +0/-0 | 1.000 | no |
| prefilter_200 | 0.504 | 0.722 | 0.892 | 0.635 | 0.892 | 12.0 | 116 | 631 | 738 | 4 | +2/-0 | 0.500 | no |
| filing_scope | 0.372 | 0.510 | 0.596 | 0.450 | 0.596 | 10.0 | 133 | 1015 | 1255 | 4 | +0/-146 | 0.000 | no |
| tight_packet | 0.510 | 0.724 | 0.888 | 0.638 | 0.656 | 1.9 | 134 | 1015 | 1254 | 4 | +0/-116 | 0.000 | no |
| no_seat_floor | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 152 | 1129 | 1422 | 4 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.510 | 0.724 | 0.888 | 0.638 | 0.874 | 10.5 | 151 | 1144 | 1422 | 4 | +0/-7 | 0.016 | no |
| no_classifier | 0.436 | 0.642 | 0.850 | 0.562 | 0.790 | 10.1 | 154 | 1204 | 1488 | 4 | +1/-50 | 0.000 | no |
| speed_paths_off | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 297 | 2492 | 2943 | 4 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.188 | 0.278 | 0.456 | 0.255 | 0.458 | 12.0 | 3499 | 12251 | 14195 | 4 | +5/-220 | 0.000 | no |
| hybrid_lexical_bge | 0.188 | 0.278 | 0.456 | 0.255 | 0.456 | 12.0 | 954 | 2083 | 2541 | 4 | +5/-221 | 0.000 | no |
| hybrid_all_on_qw | 0.516 | 0.758 | 0.912 | 0.650 | 0.912 | 12.0 | 3746 | 11648 | 14369 | 4 | +23/-11 | 0.058 | no |
| profile_enronqa_padded | 0.510 | 0.724 | 0.888 | 0.638 | 0.888 | 12.0 | 137 | 973 | 1197 | 4 | +0/-0 | 1.000 | no |

#### erb947k_lean (n=470)

| arm | r@1 | r@3 | r@12 | MRR@12 | delivered | docs/q | p50 ms | p95 ms | p99 ms | w | +gain/-loss | p | identical |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| baseline | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 1191 | 3029 | 4365 | 1 |  |  |  |
| fts5_only | 0.494 | 0.632 | 0.732 | 0.572 | 0.732 | 12.0 | 2862 | 4475 | 5846 | 1 | +9/-27 | 0.004 | no |
| long_query_fts5 | 0.494 | 0.634 | 0.734 | 0.572 | 0.734 | 12.0 | 2866 | 4535 | 5362 | 1 | +9/-26 | 0.006 | no |
| tantivy_exact_x2 | 0.523 | 0.653 | 0.768 | 0.602 | 0.768 | 12.0 | 1039 | 2508 | 3693 | 1 | +5/-6 | 1.000 | no |
| tantivy_meta_x2 | 0.504 | 0.634 | 0.743 | 0.581 | 0.743 | 12.0 | 1039 | 2675 | 3488 | 4 | +3/-16 | 0.004 | no |
| weights_v0131 | 0.466 | 0.626 | 0.766 | 0.561 | 0.766 | 12.0 | 896 | 2285 | 3089 | 4 | +4/-6 | 0.754 | no |
| fusion_additive | 0.326 | 0.443 | 0.598 | 0.399 | 0.596 | 12.0 | 1966 | 4181 | 5284 | 1 | +10/-92 | 0.000 | no |
| rrf_k_60 | 0.498 | 0.653 | 0.764 | 0.587 | 0.764 | 12.0 | 1020 | 2660 | 3647 | 1 | +0/-3 | 0.250 | no |
| blend_off | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 916 | 2360 | 3246 | 1 | +0/-0 | 1.000 | no |
| rerank_off | 0.487 | 0.653 | 0.760 | 0.580 | 0.760 | 12.0 | 938 | 2301 | 3453 | 1 | +2/-7 | 0.180 | no |
| rerank_xenc | 0.243 | 0.372 | 0.591 | 0.334 | 0.591 | 12.0 | 1057 | 2625 | 3670 | 1 | +15/-99 | 0.000 | no |
| rerank_xenc_cascade | 0.243 | 0.372 | 0.591 | 0.334 | 0.591 | 12.0 | 1075 | 2528 | 3522 | 1 | +15/-99 | 0.000 | no |
| rerank_bge_m3 | 0.228 | 0.368 | 0.602 | 0.327 | 0.600 | 12.0 | 1200 | 3583 | 5654 | 1 | +18/-98 | 0.000 | no |
| rerank_xenc_qw | 0.462 | 0.602 | 0.747 | 0.549 | 0.747 | 12.0 | 1069 | 2434 | 3248 | 4 | +25/-36 | 0.200 | no |
| rerank_bge_m3_qw | 0.621 | 0.723 | 0.804 | 0.682 | 0.804 | 12.0 | 2972 | 4309 | 5160 | 4 | +31/-15 | 0.026 | no |
| rerank_bge_m3_cascade_qw | 0.621 | 0.740 | 0.826 | 0.688 | 0.826 | 12.0 | 2880 | 9905 | 11335 | 4 | +40/-14 | 0.001 | no |
| combinator_additive | 0.351 | 0.487 | 0.681 | 0.444 | 0.653 | 11.4 | 913 | 2500 | 3558 | 1 | +5/-60 | 0.000 | no |
| no_tag_lanes | 0.532 | 0.664 | 0.774 | 0.609 | 0.774 | 12.0 | 739 | 1997 | 2707 | 1 | +2/-0 | 0.500 | no |
| no_lex_anchor | 0.523 | 0.668 | 0.774 | 0.606 | 0.772 | 12.0 | 836 | 2071 | 3045 | 1 | +1/-0 | 1.000 | no |
| no_filename_anchor | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 986 | 2508 | 3789 | 1 | +0/-0 | 1.000 | yes |
| no_cymatics | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 992 | 2419 | 3323 | 1 | +0/-0 | 1.000 | no |
| no_synonyms | 0.523 | 0.668 | 0.770 | 0.606 | 0.770 | 12.0 | 972 | 2381 | 3064 | 1 | +0/-0 | 1.000 | no |
| tag_idf | 0.523 | 0.662 | 0.772 | 0.604 | 0.772 | 12.0 | 975 | 2317 | 3452 | 1 | +1/-0 | 1.000 | no |
| sr_on | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 6244 | 13774 | 18623 | 1 | +0/-0 | 1.000 | yes |
| entity_graph_on | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 2613 | 4563 | 5280 | 1 | +0/-0 | 1.000 | no |
| seeded_edges_on | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 945 | 2333 | 3420 | 1 | +0/-0 | 1.000 | yes |
| ray_trace_on | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 898 | 2232 | 3300 | 1 | +0/-0 | 1.000 | yes |
| cover_walk_on | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 901 | 2274 | 3408 | 1 | +0/-0 | 1.000 | yes |
| shortlist_200 | 0.538 | 0.668 | 0.768 | 0.614 | 0.768 | 12.0 | 977 | 2403 | 3353 | 1 | +0/-1 | 1.000 | no |
| shortlist_off | 0.528 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 2232 | 5035 | 6678 | 1 | +0/-0 | 1.000 | no |
| prefilter_200 | 0.511 | 0.668 | 0.770 | 0.598 | 0.770 | 12.0 | 499 | 1270 | 2104 | 1 | +3/-3 | 1.000 | no |
| filing_scope | 0.349 | 0.443 | 0.504 | 0.402 | 0.504 | 11.4 | 899 | 2315 | 3363 | 1 | +0/-125 | 0.000 | no |
| tight_packet | 0.526 | 0.668 | 0.770 | 0.607 | 0.621 | 1.9 | 840 | 2142 | 3066 | 1 | +0/-70 | 0.000 | no |
| no_seat_floor | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 858 | 2167 | 3284 | 1 | +0/-0 | 1.000 | yes |
| min_delivered_0 | 0.526 | 0.668 | 0.770 | 0.607 | 0.743 | 8.5 | 906 | 2326 | 3096 | 4 | +0/-13 | 0.000 | no |
| no_classifier | 0.351 | 0.487 | 0.681 | 0.444 | 0.653 | 11.4 | 893 | 2308 | 3239 | 4 | +5/-60 | 0.000 | no |
| speed_paths_off | 0.526 | 0.668 | 0.770 | 0.607 | 0.770 | 12.0 | 1872 | 4091 | 6028 | 4 | +0/-0 | 1.000 | yes |
| hybrid_all_on | 0.164 | 0.277 | 0.470 | 0.246 | 0.472 | 12.0 | 12185 | 20290 | 24780 | 4 | +14/-154 | 0.000 | no |
| hybrid_lexical_bge | 0.164 | 0.277 | 0.470 | 0.246 | 0.474 | 12.0 | 6424 | 8579 | 9675 | 4 | +14/-153 | 0.000 | no |
| hybrid_all_on_qw | 0.621 | 0.740 | 0.823 | 0.688 | 0.823 | 12.0 | 11481 | 20291 | 25377 | 4 | +39/-14 | 0.001 | no |
| profile_erb947k_lean | 0.621 | 0.740 | 0.826 | 0.688 | 0.826 | 12.0 | 3402 | 7473 | 8503 | 4 | +40/-14 | 0.001 | no |

</details>

## Limits

- **The profiles are in-sample.** They were selected and scored on the same questions, so their gains are optimistic. Treat them as a ceiling for each bed, not as a held-out result.
- **The rerank arms depend on the GPU.** Their latencies assume the GPU daemon. On CPU, MiniLM alone measured 338 ms p50 on CodeRAG solutions (sweep note above), and bge-m3 is several times larger.
- **The per-bed table latencies are co-loaded.** The cited latencies are the solo pass.
- **One seed** (`PYTHONHASHSEED=0`), one host, spaCy-tagged beds. The rules tagger is the default from 0.13.2, and no retrieval receipt exists for it yet.
