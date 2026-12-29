# Roadmap and Releases

- **Releases are receipt-gated, not calendar-gated.** There is no sprint
  cadence and no scheduled ship date. A default changes when a measurement
  says it should, and the measurement ships with it — including the
  measurements that cost something.
- **The canonical record is
  [`CHANGELOG.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/CHANGELOG.md).**
  Every default flip there carries its receipt path, its caveat, and its
  opt-back-in line. This page is the reading order, not a replacement.
- **The forward plan is
  [`docs/ROADMAP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/ROADMAP.md)** —
  the sequencing layer that says which track a piece of work sits under.
- **Install:** [Getting Started](Getting-Started). Versions are git-tagged
  (`v0.16.0`, `v0.15.0`, …) on the repository; pre-releases (`vX.Y.Z-bN`, cut from
  `beta`) are on the releases page and install with
  `pip install --pre cymatix-context`.
- This wiki documents **v0.16.0**. Each item below carries its PR or issue
  number. Sections run newest first.

## 0.16.0 — release contents

**Cymatix without Python.** The engine, the server, the launcher and the command
line are one program written in Rust. Stores, settings, HTTP and MCP stay
as they were, and some answers differ on purpose; `import cymatix_context` and Python
plugins go. What to do, once:
[Coming from Python](Coming-from-Python).

| Thread | What it is | Default impact |
|---|---|---|
| The program | `cymatix`, for Windows, macOS and Linux, from a script, a download or pip. It needs no Python, also when pip installs it | The commands `cymatix-server`, `cymatix-launcher` and `cymatix-status` are `cymatix serve`, `cymatix launcher` and `cymatix status` |
| Same answers | 13,095 of 13,095 questions on 24 stores gave the same documents, order and text as Python. BASELINES row `2026-12-25-rust-machine`, checked again with the finished program: `2026-12-29-v0160-release-witness`. Three defaults have changed since: asking no longer changes later answers, `/context` sends the matching parts of each file, and packets rank as `/context` does ([what differs](Coming-from-Python#answers-that-differ)) | Other text in `/context`, another order or choice in some packets, and in stores that kept learning |
| What is gone | Models inside Cymatix, the spaCy tagger, sharded stores, the Obsidian vault, traces and logs over OpenTelemetry, OKF import. Each with what to do instead: [Coming from Python](Coming-from-Python#what-is-gone) | None at shipped defaults |
| Stricter | A broken `cymatix.toml` stops the start. Other computers reach the server only with sign-in on | Files with mistakes in them must be put right |
| `cymatix update` | Checks the signature of a release, replaces the program and starts running servers again | New command |
| Bug report and trace | `cymatix report`, and `cymatix trace on`, `off`, `full` | New commands |
| Rephrasings | A caller can send up to eight other wordings with a question. With three, answers on the ten release benchmarks held a right file for 83.5% of questions instead of 65.1%; BRIGHT AoPS and LeetCode got worse. See `docs/benchmarks/2026-12-26-rephrasings.md` | None without them |
| Fiscal years ([#715](https://github.com/mbachaud/Cymatix-Context/pull/715)) | A question for `FY2018` also searches for `2018` | Off: `[retrieval] fiscal_year_terms` |

## 0.15.0 (2026-12-24) — release contents

Published on PyPI and GitHub, tag `v0.15.0`. **Privacy fixes for stores that
several parties share, a clean uninstall, and the start of the move to Rust.**
The native extension is unchanged in what it builds and finds (ABI 10);
upgrading from 0.14.0 or earlier still needs a rebuild.

| Thread | What it is | Default impact |
|---|---|---|
| Release gate | 24 beds, 13,095 questions at shipped defaults. The 10 release beds (7,039 questions) are **per-question EXACT** against 0.14.2. The other 14 (BRIGHT, MultiHop-RAG, MuSiQue) were last measured on 0.13.1. BASELINES row `2026-12-24-v0150-release-board` | None |
| Python is pending deprecation | A Rust program is to replace the Python engine. It gave the same documents, order and text on all 13,095 questions. It did in 0.16.0 | None now. Python gets fixes, but no new features |
| One party could get another's documents ([#659](https://github.com/mbachaud/Cymatix-Context/pull/659), [#660](https://github.com/mbachaud/Cymatix-Context/pull/660), [#661](https://github.com/mbachaud/Cymatix-Context/pull/661), [#662](https://github.com/mbachaud/Cymatix-Context/pull/662), [#663](https://github.com/mbachaud/Cymatix-Context/pull/663), [#669](https://github.com/mbachaud/Cymatix-Context/pull/669), [#670](https://github.com/mbachaud/Cymatix-Context/pull/670)) | Linked documents, packets, refresh plans, the preview, chats, saved exchanges, reads by id and "superseded" hints did not all check who owns a document. They do now | Only stores that hold documents of several parties. A chat client that names no party acts as the server's own party. An id you saved for another party's document answers 404 unless you send its `party_id` |
| Who owns an ingested text ([#667](https://github.com/mbachaud/Cymatix-Context/pull/667), [#671](https://github.com/mbachaud/Cymatix-Context/pull/671)) | The same text ingested by two parties was stored once, for the last one. Each now keeps its own copy. `/ingest` answers 400 instead of storing for everyone when it cannot tell who is asking | Ids of documents a party owns change for new texts. A client with an old `participant_id` must register again |
| Trace files ([#672](https://github.com/mbachaud/Cymatix-Context/pull/672), [#674](https://github.com/mbachaud/Cymatix-Context/pull/674)) | On Linux and macOS other accounts could read the packet traces | Traces are readable by their owner only |
| Uninstall ([#657](https://github.com/mbachaud/Cymatix-Context/pull/657)) | `cymatix uninstall` lists what Cymatix put on the machine, asks, removes it and checks again. Stores stay unless you ask. `cymatix mcp remove` only disconnects chat hosts | New commands |
| More AI apps ([#636](https://github.com/mbachaud/Cymatix-Context/pull/636)) | Plugin manifests for Claude Code, Codex, Gemini CLI and Antigravity, more hosts for `cymatix mcp install`, and `--with-skill` | New options |
| Text search and shortened documents ([#673](https://github.com/mbachaud/Cymatix-Context/pull/673)) | Ingesting or deleting such a document again left old words in the index, and a search for one could fail | None until it happens; `KnowledgeStore.rebuild_fts()` cleans an affected store |
| Scores of an empty search ([#665](https://github.com/mbachaud/Cymatix-Context/pull/665)) | A question that found nothing could show the scores of the question before it | Corrected `miss` blocks |
| Rust server, in development ([#658](https://github.com/mbachaud/Cymatix-Context/pull/658), [#664](https://github.com/mbachaud/Cymatix-Context/pull/664), [#668](https://github.com/mbachaud/Cymatix-Context/pull/668)) | Answers questions, learns from use, keeps sessions, proxies chats and serves MCP on an existing store. No ingest, no sign-in, built from source. `[[lanes]] program` runs it next to the Python server | None |

## 0.14.2 (2026-12-22) — release contents

Published on PyPI and GitHub, tag `v0.14.2`. **Server freezes, folder sync,
and code search.** The native extension is unchanged from 0.14.1; upgrading
from 0.14.0 or earlier still needs a rebuild.

| Thread | What it is | Default impact |
|---|---|---|
| Release gate | The 10 lean beds (7,039 questions) at shipped defaults: **per-question EXACT** against the title fix's own receipt, so nothing else in the release changes what is found. Against 0.14.1: +152/−34 delivered, all on SWE-bench and MULoc. BASELINES row `2026-12-22-v0142-merged-stack-witness` | None |
| Long queries keep their title ([#634](https://github.com/mbachaud/Cymatix-Context/pull/634), closes [#620](https://github.com/mbachaud/Cymatix-Context/issues/620)) | The first line of a long, multi-line query, such as a pasted bug report, is searched again and added with weight 3.0, so the body does not drown it out (`[retrieval] query_title_weight`, 0 = off). SWE-bench 0.593 → 0.706, MULoc 0.407 → 0.500, both above 0.13.1. The weight was tuned on these questions, so expect a smaller gain on new ones. Sharded stores do the same, covered by a unit test but not by a board | **On by default** for multi-line queries of 24 or more distinct terms; all others are unchanged. A second text search on those queries, noticeable on the SQLite FTS5 path |
| Server deadlock ([#640](https://github.com/mbachaud/Cymatix-Context/pull/640)) | `/stats` during an ingest could freeze the server for good | None otherwise |
| Folder sync freezes ([#643](https://github.com/mbachaud/Cymatix-Context/pull/643)) | Syncing chunks that already existed scanned the whole text index per chunk on older stores and held up every request. Rows are now deleted by id, readers no longer wait for the write lock, and store work runs off the event loop | The server stays responsive during sync; same search results |
| Folder sync and duplicate files ([#644](https://github.com/mbachaud/Cymatix-Context/pull/644)) | Deleting or editing a copy no longer hides the chunks of the original | Only with `[sync]` on. Each tracked file is re-ingested once after the upgrade |
| Which config was loaded ([#654](https://github.com/mbachaud/Cymatix-Context/pull/654)) | `/admin/config-dump` reports `config_source`, and a missing `cymatix.toml` logs a warning | One log line |
| Fixture builder ([#635](https://github.com/mbachaud/Cymatix-Context/pull/635)) | Bench beds are built in the same folder order on every OS | Bench builds on Linux and macOS only |

## 0.14.1 (2026-12-22) — release contents

Published on PyPI and GitHub, tag `v0.14.1`. **Mostly fixes.** Rebuild the
native extension if you use it: the live-write fix and the sharded ranking
need the new `cymatix_native`; an older build keeps the old fallbacks.

| Thread | What it is | Default impact |
|---|---|---|
| Release gate | The 10 lean beds (7,039 questions) at shipped defaults: **per-question EXACT** against the last beta receipt. Against 0.14.0, seven beds are exact and three differ by +10/−6 delivered, from the long-query fix (#631). BASELINES row `2026-12-22-v0141-merged-stack-witness` | None |
| Writes and the native search path ([#645](https://github.com/mbachaud/Cymatix-Context/pull/645)) | One document write used to send every query to SQLite and FTS5 until the next `cymatix ingest`. Changed documents are now searched from memory next to the existing index, and the server rebuilds stale sidecars in the background (`[ingestion] sidecar_refresh_quiet_s = 30.0`, 0 = never) | Faster after a write, and same results on a store without new writes |
| Server memory ([#650](https://github.com/mbachaud/Cymatix-Context/pull/650)) | Each read connection kept its last 128 distinct queries with their ids; now 8. On ERB 947k that had added about 5 MB per question | Lower memory, same results |
| Sharded stores ([#649](https://github.com/mbachaud/Cymatix-Context/pull/649), [#651](https://github.com/mbachaud/Cymatix-Context/pull/651)) | No longer refuse most queries or skip shards that hold the answer; ranked with word statistics from every shard; opening one raises the process's open-file limit | Only with `CYMATIX_USE_SHARDS=1` |
| Party identity ([#646](https://github.com/mbachaud/Cymatix-Context/pull/646)) | An anonymous `/context` now sees an anonymous `/ingest`; `CYMATIX_PARTY_ID` is read; a `party_id` is trimmed and lowercased on every route; `CYMATIX_HARDWARE_DEVICE` separates the hardware pin from the party name | Anonymous HTTP callers find their own documents |
| Store paths ([#648](https://github.com/mbachaud/Cymatix-Context/pull/648)) | A store whose path contains `#`, `?` or `%xx` can be read | None for ordinary paths |
| Long queries ([#631](https://github.com/mbachaud/Cymatix-Context/pull/631)) | The filename anchor no longer depends on `PYTHONHASHSEED` for queries over 64 terms | Long queries only: +10/−6 delivered over 7,039 questions, not significant |
| Kompress removed ([#632](https://github.com/mbachaud/Cymatix-Context/pull/632)) | The Headroom Kompress splice compressors are gone; the splice is always the model-free trim. The Headroom proxy is unchanged | Only installs with the `codec` or `all` extra |
| Plugins page ([#639](https://github.com/mbachaud/Cymatix-Context/pull/639)) | Launcher page to list, enable and install signed plugins, with an optional Cymatix sign-in. No publisher key is trusted yet, so installs are refused for now | New page; nothing is installed |
| Launcher and MCP security ([#641](https://github.com/mbachaud/Cymatix-Context/pull/641), [#642](https://github.com/mbachaud/Cymatix-Context/pull/642), [#630](https://github.com/mbachaud/Cymatix-Context/pull/630)) | Plugin and benchmark routes check the client address, not only `Host`; a non-loopback MCP forward-auth listener refuses to front an open upstream | None on the default loopback bind |

## 0.14.0 (2026-12-09) — release contents

Published on PyPI and GitHub, tag `v0.14.0`. **Breaking for anyone who
turned on a retired path; no change at shipped defaults.** The removed paths
were all off by default, and their switches still parse, are ignored, and
warn once.

| Thread | What it is | Default impact |
|---|---|---|
| Release gate | Two-phase board on the 10 lean beds (7,039 questions). Beta before the removals and 0.14.0 run on the same bed copies and sidecars: **per-question EXACT on all 10 beds** at shipped defaults. The opt-in accuracy arms (bge-reranker-v2-m3, `query_window`, with and without the 24 → 50 → 200 cascade) reproduce the 2026-12-08 sweep within ±1 delivered per bed. BASELINES row `2026-12-09-v0140-release-board` | None |
| Removals ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593): [#595](https://github.com/mbachaud/Cymatix-Context/pull/595), [#597](https://github.com/mbachaud/Cymatix-Context/pull/597), [#606](https://github.com/mbachaud/Cymatix-Context/pull/606), [#611](https://github.com/mbachaud/Cymatix-Context/pull/611), [#615](https://github.com/mbachaud/Cymatix-Context/pull/615), [#616](https://github.com/mbachaud/Cymatix-Context/pull/616)) | BGE-M3 dense and the ANN gate, SPLADE, SEMA and the cold tier, the COVER walk, the PKI tier, additive fusion, the legacy blend, global-IDF splice and the Python encoder daemon. `[encoder_daemon] url` stays for rerank through `native/rerank-daemon`. Old stores open unchanged. The `embeddings` extra is a deprecated alias for the new `plr` + `rerank` extras. Last tree with the removed code: tag `tombstone/encoders-v0.13.1`; last release: 0.13.3 | None at defaults; a config that enabled one of them now runs without it and warns |
| Per-request retrieval profiles ([#625](https://github.com/mbachaud/Cymatix-Context/pull/625)) | EXPERIMENTAL `[retrieval_profiles.<name>]` bundles of allowlisted query-time knobs, named per request on `/context`, `/context/packet` and the MCP context tools. Only `default` (no knobs) ships | None |
| Saved accuracy profile and config sweep ([#626](https://github.com/mbachaud/Cymatix-Context/pull/626)) | `benchmarks/dogfood/erb/configs/accuracy_bge_m3_qw_cascade.toml` plus the 2026-12-08 sweep write-up. Opt-in; needs the rerank daemon on a GPU | None |
| Rerank daemon `--length-sort` ([#627](https://github.com/mbachaud/Cymatix-Context/pull/627)) | Opt-in: scores pairs in length order so batches pad less | Daemon only, off by default |
| scikit-learn 1.10 ([#628](https://github.com/mbachaud/Cymatix-Context/pull/628)) | The know-confidence fit no longer passes `penalty`; same model on 1.9 and 1.10 | None |

## 0.13.3 (2026-12-08) — release contents

Published on PyPI and GitHub, tag `v0.13.3` on `bab78941` (release PR
[#623](https://github.com/mbachaud/Cymatix-Context/pull/623)). **No
retrieval change from 0.13.2:** shipped defaults are unchanged, and the new
code is opt-in library code that nothing in the request path calls.

| Thread | What it is | Default impact |
|---|---|---|
| Release gate | Board on the 10 lean beds (7,039 questions, v2 Tantivy sidecar, shipped `cymatix.toml`). Lean ERB 947k, CosQA and CodeRAG solutions match the 0.13.2 witness exactly. On the other seven beds, 0.13.3 and the 0.13.2 tree match exactly on the same sidecar; their differences against the 0.13.2 receipts come from tie order when the sidecar is rebuilt. The board also records pipeline r@1/3/12 and raw Tantivy r@1/3/12/50/200 with latency per bed (means: pipeline r@12 .613, raw r@200 .827). BASELINES row `2026-12-08-v0133-release-board` | None |
| `AdaptiveNeuralPolicy` ([#603](https://github.com/mbachaud/Cymatix-Context/pull/603)) | EXPERIMENTAL helper in `retrieval/tight_packet.py`: picks a 0 to 4 document packet from cross-encoder logits plus a BM25 rank prior. Presets were tuned offline on ERB 947k; no pipeline receipt yet | None: no knob, no caller |
| `run_depth_cascade` ([#607](https://github.com/mbachaud/Cymatix-Context/pull/607)) | EXPERIMENTAL offline helper in `retrieval/depth_cascade.py`: the pipeline cascade's 24 → 50 → 200 slices (it reuses `run_cascade`, see `[retrieval] rerank_cascade_depths`) plus the adaptive packet pick. The PR's `depth_cascade_*` config keys were removed before merge because nothing read them | None: no knob, no caller |
| Rust rerank daemon f16 logits (#603) | FP16-exported ONNX rerankers that emit f16 logits are widened to f32 instead of failing the request | Daemon only |

## 0.13.2 (2026-12-08) — release contents

Published on PyPI and GitHub, tag `v0.13.2` on `691c7968` (release PR
[#622](https://github.com/mbachaud/Cymatix-Context/pull/622)). It changes
ingest and retrieval defaults; the
[CHANGELOG](https://github.com/mbachaud/Cymatix-Context/blob/master/CHANGELOG.md)
entry carries every receipt.

| Thread | What it is | Default impact |
|---|---|---|
| Release gate | Merged-stack witness against 0.13.1. SQLite FTS5 path, 11 beds: delivered +554/−270. Fresh v2 Tantivy sidecar, 10 beds: +587/−221. r@1 rises on every bed. **SWE-bench and MULoc regress on the v2 path**, tracked in [#620](https://github.com/mbachaud/Cymatix-Context/issues/620). BASELINES row `2026-12-07-v0132-merged-stack-witness` | Shipped with two named regressions |
| Fast-path ingest | Rules tagger, deferred indexes, worker pool, sidecars built at ingest. See [Configuration](Configuration) `[ingestion]` | Changes what ingest writes: stores built before and after are not comparable without a rebuild |
| v2 Tantivy schema ([#612](https://github.com/mbachaud/Cymatix-Context/pull/612)) | Exact + stemmed + metadata fields, boosts 1.0/1.0/1.0; native ABI 10 | New sidecars are v2; an older native extension is ignored until rebuilt |
| BM25-dominant fusion and coverage rerank (#599, #602), long-query escape off ([#609](https://github.com/mbachaud/Cymatix-Context/pull/609)) | See [Configuration](Configuration) `[retrieval]` | Changes rankings on every store |
| Packet trace on by default, org-scoped auth fixes (#613, #619) | See [Observability](Observability) and [HTTP API](HTTP-API) | Trace on at `"metadata"` |

## 0.13.0 (2026-12-02) and 0.13.1 (2026-12-04)

Not summarized on this page; see the
[CHANGELOG](https://github.com/mbachaud/Cymatix-Context/blob/master/CHANGELOG.md).

## 0.12.0 (2026-11-21) — release contents

Published on PyPI and GitHub, tag `v0.12.0` on `bd1b5193` (release PR
[#544](https://github.com/mbachaud/Cymatix-Context/pull/544)). It is the
first release with the plugin connector and the MCP HTTP transport, and the
first wheel to carry the 0.11.4 contents below. No shipped retrieval or
delivery default changed; the launcher's PyPI update check is now off by
default.

| Thread | What it is | Default impact |
|---|---|---|
| Release gate | **No 947k witness, by owner waiver.** Three changes touch the retrieval path (#537, #536, #533), each merged on its own test-first receipt; CI (full non-live suite on Linux, Windows and macOS) passed on the release head | Treat 0.12.0 retrieval numbers as unwitnessed |
| Plugin connector ([#542](https://github.com/mbachaud/Cymatix-Context/pull/542)) | Installed packages (`cymatix.plugins` entry points) and signed directory plugins can add CLI commands, supervised services, launcher routes and panels, and tray menu items. `[plugins]` section, `cymatix plugins list`, launcher `GET /api/plugins` and `POST /api/plugins/{name}/actions/{id}` (header `X-Cymatix-Action: 1`, loopback `Host`). Unsigned directory plugins need `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1`; a plugin hook exception disables that plugin, never core | `enabled = true`, inert with nothing installed; retrieval unchanged |
| MCP streamable HTTP ([#543](https://github.com/mbachaud/Cymatix-Context/pull/543)) | `cymatix mcp serve --http [--port 11441] [--lane NAME] [--profile P]`, with profile `lean` (default), `full` or `remote-read`. Loopback only, DNS-rebinding refusal, optional `CYMATIX_MCP_HTTP_TOKEN` bearer, per-request identity headers, `session_id` ignored and elision off, `remote-read` fails closed. See [MCP and IDE Integration](MCP-and-IDE-Integration) | Opt-in; stdio stays the default; retrieval-inert |
| Per-thread score read-back (#537) | Concurrent requests no longer tier on another request's score maps; on a file-backed store, 12 threads x 15 identical queries had given 39 to 45 false `no_match` out of 180 | Bug fix; single-threaded results unchanged |
| Serialized `:memory:` connection (#536, issue [#505](https://github.com/mbachaud/Cymatix-Context/issues/505)) | Concurrent use of a `:memory:` store no longer hangs; also the cause of the intermittent 60-minute `test-full-suite` timeout | Bug fix; file-backed stores unchanged |
| Launcher update check (issue [#481](https://github.com/mbachaud/Cymatix-Context/issues/481)) | No outbound request to pypi.org unless `CYMATIX_LAUNCHER_UPDATE_CHECK=1` (`true` / `yes` / `on`) | **Off** by default (was on unless `0`) |
| `corpus_size()` memo invalidation ([#533](https://github.com/mbachaud/Cymatix-Context/pull/533)) | `upsert_doc`, `delete_gene` and the outermost `deferred_commits` commit drop the 60 s document-count memo, so the IDF lexical-anchor tier no longer uses a stale N during in-process ingest. Adds the compaction-recall stage-1 bench | Changes only queries within 60 s of an in-process write |
| Tray auto-restart ([#540](https://github.com/mbachaud/Cymatix-Context/pull/540)) | Finds `start-cymatix-tray.bat` on case-sensitive filesystems; stale imports repointed, duplicates removed, retired scripts and finished docs moved to `archive/` and `docs/archive/` | None |
| Bench needle paths ([#534](https://github.com/mbachaud/Cymatix-Context/pull/534)) | `resolve_bench_needles` uses native path separators, so it works on Linux | Bench only |

## 0.11.4 — merged to `master` 2026-10-26, never published (shipped in 0.12.0)

The release PR ([#529](https://github.com/mbachaud/Cymatix-Context/pull/529))
was merged and the release witness passed, but **0.11.4 was never tagged or
published**: there is no `v0.11.4` tag, GitHub release or PyPI wheel. Its
contents shipped inside 0.12.0. The record is the `0.11.4` section of the
CHANGELOG. No shipped default changed.

| Thread | What it is | Default impact |
|---|---|---|
| Release witness | October 26 at `31ad8261`, **tracing on**: 314/470 delivered (0.6681), 0/470 per-needle differences from the v0.11.3 witness. The release head `9dc93527` adds only #513's BEIR bench files | Release evidence; ranks and delivery only, no latency claim |
| System One packet judge ([#522](https://github.com/mbachaud/Cymatix-Context/pull/522)) | `[system_one]`: an external judge adds a `system_one` block to `/context/packet` (probability that the packet answers; with `rerank_items`, a per-item reorder inside `verified` / `stale_risk`). Sends query and item text to the provider. ERB 947k know/miss AUROC 0.900 with TypeSafe's Jev; see [Benchmarks and Receipts](Benchmarks-and-Receipts) | **Off**; experimental |
| Grain-size ladder and char-basis caps ([#514](https://github.com/mbachaud/Cymatix-Context/pull/514)) | `[budget] tier_tight_chars` / `tier_focused_chars` / `classifier_cap_ref_chars`; bench builder `CYMATIX_BFM_CHUNK_CHARS` and lean bench-bed writes. c580 vs c4000 results: [Benchmarks and Receipts](Benchmarks-and-Receipts) | All `0` = unchanged; experimental |
| Batched Tier 5 fix ([#519](https://github.com/mbachaud/Cymatix-Context/pull/519), [#431](https://github.com/mbachaud/Cymatix-Context/issues/431)) | The opt-in batched harmonic query no longer probes pool × pool (about 15 minutes per query on a 2.5M-link bed before) | Only with `harmonic_batching_enabled = true` |
| Full-text trim keeps know/miss ([#518](https://github.com/mbachaud/Cymatix-Context/pull/518)) | A `full_text_delivery` packet that drops items to fit now re-decides exactly one of `know` / `miss` on what survives | Opt-in path only |
| Writer PRAGMAs survive reopen ([#520](https://github.com/mbachaud/Cymatix-Context/pull/520)) | `vacuum()` and the `refresh()` fallback no longer reset the writer to SQLite defaults (`synchronous=FULL`, 2 MB cache, no mmap) | Bug fix; query results unaffected |
| preshed exclusion ([#524](https://github.com/mbachaud/Cymatix-Context/pull/524)) | `preshed!=3.0.14` in the `cpu`, `dev` and `all` extras; 3.0.14 broke loading `en_core_web_sm` | Dependency fix; on 0.11.3 run `pip install "preshed!=3.0.14"` |
| Claude answers with Jev ([#523](https://github.com/mbachaud/Cymatix-Context/pull/523), [#524](https://github.com/mbachaud/Cymatix-Context/pull/524)) | Sonnet 5.5 answer A/B and the Sonnet / Opus crater search loop | Bench only |
| Dense tail-lane recovery ([#513](https://github.com/mbachaud/Cymatix-Context/pull/513)) | Offline scorer for reserved tail seats, with EmbeddingGemma 2 receipts on SciFact and NFCorpus | Bench only |
| Docs and CI ([#517](https://github.com/mbachaud/Cymatix-Context/pull/517), [#521](https://github.com/mbachaud/Cymatix-Context/pull/521), [#527](https://github.com/mbachaud/Cymatix-Context/pull/527)) | Stale counts fixed; the 2026-10-22 tech-debt audit (owner decisions still open); a stalled test dumps every thread's stack after 10 minutes | None |
| Per-stage trace timings ([#506](https://github.com/mbachaud/Cymatix-Context/pull/506), [#493](https://github.com/mbachaud/Cymatix-Context/issues/493)) | Packet records gain per-stage and per-signal timings and per-tier pool counts; existing timers reused | Only with `[trace]` on; no retrieval change |
| Large-pool fusion cost ([#507](https://github.com/mbachaud/Cymatix-Context/pull/507)) | Post-tier boosts read compact JSON instead of parsing per candidate; top-K selection replaces full sorts in the rerank combinators | Perf only; ranked ids and scores unchanged, ties included |
| Linear Tier 5 candidate query ([#509](https://github.com/mbachaud/Cymatix-Context/pull/509)) | The harmonic candidate query binds the pool once instead of probing every pair | Perf only |
| Shared tag-posting fetch ([#508](https://github.com/mbachaud/Cymatix-Context/pull/508)) | Tag tiers 1 and `lex_anchor` share one posting fetch; covering index `idx_genes_id_chromatin` becomes an explicit migration (`scripts/migrate_genes_cover_index.py`) | Rank-identical with or without the index |
| Background cover-index build ([#510](https://github.com/mbachaud/Cymatix-Context/pull/510), [#511](https://github.com/mbachaud/Cymatix-Context/pull/511)) | A writable open of a store with 50k+ documents and no covering index builds it on a background thread; bench drivers pin it off | Store-side; off with `[genome] cover_index_autobuild = false` |
| EmbeddingGemma 2 dense codec ([#512](https://github.com/mbachaud/Cymatix-Context/pull/512)) | `[retrieval] dense_model = "google/embeddinggemma-2"`, text-only load, task prefixes, MRL dims; `cymatix-context[gemma]` extra | **Opt-in**; dense stays off and BGE-M3 stays the default model |

## 0.11.3 (2026-10-11) — release contents

Packet tracing becomes cheap enough to leave on, and the release witness ran
with it on. No shipped default changed.

| Thread | What it is | Default impact |
|---|---|---|
| Trace overhead fixes ([#501](https://github.com/mbachaud/Cymatix-Context/pull/501), [#502](https://github.com/mbachaud/Cymatix-Context/pull/502), [#493](https://github.com/mbachaud/Cymatix-Context/issues/493)) | The replay fingerprint's `COUNT(*)` moves to a background thread; trace chunks are built from documents assembly already holds. Trace work per `/context` request at 947k: **47 ms → 0.19 ms** p50 (metadata level) | `[trace]` stays **off** |
| Packet trace phases 2-5, first wave ([#500](https://github.com/mbachaud/Cymatix-Context/pull/500)) | Eval checks, `POST /trace/action` events, `label` events with a security taxonomy (mappings marked unverified, no detectors yet), `cymatix trace export` with per-export re-keying, a JSON Schema, and a `trace-export` extra | Opt-in |
| Ladder packet traces ([#503](https://github.com/mbachaud/Cymatix-Context/pull/503)) | The ERB ladder's `--trace-dir` / `--trace-level` write one packet per query; the receipt records `packets_written` and `chain_verified` | Bench only |
| Release witness | October 11 at `00358af5`, **tracing on**: 314/470 delivered (0.6681), 0/470 per-needle differences from the v0.11.2 witness, 470 packets written and the hash chain verified | Release evidence; ranks and delivery only, no latency claim |

- Still open on #493: harness adapters, grounding, detectors, replay.

## 0.11.2 (2026-10-10) — release contents

Opt-in groundwork for a usable know signal and for packet tracing. No shipped
default changed.

| Thread | What it is | Default impact |
|---|---|---|
| Packet trace, Phase 1 ([#497](https://github.com/mbachaud/Cymatix-Context/pull/497), [#493](https://github.com/mbachaud/Cymatix-Context/issues/493)) | Every `/context` and `/context/packet` response carries a ULID `packet_id` (body and `X-Cymatix-Packet-Id` header); with tracing on, metadata-level events go to an append-only JSONL file; `GET /trace/{id}` and `GET /trace/recent` | `[trace] enabled = false`; the `packet_id` is always returned |
| Dense-free know model ([#492](https://github.com/mbachaud/Cymatix-Context/pull/492), [#482](https://github.com/mbachaud/Cymatix-Context/issues/482)) | `[know] model = "lanes"`, built from inputs every query has, with missing indicators | **Off** (`"legacy"`); stays opt-in until a per-store floor and a receipt-gated A/B exist |
| Per-store know calibration and served cross-encoder input ([#494](https://github.com/mbachaud/Cymatix-Context/pull/494), [#496](https://github.com/mbachaud/Cymatix-Context/pull/496)) | `[know] lanes_platt_a` / `lanes_platt_b`, `scripts/calibrate_know_store.py`; `[know] lanes_ce_model`; a Platt-fit divergence fix | Opt-in; identity / empty by default |
| Source-based freshness ([#491](https://github.com/mbachaud/Cymatix-Context/pull/491)) | `[context] freshness_basis = "source"`: unchanged on disk = verified, changed = needs refresh, not on this disk = unknown rather than stale | **Off** (`"clock"`) |
| Tier-2 compound-SELECT fix ([#483](https://github.com/mbachaud/Cymatix-Context/pull/483)) | `tag_prefix` survives queries over 500 terms; SQL byte-identical at 500 terms or fewer | Bug fix; published BEIR ArguAna and RepoBench-R cff-easy numbers are slightly low and need a rescore |
| Per-store settings and Freeze ([#486](https://github.com/mbachaud/Cymatix-Context/pull/486)) | Optional `<store>.db.cymatix.json` sidecar with auto-sync folders and a Freeze flag (read-only content, sync off, `/ingest` and `/consolidate` answer 409); Delivery and observability panels in the dashboard | Inert with no sidecar |
| Desktop Node and Electron notes ([#480](https://github.com/mbachaud/Cymatix-Context/pull/480)) | Declares Node >= 22.12 and documents Electron's lazy binary download | Docs only |
| Release witness | October 9 at `83188261`: 314/470 delivered (0.6681), 0/470 per-needle differences from the v0.10.0 witness on all 11 rank and delivery fields | Release evidence; ranks and delivery only, no latency claim |

## 0.11.1 (2026-10-07) — release contents

A deadlock fix, bench expansion, and the first witness since v0.10.0. No
shipped default changed.

| Thread | What it is | Default impact |
|---|---|---|
| Concurrent `/context` deadlock fix ([#488](https://github.com/mbachaud/Cymatix-Context/pull/488)) | `get_doc` read through the shared writer connection while another request held the write lock, which could stop the server answering everything, `/health` included; it now uses the per-thread read connection | Bug fix |
| Dashboard UX pass, part 1 ([#485](https://github.com/mbachaud/Cymatix-Context/pull/485)) | One Start/Stop toggle, a switchboard showing only settings in effect, "Chunks" in place of "Genes" in labels, verbatim agent names | Launcher only; API keys unchanged |
| BEIR rounds 1-2 and know tooling ([#487](https://github.com/mbachaud/Cymatix-Context/pull/487), [#482](https://github.com/mbachaud/Cymatix-Context/issues/482)) | BEIR corpus builders and profiles, `beir_ndcg.py`, ladder `--rank-dump`, a tag-lanes-muted diagnostic arm, and two opt-in `[know]` keys (`neutral`, `fitted_inputs`) | Bench only; the new keys default to `None` |
| Receipt trees untracked ([#484](https://github.com/mbachaud/Cymatix-Context/pull/484)) | `benchmarks/dogfood/**/receipts*/` is ignored; receipts are kept in the maintainer's private receipts archive, and history up to `e3825e4b` keeps the old copies | Repository layout only |
| Release witness | October 7 at `1f039993`: 314/470 delivered (0.6681), 0/470 per-needle differences from the v0.10.0 witness; a v0.11.0 control on the same bed also reproduced exactly | Release evidence; ranks and delivery only, no latency claim |

## 0.11.0 (2026-10-01) — release contents

Built so you can use Cymatix while building with it. No shipped retrieval or
delivery default changes: every new behaviour is opt-in or launcher-side.
This release ships **without** a 947k witness, by owner decision, because no
retrieval path or default changed. The v0.10.0 witness remained the latest
rank and delivery receipt until the 0.11.1 witness, whose v0.11.0 control
run reproduced it exactly.

| Thread | What it is | Default impact |
|---|---|---|
| Multi-lane serving ([#472](https://github.com/mbachaud/Cymatix-Context/pull/472)) | `[[lanes]]`: extra launcher-supervised servers, each with its own port and store; per-lane shared dir, vault and OTel tag; `cymatix mcp install --lane` points a chat at a lane | **Inert** unless `[[lanes]]` is declared; `stable` and `bench` resolve as before |
| Staging lanes + compare ([#474](https://github.com/mbachaud/Cymatix-Context/pull/474)) | `genome_source = "snapshot:<lane>"` serves a consistent copy of another lane's store; `/admin/config-dump`; `cymatix compare` writes a per-query diff receipt | Opt-in |
| Delta sync ([#473](https://github.com/mbachaud/Cymatix-Context/pull/473)) | `[sync]` keeps tracked folders in step with the store: changed files re-ingested with stale chunks soft-tombstoned, deleted files tombstoned, with mass-delete and missing-root guards | **Off** |
| Brand assets ([#475](https://github.com/mbachaud/Cymatix-Context/pull/475)) | One master mark renders every icon; the tray and favicon use it | Launcher visuals only |
| Desktop app, experimental ([#476](https://github.com/mbachaud/Cymatix-Context/pull/476)) | Electron window and tray around the headless launcher; lane-health badge; native-actions rail; bundled engine entry | New `desktop/` app; packaged builds and signing pending [#477](https://github.com/mbachaud/Cymatix-Context/issues/477) |
| Launcher ownership fix (#476) | A launcher now stops the cymatix it started (the re-adopt used to drop ownership) | Bug fix |

## 0.10.0 (2026-09-30) — release contents

No shipped retrieval or delivery default changes. Everything new is opt-in,
and each default flip still needs its own paired receipt. The pre-release
`v0.10.0b1` was tagged from `beta` on 2026-09-13.

| Thread | What it is | Default impact |
|---|---|---|
| Full-text companion delivery ([#455](https://github.com/mbachaud/Cymatix-Context/pull/455)) | `[budget] full_text_delivery` delivers complete stored bodies, plus up to `companion_chunks` question-ranked chunks from already selected sources; structured packets carry them in `companions`; indexed source lookup | **Off.** Shipped assembly stays compressed at `expression_tokens = 7000`; companions attach only under full text |
| Canonical wire vocabulary ([#454](https://github.com/mbachaud/Cymatix-Context/pull/454), [#417](https://github.com/mbachaud/Cymatix-Context/issues/417)) | `[budget] wire_format = "canonical"` renames document tags, headers, decoder text and JSON response fields | **Off** (`legacy`); flip gated on a byte-level paired A/B |
| Tier seat floor ([#454](https://github.com/mbachaud/Cymatix-Context/pull/454), [#430](https://github.com/mbachaud/Cymatix-Context/issues/430)) | `[budget] tier_seat_floor_enabled` makes TIGHT/FOCUSED cuts honour `min_delivered_docs` | **On** since 2026-12-02 ([#469](https://github.com/mbachaud/Cymatix-Context/issues/469) gate): paired ERB 947k ladders +6/−0 to +11/−0 delivered on four beds, r@12 unchanged |
| Harmonic batching ([#454](https://github.com/mbachaud/Cymatix-Context/pull/454), [#431](https://github.com/mbachaud/Cymatix-Context/issues/431)) | `[retrieval] harmonic_batching_enabled` streams Tier 5 through temp storage above SQLite's bind limit | **Off**; no bench bed has populated `harmonic_links` yet |
| Pool-depth gate matches its contract ([#459](https://github.com/mbachaud/Cymatix-Context/pull/459), closes [#453](https://github.com/mbachaud/Cymatix-Context/issues/453)) | Partial runs are INCONCLUSIVE; shortlist membership counts only when `filter_status = applied`; lexical admission needs a captured `fts_raw` | Bench instrumentation only |
| Zero-match packet miss ([#463](https://github.com/mbachaud/Cymatix-Context/pull/463), closes [#462](https://github.com/mbachaud/Cymatix-Context/issues/462)) | Queries matching nothing return `miss { reason: "no_promoter_match" }` instead of HTTP 500 on every packet surface | Bug fix |
| Launcher host status panel ([#457](https://github.com/mbachaud/Cymatix-Context/pull/457), [#460](https://github.com/mbachaud/Cymatix-Context/pull/460)) | Bounded status cache and panel; loopback probes ignore env proxies; self-poll refusal by host and port; timeout clamp named correctly | Launcher only |
| Packet token cost ([docs](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/benchmarks/2026-09-29-packet-token-cost.md)) | Tokenizer-counted packets on the 947k bed: compressed 12 seats **8,345** tokens mean; full text 12 **12,650**; opt-in 12 + 4 **15,917** | Measurement only |
| Release witness | September 29 at `a5a5dbe`: all 470 queries on the 947k bed, zero errors; all 11 compared fields exactly reproduce the v0.9.2 witness; 314/470 delivered, r@12 0.6809, final r@12 0.6830 | Release evidence; ranks and delivery only, no latency claim |

- **Gates still open.** The three migrations ship opt-in. Their default flips
  are tracked in one follow-up issue, and each needs the paired receipt named
  above.

## 0.9.2 (2026-09-08) — release contents

The highlights below follow the 0.9.1 tag. One ingestion default changes —
`[ingestion] entity_autolink_hub_cutoff` 0 → 200 — alongside additive features,
fixes, and bench work. Every number here is copied from the receipt named in
the matching `CHANGELOG.md` 0.9.2 entry.

| Thread | What it is | Default impact |
|---|---|---|
| Tier-2 lexicon aliases ([#419](https://github.com/mbachaud/Cymatix-Context/pull/419)) | `[compressor]` / `[knowledge_store]` config sections, `retrieval_tokens` / `max_docs_per_turn` keys, `CYMATIX_STORE_PATH`, `cymatix document get`, `--max-docs`, `GET /documents/{id}`, canonical `cymatix_document_*` MCP tools | Additive only; legacy wins on collision |
| Wiki, README, Tier-1 prose sweep ([#420](https://github.com/mbachaud/Cymatix-Context/pull/420)) | This wiki as the docs source of truth (GitHub wiki + cymatixcontext.com/wiki), README cut to a landing page, `docs/ROSETTA.md` retired to a stub | Docs only |
| `filename_index` gene_id index + auto-link scheduling knob ([#424](https://github.com/mbachaud/Cymatix-Context/pull/424)) | The per-upsert `DELETE` was a full-table scan — **42.7 ms → 0.002 ms** at 572k rows; `KnowledgeStore(entity_autolink=False)` skips COVER-edge formation | Content-neutral; existing stores gain the index on their next writable open |
| Entity auto-link hub cutoff flip ([#425](https://github.com/mbachaud/Cymatix-Context/pull/425), closes [#411](https://github.com/mbachaud/Cymatix-Context/issues/411)) | `[ingestion] entity_autolink_hub_cutoff` **0 → 200**; both flip conditions receipted (retrieval null 0/500; hubs persist under tagger v2, per-link 4.15 → 0.42 ms) | **Changes defaults** — ingest-side only; `0` opts back out |
| Semantic-portfolio bench lane ([#426](https://github.com/mbachaud/Cymatix-Context/pull/426)) | LoCoMo(+Plus), MULocBench, and FinanceBench adapters + baselines (delivered 0.4348 / 0.4485 cold-gated / 0.153) | Bench only — new-corpus rows, not comparable to ERB or EnronQA rows |
| Paraphrase crater, floor width curve, semantic-cap decomposition ([#427](https://github.com/mbachaud/Cymatix-Context/pull/427)) | Floor 0 / 6 / 12 → delivered **0.6298 / 0.6447 / 0.6681** on the 947k bed, strictly nested — 12 confirmed | Bench only |
| `eps_band_coverage` combinator ([#428](https://github.com/mbachaud/Cymatix-Context/pull/428)) | W2.2-narrow distinct-term tie-break inside the ε band; killed by its own receipt (**+0 / −0** delivered on 947k) | Default-inert; opt in per class |
| ERB Phase-1/2 admission campaign ([#429](https://github.com/mbachaud/Cymatix-Context/pull/429)) | Pool-depth forensics: the admission thesis lives with corrections (66/109 pool-absent misses have gold at depth 1000), but a bare depth-1000 flip projects 0.634 vs 0.668 shipped | Bench only, no default moves |
| Harmonic-tier bind-limit warning ([#432](https://github.com/mbachaud/Cymatix-Context/pull/432), closes [#431](https://github.com/mbachaud/Cymatix-Context/issues/431) tier 1) | Tier 5 skips with one warning per store when the candidate list would exceed `SQLITE_LIMIT_VARIABLE_NUMBER`, instead of swallowing the error at DEBUG | Ranking byte-identical below the limit |
| Admission provenance and test audit ([#446](https://github.com/mbachaud/Cymatix-Context/pull/446)) | Opt-in per-stage candidate counts and watched-gold membership, explicit unmeasured states, actual budget tiers, and repaired filtering/eviction/citation assertions | Bench instrumentation; serial per manager/store; retrieval defaults unchanged |
| Configuration shape recovery and dimension defaults ([#447](https://github.com/mbachaud/Cymatix-Context/pull/447)) | Malformed known TOML section shapes warn and fall back; valid settings and aliases survive; dimension-default claims match the shipped configuration | Invalid-config recovery and docs; no default changes |
| Golden, Windows, and dependency coverage ([#448](https://github.com/mbachaud/Cymatix-Context/pull/448)) | Active archived-rendering and current-caller parity checks, native Bash/CLI discovery, declared contributor dependencies and CI import preflight | Tests and contributor setup; runtime defaults unchanged |
| Observability exposure and concurrency fixes ([#449](https://github.com/mbachaud/Cymatix-Context/pull/449)) | Docker ports bind to loopback, anonymous Grafana access is opt-in; SPLADE loads once, freshness caches are bounded and refreshed, and score publication uses locked copies | Docker access defaults tightened; retrieval arithmetic and defaults unchanged |
| Final merged-stack witness ([#450](https://github.com/mbachaud/Cymatix-Context/pull/450)) | September 8 at `8cab199`: all 470 queries complete with zero errors; all 11 compared fields reproduce the frozen reference; 314/470 delivered, r@12 0.6809, final r@12 0.6830 | Release evidence; ranks and delivery only, no latency claim |

- **Known, tracked as [#430](https://github.com/mbachaud/Cymatix-Context/issues/430):**
  `[budget] min_delivered_docs` does not floor the TIGHT/FOCUSED budget-tier
  cuts — **152 of 470 ERB 947k needles deliver 6 seats at floor 12**, including
  119 of the 314 hits, and the seat count flips 6 ↔ 12 on 33/216 needles when
  only admission knobs move. The fix changes shipped seat counts on ~32% of ERB
  needles, so it is receipt-gated (a paired ERB 947k ladder plus the v0.9.1
  gate beds) rather than patched in 0.9.2.

## 0.9.1 (2026-08-30) — the retrieval-quality release

Six threads shipped. Two move retrieval defaults, one changes what a fresh
ingest produces, and the rest are additive or ship off. The release gate was
PRs [#406](https://github.com/mbachaud/Cymatix-Context/pull/406)–[#409](https://github.com/mbachaud/Cymatix-Context/pull/409), [#412](https://github.com/mbachaud/Cymatix-Context/pull/412), [#413](https://github.com/mbachaud/Cymatix-Context/pull/413), [#422](https://github.com/mbachaud/Cymatix-Context/pull/422), certified by the three-arm
sweep in ledger row `2026-08-30-v091-gate-sweep` (ALL PASS) — see
[Benchmarks and Receipts](Benchmarks-and-Receipts).

| Thread | What it is | Default impact |
|---|---|---|
| Wave-1 ranking flip ([#407](https://github.com/mbachaud/Cymatix-Context/pull/407)) | `rrf_k` 60 → 20, `eps_band` combinator extended to all five classifier classes | **Changes defaults** |
| Delivered-seat floor ([#409](https://github.com/mbachaud/Cymatix-Context/pull/409)) | New `[budget] min_delivered_docs` knob, graduated **0 → 12** in the same release | **Changes defaults** |
| Entity auto-link hub cutoff ([#412](https://github.com/mbachaud/Cymatix-Context/pull/412)) | New `[ingestion] entity_autolink_hub_cutoff` knob | Default `0` = off in 0.9.1 (flipped to `200` in 0.9.2 by [#425](https://github.com/mbachaud/Cymatix-Context/pull/425)) |
| Tagger v2 ([#413](https://github.com/mbachaud/Cymatix-Context/pull/413)) | CPU ingest tagger rejects newline/tab entities and email/MIME header plumbing | **Changes new ingests** |
| Cross-host client unification ([#406](https://github.com/mbachaud/Cymatix-Context/pull/406)) | One MCP contract and native guides for Claude Code, Codex, Gemini CLI, and Antigravity under `docs/clients/`; `cymatix status` reports host readiness and live MCP state | Additive only |
| EnronQA second-corpus bench lane ([#422](https://github.com/mbachaud/Cymatix-Context/pull/422)) | 73,772-email corpus, 250 paired original / rephrased needles, a padded 597k bed, and the v0.9.1 gate receipts | Bench only |

### Wave-1 ranking flip (#407)

- The first of the release's two default changes. On the 829k bed at full needle power,
  gold-document delivery moves **0.555 → 0.630** (+43 / −8 paired), recall@12
  **0.651 → 0.681**, median gold rank **3 → 2**, with **zero question-type
  regressions**.
- It ships as a **single named commit** so `git revert` is a one-step
  rollback, and the post-flip repository `cymatix.toml` was verified
  field-identical to the measured arm config.
- The cross-shard merge constant deliberately stays at **60** — that surface
  was never measured, and is annotated as unmeasured in code rather than
  flipped on faith.
- The full receipt, the bed identity, and why 0.630 is *not* a successor to the
  shipped-defaults 0.565 row are on
  [Benchmarks and Receipts](Benchmarks-and-Receipts).

### Delivered-seat floor (#409) — knob and flip, both in the release

- **`[budget] min_delivered_docs`** ships at **12**, graduated from `0` on
  2026-08-30 by the commit subject-tagged `[w24-floor-flip]`; `0` restores the
  byte-identical eviction-only legacy trim. At floor 12 the receipts measure
  delivery **0.630 → 0.668** on the 829k bed with **zero losses**, and
  per-needle ranking bases byte-identical — a pure delivery change.
- The flip was gated on a cross-corpus confirm, not the 829k row alone:
  EnronQA v2 **0.820 → 0.856** (+18/−0) and EnronQA padded 597k
  **0.776 → 0.792** (+8/−0) — three corpora, zero paired delivered losses,
  recall@12 / final recall@12 identical in every cell.
- **What the receipts still do not grade:** answer quality under a wider seat
  count. Twelve full-length documents per window costs real tokens, and ERB
  does not grade that trade — the answer-quality lane is still owed.

### Entity auto-link hub cutoff (#412) — knob shipped off

- **`[ingestion] entity_autolink_hub_cutoff`** (default `0` = off, pinned
  byte-identical by test). On a hub-heavy 289k-document bed it takes the mean
  per-link call from 210.5 ms to 0.62 ms — roughly **340×**. **The 0.9.1
  default stays 0** because the edge delta is real: the graph that comes out is
  a different graph, so the knob ships opt-in with the receipt attached. Flip
  conditions live on
  [#411](https://github.com/mbachaud/Cymatix-Context/issues/411); the
  retrieval-side condition has since been measured null (a paired EnronQA A/B,
  0/500 delivered flips in both configs), the post-tagger-v2 re-measure shows
  the hubs persist, and the flip to `200` ships in 0.9.2 via
  [#425](https://github.com/mbachaud/Cymatix-Context/pull/425) — see the 0.9.2 section above.

### Tagger v2 (#413) — a behavior change with a version bump

- The CPU ingest tagger now rejects entities containing newlines or tabs, plus
  email/MIME header field names, `x-*` extension headers, and MIME transport
  artifacts. On a 2,000-file EnronQA sample that is **−16.7% entity-graph
  rows** and zero multi-line entities, with document ids unchanged.
- **This is a comparability break by design.** Tags are part of the bed-content
  digest, so `TAGGER_VERSION = 2` is declared in the tagger, recorded in every
  bed manifest, and added to the BASELINES rules. **Every bed built before
  2026-08-30 is `tagger_version = 1`** — internally valid, but not
  cross-comparable with a v2 bed.
- There is **no backfill script on purpose**: stripping entities in place would
  produce hybrid v1/v2 beds. v2 beds are fresh builds.
- Origin issue: [#410](https://github.com/mbachaud/Cymatix-Context/issues/410).

### After the 0.9.1 tag — Lexicon Tier 2 and the docs pass

Neither of these is in the 0.9.1 wheel: both follow the 0.9.1 tag on `master`
and ship in v0.9.2. This wiki presents their spellings as canonical; on a
0.9.1 install, use the legacy spellings.

- **Tier 2 aliases** ([#419](https://github.com/mbachaud/Cymatix-Context/pull/419))
  land on every operator-facing surface — `[compressor]` /
  `[knowledge_store]` config sections, `retrieval_tokens` /
  `max_docs_per_turn` keys, `CYMATIX_STORE_PATH`, `cymatix document get`,
  `--max-docs`, `GET /documents/{id}`, canonical `cymatix_document_*` MCP
  tools. Additive only; every legacy spelling keeps working, with legacy
  winning on collision. This closes the long-deferred R4 phase
  ([#87](https://github.com/mbachaud/Cymatix-Context/issues/87)).
- **Tier 3 — the wire surface — was deliberately not taken.** See
  [#417](https://github.com/mbachaud/Cymatix-Context/issues/417) and the
  [Lexicon](Lexicon).
- **Documentation** ([#420](https://github.com/mbachaud/Cymatix-Context/pull/420)): this wiki (also rendered at
  <https://cymatixcontext.com/wiki/>),
  [`docs/ROSETTA.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/ROSETTA.md)
  retired to a stub pointing at [Lexicon](Lexicon), a repo-wide software-term
  prose sweep, and a shorter README that hands depth to the wiki.

## 0.9.0 (2026-08-20) — the post-flip release

The release where the shipped default retrieval path became **fully
algorithmic**. Five encoder-related defaults flipped off, each behind its own
receipt.

| Default flipped off | Date | One-line reason |
|---|---|---|
| `[retrieval] dense_embedding_enabled` | 2026-08-15 | Four-scale isolation measured BGE-M3 dense **displacing gold** from the delivered top-k at every scale |
| `[ingestion] splade_enabled` | 2026-08-16 | Null-to-negative against the lexical floor at n=469, and the expansion index contributed nothing passively |
| `[retrieval] pki_enabled` | **2026-08-17** ([#370](https://github.com/mbachaud/Cymatix-Context/issues/370)) | −1 delivered needle at full power; the flip does not reclaim an existing `path_key_index` table |
| `[ingestion] sema_embed_on_ingest` | 2026-08-19 ([#371](https://github.com/mbachaud/Cymatix-Context/issues/371)) | The deciding read-gate cell was a wash; ~9.7 s of cold start removed as a rider |
| `[ingestion] dense_embed_on_ingest` | 2026-08-19 ([#371](https://github.com/mbachaud/Cymatix-Context/issues/371)) | A dead write at neural-free retrieval defaults |

Every one of these is **one config line to opt back in**. The receipts and
their caveats are on [Benchmarks and Receipts](Benchmarks-and-Receipts); the
per-knob view is on [Configuration](Configuration).

**The two disclosures shipped with the release notes, not after them:**

- **The know surface never fires at shipped defaults**
  ([#287](https://github.com/mbachaud/Cymatix-Context/issues/287)). Max
  confidence lands around 0.28 against an `emit_floor` of 0.45, and the
  `lexical_dense_agree` calibration feature is structurally dead on the
  neural-free path. The failure direction is fail-safe — 0% false-KNOW — but
  it means **the `confidence` scalar is not a usable trust signal today**;
  rely on `found` / `reason`. See [Agent Contract](Agent-Contract).
- **The dense-off default carries a measured p50 latency regression**
  ([#374](https://github.com/mbachaud/Cymatix-Context/issues/374)): **×2.5–2.6
  slower at 100k** fragments, shrinking to **×1.09–1.38 at the 829k** operating
  point. Dense was load-bearing as a *latency device* — its ANN gate capped the
  candidate list feeding splice. The named mitigation, a lex-branch candidate
  cap, **has not landed**.

Also in 0.9.0: `[budget] neutralize_control_tags` flipped **on** (assembly-time
escaping of forged `<cymatix:` control tags, gated on a 141/141
byte-identical-window receipt), a startup warning for a non-loopback bind with
an empty `admin_token`, the MCP 2.x migration, and the #219 slice-5 config
honesty pass that removed five knobs with zero runtime readers.

## Earlier releases

| Version | Date | Headline |
|---|---|---|
| **0.8.6** | 2026-08-05 | Shared GPU encoder daemon (`[encoder_daemon]`), executor sizing, ERB scale fixes |
| **0.8.5** | 2026-07-25 | **Breaking.** The helix → cymatix rename completed as a clean break — all 0.8.0 back-compat removed. Migrate, or pin `cymatix-context<0.8.5` |
| **0.8.0** | 2026-07-22 | The helix → cymatix soft rename: canonical package `cymatix_context`, old names kept as live aliases |
| **0.7.2b1** | 2026-07-06 (beta) | Efficiency and bench-validity wave: fp32-BLOB SEMA embeddings, the lean 5-tool MCP surface, read-only serving |

Full entries, including the pre-0.7 line, are in
[`CHANGELOG.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/CHANGELOG.md).
The vocabulary shift these releases are often confused with — biology terms to
software terms — is a separate story, told on [Lexicon](Lexicon).

## What is deferred, and where it is tracked

- **The 0.9.x deferral ledger** is the comment dated 2026-08-19 on the v0.9.0
  release-gate issue
  [#377](https://github.com/mbachaud/Cymatix-Context/issues/377). That comment
  is the sequencing record for the work 0.9.0 knowingly did not do — the
  know-gate recalibration (#287), the sharded structural gap (#275), the
  retrieval-profile layer (#205), and the rest. Read it before proposing that
  something be picked up; it usually says why it was not.
- **The know-gate track now has an opt-in candidate, not a fix.** 0.11.2's
  `[know] model = "lanes"` and per-store calibration
  ([#482](https://github.com/mbachaud/Cymatix-Context/issues/482)) ship off;
  the CHANGELOG says the model stays opt-in until a per-store floor and a
  receipt-gated A/B exist. The shipped `legacy` know surface is unchanged.
- **Packet trace is partly built.** Phase 1 of
  [#493](https://github.com/mbachaud/Cymatix-Context/issues/493) shipped in
  0.11.2 and a first wave of phases 2-5 in 0.11.3; harness adapters,
  grounding, detectors and replay are still open.
- **The `entity_graph` layer ships on and has never been ablated** on the
  delivered basis. It sits on the retrieval-layer ledger as a
  REMOVE-CANDIDATE, and the arm is still owed.
- **Issue ledger carried forward from v0.9.1:**

| Item | What it is |
|---|---|
| [#417](https://github.com/mbachaud/Cymatix-Context/issues/417) | Tier 3 lexicon — `<GENE>` blocks, decoder prompts, wire field names, `/stats` keys. Needs its own byte-level A/B gate; v1.0-scale work |
| [#418](https://github.com/mbachaud/Cymatix-Context/issues/418) | Resolved in v0.9.2 by [#447](https://github.com/mbachaud/Cymatix-Context/pull/447): non-table known config sections warn and fall back instead of crashing |
| [#411](https://github.com/mbachaud/Cymatix-Context/issues/411) | Flip proposal and conditions for `entity_autolink_hub_cutoff`; both conditions receipted, the flip itself (0 → 200) is [#425](https://github.com/mbachaud/Cymatix-Context/pull/425) in 0.9.2 |
| [#421](https://github.com/mbachaud/Cymatix-Context/issues/421) | Resolved in v0.9.2 by [#447](https://github.com/mbachaud/Cymatix-Context/pull/447): dimension-default claims agree with shipped settings and point to the generated reference |
| [#410](https://github.com/mbachaud/Cymatix-Context/issues/410) | The tagger-hygiene root cause that #413 fixes |

## How releases work here

- **Two branches carry the code.** `master` holds released code and release
  tags only, so `master` always equals the latest tag. `beta` is the
  integration branch and the default base for pull requests; everything
  headed for the next release lands there first. A release is a
  `release/vX.Y.Z` branch cut from `beta` and merged to `master` by pull
  request; a `hotfix/*` branch is cut from `master` and merged back into
  `beta` afterwards.
- **Pre-releases come from `beta`.** A `vX.Y.Z-bN` tag on `beta` is published
  as a GitHub pre-release and lands on PyPI as a beta. Opt in with
  `pip install --pre cymatix-context`; a plain install keeps resolving to the
  last final release.
- **Releases are receipt-gated, not calendar-gated.** A shipped-default
  change needs its paired receipt and `BASELINES.md` row before it merges to
  `beta`, and a final release needs a merged-stack witness ladder on the 947k
  bed. The latest, the 0.11.4 witness at `31ad8261` with packet tracing on,
  is **EXACT_REPRODUCE** against the v0.11.3 witness: 314/470 delivered,
  0/470 per-needle differences (BASELINES row
  `2026-10-26-v0114-merged-stack-witness-trace`). Two final releases shipped
  without a witness: 0.11.0, by owner decision, and 0.12.0, by owner waiver
  (its retrieval numbers are unwitnessed). Since 0.11.1
  ([#484](https://github.com/mbachaud/Cymatix-Context/pull/484)) witness
  receipt files are kept in the maintainer's private receipts archive
  and the BASELINES row is what lands on `beta`; older receipts such as the
  [September 8 0.9.2 witness](https://github.com/mbachaud/Cymatix-Context/blob/v0.11.0/benchmarks/dogfood/receipts/sweep_v092_witness_947k_2026-09-08.json)
  stay readable at tags up to v0.11.0. v0.9.1's gate remains
  `sweep_v091_gate_2026-08-30.json` (ALL PASS). The release witnesses
  together are on [Benchmarks and Receipts](Benchmarks-and-Receipts).
  When the receipt says a change is null or negative, the change does not
  ship: the wave-2
  COVER-walk arm in the 0.9.x window was killed by its own receipt
  ([#408](https://github.com/mbachaud/Cymatix-Context/pull/408) shipped the
  infrastructure inert, `cover_walk_enabled = false`).
- **Defaults move separately from features.** A knob and its default flip
  are different pull requests: the knob ships default-inert with a test
  pinning byte-identical legacy behavior, and the flip is its own
  receipt-gated change. #412's knob shipped in 0.9.1 without its flip, which
  followed in 0.9.2 as #425.
- **Versioning is `MAJOR.MINOR.PATCH`, but the number alone will not tell
  you whether an upgrade is safe.** 0.8.5 was a deliberate breaking change
  shipped as a patch-level bump, called out as breaking in the changelog with
  a pin instruction. Read the changelog entry, not the digits.
- **Disclosures ship with the release, not after it.** If a flip costs
  latency, or a surface silently stops working at defaults, it goes in the
  release notes next to the win. Comparability rules (`tagger_version`,
  `ingest_c`) are part of the same contract; see
  [Benchmarks and Receipts](Benchmarks-and-Receipts).
- **The runbook is
  [`docs/RELEASING.md`](https://github.com/mbachaud/Cymatix-Context/blob/beta/docs/RELEASING.md)**:
  exact commands for pre-releases, the final cut, the post-release wiki
  sync, and the `scripts/release.py` helper that bumps the version and rolls
  the changelog. A tag builds and signs the program for every system. It links to `beta`, not `master`, because it describes the
  process rather than a shipped version.

## Go deeper

- [`CHANGELOG.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/CHANGELOG.md) — every release entry with its receipt paths, caveats, and opt-back-in lines
- [`docs/ROADMAP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/ROADMAP.md) — the forward-planning doc: live tracks, issue triage, and the cross-box data pipeline
- [`docs/benchmarks/BASELINES.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/benchmarks/BASELINES.md) — the bed-identity and receipt ledger every number above is anchored to
- [#377](https://github.com/mbachaud/Cymatix-Context/issues/377) — the v0.9.0 release gate, whose 2026-08-19 comment is the 0.9.x deferral ledger
- <https://pypi.org/project/cymatix-context/> — released versions
- Next: [Benchmarks and Receipts](Benchmarks-and-Receipts) · [Configuration](Configuration) · [Lexicon](Lexicon) · [Home](Home)
