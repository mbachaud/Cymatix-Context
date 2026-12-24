# Cymatix in Rust: design

**Status:** approved by Max 2026-12-23. Nothing here is built.
**Date:** 2026-12-23. Read against v0.14.2 plus the uninstall branch (#657).
**Author note:** drafted by Claude from the code and a conversation with Max.
Items marked **[verify]** are expectations that no one has tested yet.
Items marked **(my call)** were not decided by Max; correct any of them.

## 1. Intent

Cymatix becomes one Rust program. Nobody needs Python, a virtual environment
or an extra to run it, and the project stops being split between two languages.

Why now: there are almost no users to disrupt, so every month of waiting only
adds Python to port. Max has no attachment to Python, and agents write most of
the code either way.

### Goals

1. One `cymatix` program is the server, the MCP server, the CLI and the
   launcher. Installing it means getting one file.
2. The same query on the same store gives the same answer as Python does today.
3. Existing stores open without conversion.
4. The desktop app keeps working, with the Python bundle swapped out.
5. At the end, the Python package is deleted.

### Non-goals

- Better retrieval. Ranking changes wait until after the cutover, so that every
  difference found on the way is a bug.
- A new store format.
- Rewriting the desktop app (Electron) or the benchmark scripts.
- A Python library. `import cymatix_context` ends with the Python package.

### This is a failure if

- answers change and nobody can say why;
- a store is damaged, or can no longer be opened by the last Python release
  before the cutover;
- two half-finished engines are both being maintained a long time from now;
- a plugin that controls access stops working and requests go through anyway.

## 2. What exists today

- About 81,000 lines of Python in the package, 105,000 lines of tests, and
  5,500 lines of Rust.
- `native/` holds the search kernels: BM25 (Tantivy), tag scans, tag index,
  authority, rank fusion, coverage rerank. It already builds as a plain Rust
  library without Python. CI builds and parity-tests it on Linux and Windows,
  but no release ships it, and the desktop build does not install it.
- `native/rerank-daemon` is a separate Rust server for neural reranking.
- The default setup uses no model. The rules tagger replaced spaCy in 0.13.2.

Findings that shape the design:

| Finding | Consequence |
|---|---|
| The desktop app is a window on the Python launcher's web pages. It starts `cymatix-engine launcher` and waits for a `CYMATIX_LAUNCHER_READY` line. | The launcher must be ported, not dropped. Only its tray (`tray.py`) and pywebview window go. |
| Kernels return "undecided" for inputs such as non-ASCII paths, and Python then decides. | Each of those fallbacks must be written in Rust. |
| Ordinary queries write to the store: access times, co-activation links, harmonic links, delivery log. | Two engines must not share a store while being compared, except with `clean=true`, which skips the learning writes. |
| Some scoring reads the clock. | Comparison needs a fixed clock in both engines. |
| The release check compares rank, delivered ids, delivered characters and delivered gold on 7,039 questions over 10 beds. It does not compare the text itself. | Reuse those beds; add a hash of the delivered text. |
| The benchmark runners import Python internals. | The Rust server must expose the ranks they need. |
| Cymatix Pro uses nearly every plugin hook, in-process, and its enterprise part does sign-in and access control. | Plugins need a new design before the server is finished (section 7). |
| The PLR model is a scikit-learn pickle at a repo path. Without it, the feature turns itself off. | Drop it. `plr_confidence` disappears from packets. |

## 3. Approaches

| Approach | Trade-off |
|---|---|
| **A. A new Rust program beside Python, on the same store format (chosen)** | Both engines answer the same queries on copies of the same store, so every difference is visible. Python is deleted at the end. |
| B. Keep replacing pieces inside Python | Safest per step, but Python stays to the very end, along with the glue. |
| C. Fresh rewrite, new store format | Cleanest code, but it loses the direct comparison, the beds and the receipts. |

Max asked for this design after A was recommended.

## 4. Shape of the program

A Cargo workspace in `rust/`, with three crates **(my call)**:

| Crate | Holds | Rule |
|---|---|---|
| `cymatix-core` | store, retrieval, scoring, assembly, tagger, chunking, ingest, sync, config | no HTTP, no async; usable from a test directly |
| `cymatix-server` | HTTP endpoints, MCP over stdio and HTTP, plugin host, telemetry | thin: parses, calls core, formats |
| `cymatix` | the program: CLI, launcher, install, update, uninstall | no retrieval logic |

`cymatix-core` starts by depending on `native/` as it is. When Python goes, the
kernels move into core and the Python binding is deleted.

**Threads.** SQLite work runs on ordinary threads: one writer, a pool of
readers. The HTTP layer is async and hands work over. One request's scores
belong to that request; the Python store's shared `last_query_scores` pattern
is not carried over.

**SQLite** is bundled on every platform. The current reason to share the
system copy on Linux and macOS is having Python in the same process.

**Libraries (my call):** axum and tokio, rusqlite, tantivy pinned to today's
0.22, serde, clap, tree-sitter with the same grammar versions as the Python
build, minijinja so the launcher's templates can be reused, and the official
Rust MCP library **[verify]** that it covers stdio, HTTP and the tool
annotations we use.

**Rerank.** The model-free coverage reranker is built in. Neural reranking
stays available through the existing separate server and `[encoder_daemon]`.

## 5. What moves and what goes

### Needed for the cutover

- Query: `/context`, `/context/packet`, `/context/refresh-plan`,
  `/context/expand`, `/fingerprint`, know/miss, freshness, session delivery,
  synonyms, retrieval profiles.
- The `/v1/chat/completions` proxy, including saving exchanges.
- `/ingest`, `cymatix ingest`, `[sync]`, tombstones, compaction, vacuum,
  checkpoint, store swap.
- Sessions, HITL events, `/health`, `/stats`, `/metrics/tokens`,
  `/admin/config-dump`, packet trace, OpenTelemetry export.
- All MCP tools except four: `cymatix_neighbors` and
  `cymatix_document_neighbors` (always empty), `cymatix_bridge_status` (serves
  the bridge) and `cymatix_consolidate` (needs an LLM backend).
- CLI: query, packet, refresh-targets, ingest, document (and its old name,
  gene), diag, config, status, compare, mcp, plugins, trace, uninstall, and the
  new update. `neighbors`, which always returns nothing, goes.
- Launcher: dashboard, lanes, store picker, controls, Plugins page.

### After the cutover, only if someone misses it

Sharded stores, OKF import, Obsidian vault export, `[mem_sync]`, the launcher's
Bench page, the managed Grafana stack, the System One judge, SR, seeded edges
and the other experimental retrieval switches that ship off.

CWoLa logging also waits. It is on today: each `/context` call adds a row to
`cwola_log`. Nothing in the answer depends on it, so those rows just stop.

Until then, opening a sharded store or turning one of these on gives a clear
error that names the feature. It is never silently ignored.

### Dropped

spaCy tagging, DeBERTa and NLI, LiteLLM and the rest of `[ribosome]`, session
consolidation (it asks that LLM to distil facts), the Headroom integration, PLR, ScoreRift and the federation bridge, replicas, the
tray and pywebview window, the biology-named import shims, and config keys that
already only print a "removed" warning.

Old config files still load. A dropped key gives one warning that names it.

Stores built with spaCy still open and search normally. New content added to
them is tagged by the rules tagger, as it is by default today.

## 6. Proving it gives the same answers

Python is the answer key. From approval on it takes bug fixes only.

### Preparation, in Python

1. A fixed clock for tests, read from one environment variable by both engines.
2. A stage dump: for one query, write the output of each stage (query terms,
   each tier's ranked list, fused list, reranked list, budget cut, trimmed text,
   final packet). It extends `StageCapture` in `retrieval/measurement.py`, which
   already records some of these. The Rust program writes the same format. The
   first stage that differs is where the bug is.
3. A small fixture store with awkward content: non-ASCII paths and text, odd
   JSON, empty documents, ties, long multi-line queries, code in each language.

### The three checks

| Check | Compares | Runs |
|---|---|---|
| Stage | every stage dump on the fixture store | CI, every PR |
| Board | first gold rank, delivered ids in order, delivered characters, delivered gold, and a hash of the delivered text; 10 beds, 7,039 questions, including the 947k bed | before each phase is called done |
| Write | the same sequence of normal queries and ingests on two copies of one store, then the tables themselves (except those of features left out in section 5) | before phase 2 and phase 3 are called done |

**Pass means identical.** Scores may differ in the last digits (relative
difference up to 1e-9) as long as ids, order and text are the same.

A difference is handled in one of three ways:

- Rust is wrong: fix Rust.
- Python is wrong, or depends on something random: fix Python, regenerate the
  answer key, then match it.
- Matching would be silly: record it in `rust/ACCEPTED_DIFFERENCES.md` with an
  example and the number of questions affected. **Max approves each entry.**

Known places to expect trouble: Python's Unicode rules for `\w`, `lower()` and
`isalnum()`; look-around in the tagger's patterns; rounding; character offsets
against byte offsets; JSON number formatting; and SQLite transaction timing.

**Speed.** On the 947k bed, Rust must be no slower than Python with the native
kernels, at the median and the 95th percentile, measured in the same session.
No speedup is promised until it is measured.

**Tests.** The Python suite is not translated line by line. Tests of HTTP, MCP
and CLI behaviour are rewritten to run against a running program, so they can
check both engines. Core logic gets new Rust tests. Tests for dropped features
go with them.

## 7. Plugins

Today a plugin is Python loaded into our process. In Rust, a plugin is **a
separate program that Cymatix starts and talks to over local HTTP**. The desktop
app already runs the launcher this way.

- **Package.** A signed folder, as today: `plugin.json`, `plugin.sig`, and the
  files listed with their hashes. The entry is now a program per platform
  instead of a Python module. The signing rules do not change.
- **Start.** Cymatix starts it with a one-time token in its environment. The
  plugin picks a loopback port and prints one ready line. Every call in either
  direction carries the token.
- **What it can offer.** Declared in `plugin.json`: background service, status,
  menu items and actions, panels, CLI commands, its own pages (passed through
  under `/plugins/<name>/`), and the security hooks: authenticate, authorize,
  retrieval scope, ingest policy, audit events.
- **What it can ask for.** Only the public HTTP API, with its token. Enterprise
  erasure deletes through the in-process store object today; it needs a
  hard-delete endpoint.
- **Failure.** For ordinary features, a dead plugin is restarted with the
  current backoff and shown as unavailable. For security hooks, any error,
  timeout or missing plugin **refuses the request**. An access-control plugin
  that is enabled but not running means the server answers nothing but health.
- **Panels** return data that the launcher renders, not HTML **(my call)**, so a
  plugin cannot put script into the dashboard.

A plugin can be written in any language. Moving Cymatix Pro is work in its own
repository. The desktop app does not switch over until Pro's remote-access
agent runs on the new design. The enterprise part may follow later, but its
hooks are in the protocol from the start **(my call)**.

## 8. Install, update, uninstall

**Install.** Each release has one archive per platform: Windows x64, macOS
arm64 and x64, Linux x64 and arm64. A short install script puts the program in
a per-user folder. The desktop app carries the same program.

**`pip install cymatix-context` keeps working (my call).** The PyPI package
becomes a wheel that contains only the program, with no dependencies. Existing
pip users get Rust by upgrading, and the package name stays ours.

**Update.** `cymatix update` replaces the pip-based update in section 6 of the
[uninstall and update design](2026-12-22-clean-uninstall-update-design.md):

| Installed by | What it does |
|---|---|
| install script | download, check signature and hash, swap the file, restart what was running, confirm the new version answers; put the old file back if it does not |
| pip, pipx, uv | print the exact command |
| desktop app | say that the app updates itself |

It never runs on its own. An update never rewrites a store.

**Uninstall.** The rules built in #657 are ported as they are. The new program
must also recognise and remove what the Python version left: its MCP entries,
services and shortcuts.

**MCP entries** start the `cymatix` program by full path. That also ends the
problem where `python -m` can load code from the project a chat has open.

**Unsigned programs.** Windows and macOS will warn about downloads until the
signing certificates exist (#477). This design does not solve that.

## 9. Order of work

Each phase ends with something usable and a check that must pass.

| Phase | Delivers | Done when |
|---|---|---|
| 0. Answer key | fixed clock, stage dump, fixture store, Rust workspace in CI | Python run twice gives identical dumps on Windows and Linux |
| 1. Query | the Rust server answers read-only `/context` and `/context/packet` on an existing store | stage and board checks pass; speed check passes |
| 2. Daily use | MCP, sessions, delivery log, learning writes, chat proxy | write check passes; Max uses it on a spare lane for a week without going back |
| 3. Ingest | chunking, tagging, indexes, ingest, sync | a store built from the same files has the same documents, tags and links; board check passes on a Rust-built bed |
| 4. The machine | CLI, launcher, plugin host, install, update, uninstall | desktop app runs on it; real install, update and uninstall pass in CI on all three systems |
| 5. Cutover | Python package deleted, docs and wiki rewritten, release | full board passes on the release build |

Each phase gets its own plan. Phase 0 and 1 are planned first, because phase 1
is where we learn whether exact matching is realistic.

**Stop rule.** If phase 1 ends with differences nobody can explain, phases 2 to
5 do not start. We decide then whether to accept a list of differences or stop.

**Until the cutover,** the Rust program is called `cymatix-rs` and runs on its
own port with its own copy of the store. The stable lane on 11437 stays Python.

**At the cutover,** the last Python tree is tagged `tombstone/python-engine`, as
was done for the encoders. The version number is Max's choice at that point.

## 10. Effect on current work

- **#657 (uninstall):** merge it. It cleans up Python installs that exist, and
  its rules are what gets ported.
- **`cymatix update` for pip:** not built. Section 8 replaces it.
- **MCP entries loading code from the open project:** still worth fixing in
  Python, because phases 0 to 4 leave Python in use.
- **New Python features:** none after approval.
- **Benchmarks:** scripts stay in Python. In-process runners switch to HTTP, and
  the server returns ranks and stage details when a request asks for them.
- **Joe's beds:** still valid. New beds record which engine built them.

## 11. Left to the builder

Module layout inside the crates, error types, the pool sizes, the stage dump's
exact format, how the fixture store is generated, and the Linux build target.
