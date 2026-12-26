# Cymatix Context

Coordinate-index engine for LLM agents. It retrieves, weighs, and compresses
a corpus into a context window — without a single LLM call on the retrieval
path.

- **Version:** this wiki documents **v0.15.0**, released 2026-12-24
  (PyPI `0.15.0`). It closes several gaps through which one party could see
  another party's documents in a shared store, adds `cymatix uninstall`
  ([#657](https://github.com/mbachaud/Cymatix-Context/pull/657)), and contains the Rust server in development, which is to
  replace the Python engine: see [The move to Rust](#the-move-to-rust).
  **0.14.2** (2026-12-22) fixed a server deadlock ([#640](https://github.com/mbachaud/Cymatix-Context/pull/640)) and
  freezes during folder sync ([#643](https://github.com/mbachaud/Cymatix-Context/pull/643)), stopped sync from hiding
  a file when its copy is deleted ([#644](https://github.com/mbachaud/Cymatix-Context/pull/644)), and gave the
  title of a long query its weight back ([#634](https://github.com/mbachaud/Cymatix-Context/pull/634)), which
  brought SWE-bench and MULoc above 0.13.1.
  **0.14.1** (2026-12-22) was mostly fixes: a document write no longer turns off
  the native search path ([#645](https://github.com/mbachaud/Cymatix-Context/pull/645)),
  server memory no longer grows with every question
  ([#650](https://github.com/mbachaud/Cymatix-Context/pull/650)), and sharded stores
  answer and rank like a single store ([#649](https://github.com/mbachaud/Cymatix-Context/pull/649)).
  It also added the launcher's Plugins page
  ([#639](https://github.com/mbachaud/Cymatix-Context/pull/639)) and removed the Headroom
  Kompress compressors ([#632](https://github.com/mbachaud/Cymatix-Context/pull/632)).
  **0.14.0** (2026-12-09) removed the retired encoder paths and killed
  retrieval arms ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593):
  BGE-M3 dense, SPLADE, SEMA and the cold tier, COVER walk, PKI, additive
  fusion, the Python encoder daemon); all were off by default, so shipped
  retrieval is unchanged. Their switches still parse and warn once. It added
  EXPERIMENTAL per-request retrieval profiles
  ([#625](https://github.com/mbachaud/Cymatix-Context/pull/625)). 0.13.3
  (2026-12-08) changed no shipped default. **0.13.2** (also
  2026-12-08) is the release that changed ingest and retrieval defaults:
  rules tagger, sidecars built at ingest, v2 Tantivy schema, BM25-dominant
  fusion with coverage rerank, packet trace on. Stores built before 0.13.2
  are not comparable with ones built after without a rebuild, and SWE-bench
  and MULoc regressed on the v2 path until 0.14.2
  ([#620](https://github.com/mbachaud/Cymatix-Context/issues/620)).
  Changes are cited by PR number where they appear.
  The Tier-2 lexicon aliases the pages present as canonical
  ([#419](https://github.com/mbachaud/Cymatix-Context/pull/419)) follow the 0.9.1 tag and are not in the 0.9.1 wheel — on that
  wheel the legacy spellings are the ones that resolve. See
  [Roadmap and Releases](Roadmap-and-Releases) for the release contents.
- **Install:** `pip install cymatix-context` (Python 3.11+). Start at
  [Getting Started](Getting-Started).
- **License:** Apache-2.0.

## The move to Rust

- **The Python engine is pending deprecation** (from 0.15.0). A Rust program,
  `cymatix` like its command, is to replace it, so that installing Cymatix no longer needs
  Python.
- **Nothing changes for you now.** The Python package stays the supported way to
  run Cymatix. It gets fixes, but no new features.
- **No removal date is set.** Python goes only when the Rust program can do
  everything it does, and a release will announce it first. Your stores stay
  usable: both engines read the same files.
- **Where Rust stands:** after 0.15.0 it does what a computer needs without
  Python: it installs, ingests, answers, serves MCP and the proxy, connects chat
  programs, shows the dashboard, runs plugins, updates itself and uninstalls.
  From the same files it builds the same store and gives the same answers. It has
  no OKF import and does not run Python plugins. It is not released: it can be
  built from source and tried on a copy of a store:
  [`[[lanes]] program`](Configuration#lanes-several-stores-and-engine-builds-at-once-0110).

## What it is

- A persistent knowledge store (legacy: genome) — one SQLite file — plus a
  seven-stage retrieval pipeline that assembles a token-budgeted context
  window per turn.
- Four ways in, all over the same retrieval primitives and the same JSON
  shapes: a CLI, an MCP tool surface, an OpenAI-compatible proxy, and raw
  HTTP.
- Every response carries an explicit agent contract: `know { found,
  confidence }` (grounded — you may answer) or `miss { reason, escalate_to }`
  (not found — don't answer from the knowledge store).
- Every `/context` and `/context/packet` response also carries a `packet_id`
  (body field and `X-Cymatix-Packet-Id` header). With `[trace]` on (the
  default), the server records a metadata-only event per packet that you
  can read back by that id
  ([#493](https://github.com/mbachaud/Cymatix-Context/issues/493)).
- The name comes from the engine's cymatics stage: each term is hashed (MD5)
  into one of 256 bins and given a small Gaussian spread, and query and
  candidate are compared as the resulting 256-dimensional vectors. "Cymatics"
  is a mnemonic for that binned spectrum, not a claim of signal-processing
  semantics — and the signal has **not yet been isolated** against hashed
  bag-of-words or random-bin controls. Treat it as an experimental cheap
  feature. Detail: [Retrieval Dimensions](Retrieval-Dimensions).

![Four client surfaces — CLI, MCP, OpenAI-compatible proxy, and raw HTTP — feed one pipeline, which reads and writes a single SQLite knowledge store, with an optional OpenTelemetry side-tap to a Grafana stack.](assets/surfaces.svg)

## Why it is built this way

- **Local-first.** SQLite plus FastAPI on one machine; the proxy binds
  loopback (`127.0.0.1:11437`) by default. The published operating point is
  829,131 fragments ingested on a single consumer desktop — on the
  *unsharded* engine. From 0.14.1 a sharded store delivers about
  as much on the three beds compared ([#649](https://github.com/mbachaud/Cymatix-Context/pull/649)),
  but its queries are several times slower.
- **LLM-free by default on the retrieval path.** Dense (BGE-M3) and SPLADE
  were turned off in 2026-08 and removed in 0.14.0, as was the path-key
  index (off since 2026-08-17), each flip receipt-gated; the
  cross-encoder rerank has always shipped default-off. The only model stage
  is the optional splice/compressor (legacy: ribosome), which is disabled by
  default. See [Pipeline](Pipeline).
- **A know/miss contract instead of a similarity score.** The contract
  *shape* is stable and load-bearing. The `confidence` scalar is under active
  recalibration and is **not** a reliable trust signal on current internal
  beds ([#287](https://github.com/mbachaud/Cymatix-Context/issues/287),
  [#239](https://github.com/mbachaud/Cymatix-Context/issues/239)) — rely on
  `found` / `reason` today. See [Agent Contract](Agent-Contract).
- **Token economics.** With the compressor disabled (the default LLM-free
  config), across N=15 query shapes measured May 2026: median **2,757**
  tokens per turn, **2.9× fewer** than standard RAG (top-5 × 1,500 + 500
  overhead = 8,000 tokens). *Caveat: that denominator is a configurable
  modeled baseline, not a measured competitor run; the multi-turn figures
  (~40% savings, 37× on repeated retrievals) are **unverified design
  estimates** pending the `cymatix_session_tokens_saved_total` counter.*
  Reproducer and the full table: [Benchmarks and
  Receipts](Benchmarks-and-Receipts).
- **One file on disk.** The knowledge store is a single SQLite database in
  WAL mode with FTS5 (default `genomes/main/genome.db`). Back it up by
  copying the file; delete it to start fresh.
- **Receipts culture.** Defaults change only behind a measurement, and the
  disclosures that cost something get published too — turning dense off
  carries a measured p50 latency regression (×2.5–2.6 at 100k fragments,
  shrinking to ×1.09–1.38 at the 829k operating point,
  [#374](https://github.com/mbachaud/Cymatix-Context/issues/374)); the
  mitigation has not landed. The ledger is
  [`docs/benchmarks/BASELINES.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/benchmarks/BASELINES.md).

## Pages

**Start**

| Page | What's on it |
|---|---|
| [Getting Started](Getting-Started) | Requirements, extras decision table, four-command quickstart, three workflows |
| [Troubleshooting](Troubleshooting) | The recurring failure modes as symptom → fix, plus the gotcha list |

**Concepts**

| Page | What's on it |
|---|---|
| [Pipeline](Pipeline) | The seven stages, what's optional, what's algorithmic vs model |
| [Retrieval Dimensions](Retrieval-Dimensions) | The dimension table, RRF fusion, the cymatics honesty note |
| [Agent Contract](Agent-Contract) | know/miss shape, the prompt fragment, freshness downgrades, packet semantics |
| [Architecture Map](Architecture-Map) | Package layout, knowledge-store shape, session registry, storage notes |
| [Lexicon](Lexicon) | Biology-to-software vocabulary mapping and what stays legacy on the wire |

**Reference**

| Page | What's on it |
|---|---|
| [Configuration](Configuration) | Every `cymatix.toml` section, defaults, flip dates, env precedence |
| [HTTP API](HTTP-API) | Endpoint tables, a full `/context/packet` example, security knobs |
| [CLI](CLI) | Command table, the `--json` agent workflow, `status` / `diag corpus` |
| [MCP and IDE Integration](MCP-and-IDE-Integration) | MCP config, tool roster, Claude Code, Continue, OpenAI proxy |
| [Observability](Observability) | Setup scripts, enable precedence, Grafana dashboards, metric families |

**Project**

| Page | What's on it |
|---|---|
| [Benchmarks and Receipts](Benchmarks-and-Receipts) | Token economics, shipped-defaults numbers, encoder-isolation receipts, comparability rules |
| [Roadmap and Releases](Roadmap-and-Releases) | Release contents from 0.11.x back to 0.9.0, deferred ledger, versioning |

## Elsewhere

- Site: <https://cymatix.tech>
- Open-core docs: <https://cymatixcontext.com>
- Repository: <https://github.com/mbachaud/Cymatix-Context>
- Package: <https://pypi.org/project/cymatix-context/>
- Discord: <https://discord.gg/pX7x7pA3Da>

## Go deeper

- [`README.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/README.md) — the short version, with the proof table
- [`docs/MISSION.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/MISSION.md) — what the project is actually trying to do
- [`docs/DESIGN_TARGET.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/DESIGN_TARGET.md) — why the primary consumer is an LLM agent, not a human reader
- [`docs/SETUP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/SETUP.md) — the canonical install path
- Next: [Getting Started](Getting-Started) · [Pipeline](Pipeline) · [Benchmarks and Receipts](Benchmarks-and-Receipts)
