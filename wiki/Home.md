# Cymatix Context

Coordinate-index engine for LLM agents. It retrieves, weighs, and compresses
a corpus into a context window — without a single LLM call on the retrieval
path.

- **Version:** this wiki documents **v0.16.0**, the first version without Python:
  Cymatix is one program now, written in Rust. Your stores and settings stay, and
  answers are the same. If you had an older version, read
  [Coming from Python](Coming-from-Python). What each version brought is in
  [Roadmap and Releases](Roadmap-and-Releases).
- **Install:** a script, a download, or `pip install cymatix-context`. It needs
  nothing else. Start at [Getting Started](Getting-Started).
- **License:** Apache-2.0.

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

- **Local-first.** One program and one file on one machine; the server binds
  loopback (`127.0.0.1:11437`) by default. The published operating point is
  829,131 fragments ingested on a single consumer desktop.
- **No model on the way to an answer.** Dense (BGE-M3), SPLADE and the
  path-key index were turned off in 2026-08 and removed in 0.14.0, each on a
  measurement. The last places a model could run, re-ranking and the
  compressor, went with the Python version. See [Pipeline](Pipeline).
- **A know/miss contract instead of a similarity score.** The contract
  *shape* is stable and load-bearing. The `confidence` scalar is under active
  recalibration and is **not** a reliable trust signal on current internal
  beds ([#287](https://github.com/mbachaud/Cymatix-Context/issues/287),
  [#239](https://github.com/mbachaud/Cymatix-Context/issues/239)) — rely on
  `found` / `reason` today. See [Agent Contract](Agent-Contract).
- **Token economics.** Across N=15 query shapes measured May 2026: median **2,757**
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
| [Getting Started](Getting-Started) | Install, four-command quickstart, three workflows |
| [Coming from Python](Coming-from-Python) | What to do once after 0.15.0, and what is gone |
| [Troubleshooting](Troubleshooting) | The recurring failure modes as symptom → fix, plus the gotcha list |

**Concepts**

| Page | What's on it |
|---|---|
| [Pipeline](Pipeline) | The seven stages, what each does and what it cost to get right |
| [Retrieval Dimensions](Retrieval-Dimensions) | The dimension table, RRF fusion, the cymatics honesty note |
| [Agent Contract](Agent-Contract) | know/miss shape, the prompt fragment, freshness downgrades, packet semantics |
| [Architecture Map](Architecture-Map) | Where the code is, knowledge-store shape, session registry, storage notes |
| [Lexicon](Lexicon) | Biology-to-software vocabulary mapping and what stays legacy on the wire |

**Reference**

| Page | What's on it |
|---|---|
| [Configuration](Configuration) | Every `cymatix.toml` section, defaults, flip dates, env precedence |
| [HTTP API](HTTP-API) | Endpoint tables, a full `/context/packet` example, security knobs |
| [CLI](CLI) | Command table, the `--json` agent workflow, `status` / `diag corpus` |
| [MCP and IDE Integration](MCP-and-IDE-Integration) | MCP config, tool roster, Claude Code, Continue, OpenAI proxy |
| [Observability](Observability) | Setup, enable precedence, Grafana dashboards, metric families |

**Project**

| Page | What's on it |
|---|---|
| [Benchmarks and Receipts](Benchmarks-and-Receipts) | Token economics, shipped-defaults numbers, encoder-isolation receipts, comparability rules |
| [Roadmap and Releases](Roadmap-and-Releases) | Release contents back to 0.9.0, deferred ledger, versioning |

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
