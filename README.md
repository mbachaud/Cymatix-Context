# Cymatix Context

[![Website](https://img.shields.io/badge/website-cymatix.tech-ff9f43.svg)](https://cymatix.tech)
[![Discord](https://img.shields.io/badge/discord-join-5865F2.svg?logo=discord&logoColor=white)](https://discord.gg/pX7x7pA3Da)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![PyPI version](https://img.shields.io/pypi/v/cymatix-context.svg)](https://pypi.org/project/cymatix-context/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Release: v0.15](https://img.shields.io/badge/release-v0.15-ff9f43.svg)](CHANGELOG.md)

> **Same query, same answer: deterministic RAG for agents.**

Cymatix keeps your code and documents in one SQLite file on your own machine. Ask it a question and it finds the relevant pieces, trims them to a token budget and hands them to your agent, with a note on how far to trust them. At the default settings no model runs: no LLM, no embeddings, no GPU.

The same answer needs the same store: [what can change it](#same-answer). In the Python version, asking questions does too, unless you send `read_only: true`.

> **The Python engine is pending deprecation.** A Rust program is to replace it. Nothing changes for now: the Python package stays supported and gets fixes, no removal date is set, and your stores stay usable. [What this means](https://github.com/mbachaud/Cymatix-Context/wiki/Home#the-move-to-rust)

## Get started

You need Python 3.11 or later.

```bash
pip install "cymatix-context[mcp]"

cymatix ingest path/to/your/project/ --recursive     # build the store
cymatix query "how does the splice step work?"       # ask it
```

The store is `genomes/main/genome.db` under the folder you run this in. Ingest skips `.git`, `.venv`, `node_modules` and build output.

**Connect your agent.** Keep the server running, then add Cymatix to your chat host:

```bash
cymatix-server                                          # http://127.0.0.1:11437
cymatix mcp install --host claude-code --with-skill     # add --dry-run to look first
```

Hosts: `antigravity`, `claude-code`, `claude-desktop`, `cline`, `codex`, `cursor`, `gemini-cli`, `grok-build`, `kimi-code`, `opencode`, `pi`, `qwen-code`, `roo-code`, `t3-code`, `vscode` and `windsurf`.

More: [Getting Started](https://github.com/mbachaud/Cymatix-Context/wiki/Getting-Started) · [docs/SETUP.md](docs/SETUP.md) · [client guides](docs/clients/cymatix-context.md)

## Three ways to use it

| | Best for | Example |
|---|---|---|
| **MCP** | Coding agents and chat apps | `cymatix mcp install --host codex` |
| **CLI** | Scripts, CI, a quick look | `cymatix query "how does the splice step work?" --json` |
| **HTTP** | Your own tools, or any client with an OpenAI base URL | `POST /context`, or point the client at `/v1` |

All three search the same store with the same code. Reference: [MCP](https://github.com/mbachaud/Cymatix-Context/wiki/MCP-and-IDE-Integration) · [CLI](https://github.com/mbachaud/Cymatix-Context/wiki/CLI) · [HTTP API](https://github.com/mbachaud/Cymatix-Context/wiki/HTTP-API) · [Configuration](https://github.com/mbachaud/Cymatix-Context/wiki/Configuration)

## What comes back

You can ask in two ways:

- **Context** (`cymatix query`, `/context`, the MCP tool `cymatix_context`) returns the text of the documents, trimmed to about 7,000 tokens by default. Use it to **answer a question**.
- **A packet** (`cymatix packet`, `/context/packet`, `cymatix_context_packet`) returns a list of sources with a 280-character excerpt each, and says which may be out of date. Use it to **decide which files to open** before an edit. It isn't enough to answer from: in a [small test](docs/benchmarks/2026-12-24-packet-shape-answer-test.md), Claude Sonnet answered 20 of 32 questions correctly from context and 6 from packets.

Both carry one verdict, except `cymatix query`, which always prints `verdict: unknown`. On the command line, use `cymatix packet`:

- **`know { found, confidence }`**: the store holds an answer.
- **`miss { reason, escalate_to }`**: don't answer from the store alone. Read the files it names, or search elsewhere.

**The verdict isn't reliable until you calibrate it on your own store.** With the repository's `cymatix.toml` it says `miss` nearly every time, even when the right document is there. Without a config file the built-in values apply; they can say `know`, but were never fitted to your documents. Until you calibrate, go by the documents and the `reason`. [How to calibrate](docs/SETUP.md#confidence-calibration-optional-recommended-after-stage-1-bench-output-exists) · [full contract](https://github.com/mbachaud/Cymatix-Context/wiki/Agent-Contract)

## How it works

```
  query
    ▼
  0. Classify   rules pick the answer mode and a cap on documents
  1. Extract    keywords and entities
  2. Retrieve   BM25 + tags + synonyms + links between documents, fused by rank
  3. Re-rank    by how much of the query each document covers
  4. Splice     trim each document, keeping lines with query terms
  5. Assemble   fit the token budget, label each document, mark stale ones,
    ▼           leave out what this session already received
  context + know / miss
    ▼
  6. Persist    save the exchange to the store (in the background)
```

Stage by stage: [Pipeline](https://github.com/mbachaud/Cymatix-Context/wiki/Pipeline). The names in the code come from biology (gene, genome, ribosome); the [Lexicon](https://github.com/mbachaud/Cymatix-Context/wiki/Lexicon) translates them.

## Benchmarks

For how many questions does the context hold a right document? Measured on v0.15.0 with the shipped `cymatix.toml` and the native extension, on 24 test stores and 13,095 questions. No model, no GPU.

| Benchmark | Material | Questions | Right document found | Python p50 / p95 | Rust p50 / p95 |
|---|---|---:|---:|---:|---:|
| EnterpriseRAG-Bench, 947,531 chunks | company documents | 470 | **77.0%** | 373 / 1,278 ms | 164 / 412 ms |
| EnronQA | email | 500 | **94.8%** | 49 / 98 ms | 18 / 40 ms |
| EnronQA among 596,707 chunks | email | 500 | **88.6%** | 100 / 558 ms | 35 / 156 ms |
| LoCoMo | conversations | 2,378 | **56.3%** | 14 / 34 ms | 4 / 16 ms |
| MultiHop-RAG | news, several sources | 2,255 | **99.6%** | 20 / 46 ms | 8 / 29 ms |
| MuSiQue | Wikipedia, several sources | 2,417 | **90.4%** | 15 / 40 ms | 6 / 25 ms |
| CodeRAG-Bench, solutions | code | 663 | **100.0%** | 16 / 35 ms | 4 / 29 ms |
| SWE-bench | bug report → file | 489 | **70.6%** | 103 / 167 ms | 40 / 70 ms |
| MULoc | bug report → file | 680 | **50.0%** | 131 / 277 ms | 45 / 91 ms |
| CosQA | web query → code | 500 | **49.6%** | 22 / 44 ms | 4 / 5 ms |
| CodeRAG-Bench, library docs | documentation | 709 | **31.0%** | 80 / 147 ms | 33 / 55 ms |
| FinanceBench | financial filings | 150 | **16.0%** | 58 / 120 ms | 24 / 49 ms |
| BRIGHT, 12 subjects | questions that need reasoning | 1,384 | **30.8%** (12% to 45%) | 23 to 74 ms p50 | 7 to 38 ms p50 |

- **Rust gave the same answer as Python to every question**, 1.4 to 5.7 times as fast at the median.
- **This measures search, not answers.** Finding the right document doesn't mean a model will answer correctly, and where an answer needs several documents, one of them counts. The public leaderboards for these datasets score something else, so don't compare the numbers.
- **The settings were tuned on some of these questions**, SWE-bench and MULoc most directly. Expect less on your own data. The weight that helps those two costs a little on BRIGHT.
- **The stores were built with the older spaCy tagger**, so that releases stay comparable. Six of them rebuilt with today's default ingest found a right document for 6,229 of 8,409 questions instead of 6,264: slightly fewer.
- **Times** are for one question at a time over HTTP, on an AMD Ryzen 7 5800X with 48 GB of memory.

[Receipt](benchmarks/native/receipts/board_v0150_release_2026-12-24.json)

**Public leaderboard.** On [EnterpriseRAG-Bench](https://huggingface.co/spaces/onyx-dot-app/EnterpriseRAG-Bench-Leaderboard), where GPT-5.4 judges full answers, Cymatix scores **33.93%** overall: rank 23 of 26 as of 2026-09-18. That entry is **v0.6.3**. Later versions have not been submitted.

**Size.** The context for one question averaged **8,345 tokens** at default settings on the 947k bed, measured on v0.10.0 ([write-up](docs/benchmarks/2026-09-29-packet-token-cost.md)).

**More numbers.** [BASELINES.md](docs/benchmarks/BASELINES.md) lists every release with its receipts. [Older boards](docs/benchmarks/2026-12-24-readme-boards-to-v0-14.md) has the CoIR and LongMemEval results, 42 retrieval settings compared, and the chunk-size tests. [Benchmarks and Receipts](https://github.com/mbachaud/Cymatix-Context/wiki/Benchmarks-and-Receipts) explains the method.

## Good to know

- **The benchmarks used the native extension; `pip install` doesn't include it.** Without it, search runs on SQLite's own full-text index: slower, and with somewhat different results. Building it needs a Rust toolchain ([native/README.md in v0.15.0](https://github.com/mbachaud/Cymatix-Context/tree/v0.15.0/native)).
- **A store that never changes goes "stale" after about 15 days.** Freshness goes by age by default. Set `[context] freshness_basis = "source"` to compare each document with its file on disk instead.
- **"No relevant context" often means different words.** If your question says "cache" and your code says "redis", add the pair under `[synonyms]`.
- **Documents already sent in a session are left out of later packets.** Pass `ignore_delivered: true` to `/context` when you want everything, for example in a benchmark.
- <a id="same-answer"></a>**What can change an answer.** New or changed documents (chats that the proxy saves count too), what a session was already sent and asked about, and time: documents of the last two days rank a little higher, and labels show how old a document is.
  - **Python version:** asking does too. It notes which documents a question found and ranks them differently next time. Send `read_only: true` to `/context` or `/context/packet` to avoid that.
  - **Rust version:** asking changes nothing, unless `[retrieval] learn_from_questions` is on.
  - **A store that already learned from questions** keeps that when you switch learning off. Its answers then stay the same from one time to the next, but they can differ from those of a new store with the same documents. In the first hour they can still change, as the boost for recent use runs out.
- **Don't mix taggers.** The default `rules` tagger and the older `spacy` one write different tags. Re-ingest after switching.
- **The first start on a large store is busy.** From 50,000 chunks up, the server builds two indexes in the background and blocks writes meanwhile: about 2.5 minutes at 947k chunks.
- **Tell your agent what a `miss` means.** Without instructions, models tend to answer anyway. `cymatix_context.agent_prompt.full_fragment()` returns a text for your system prompt. The skill from `--with-skill` doesn't explain `miss`; it tells the agent to check what it gets against your files.
- **Continue IDE:** use Chat mode. The proxy does not route tool calls.

Problems? [Troubleshooting](https://github.com/mbachaud/Cymatix-Context/wiki/Troubleshooting).

## Optional parts

Everything here is off or not installed until you ask for it.

<details>
<summary><strong>Extras</strong>: <code>pip install "cymatix-context[NAME]"</code></summary>

<br>

| Extra | What it adds |
|---|---|
| `mcp` | The MCP server |
| `ast` | Splits Python, Rust, JavaScript and TypeScript along their syntax |
| `launcher`, `launcher-native`, `launcher-tray` | A supervisor page, its own window, a system tray icon |
| `otel` | Traces, metrics and logs through OpenTelemetry |
| `plugins` | Signature checks for plugins, and account sign-in |
| `plr` | A learned confidence score on packets |
| `rerank` | A neural re-ranker inside the server (PyTorch) |
| `cpu` | The older spaCy tagger |
| `nli` | The DeBERTa trimmer (PyTorch) |
| `codec` | Lets the launcher run the Headroom proxy |
| `accel` | Faster JSON |
| `trace-export` | Exports packet traces to Parquet |
| `scorerift` | The ScoreRift bridge |
| `all` | Most of these. Not included: `launcher-native`, `launcher-tray`, `plugins`, `trace-export` and `scorerift` |

</details>

<details>
<summary><strong>Settings worth knowing</strong> in <code>cymatix.toml</code></summary>

<br>

| Setting | What it does | Mind this |
|---|---|---|
| `[sync] enabled`, `roots` | Keeps folders up to date: re-ingests changed files, retires deleted ones | |
| `[encoder_daemon] url` | Re-ranks with a neural model on your GPU through the [Rust daemon](rust/rerank-daemon/README.md) | More hits on six of ten beds, fewer on one, and slower |
| `[budget] tight_packet_enabled` | Sends only the best one or two documents when it can | Experimental |
| `[budget] full_text_delivery` | Whole chunks instead of trimmed ones | Experimental; about twice the tokens with its companion chunks |
| `[retrieval_profiles.<name>]` | Search settings a caller picks per request | Experimental |
| `[ribosome] enabled` | Lets an LLM do the trimming | A model call per question |
| `[system_one] enabled` | Asks an outside service to judge packets | Experimental; **sends your question and document text to that service** |

Every key and its default: [Configuration](https://github.com/mbachaud/Cymatix-Context/wiki/Configuration).

</details>

## Observability

A local Grafana stack with dashboards at `localhost:3000`: run `scripts\setup-grafana-telem.ps1` on Windows or `scripts/setup-grafana-telem.sh` on Linux and macOS. Details: [docs/architecture/OBSERVABILITY.md](docs/architecture/OBSERVABILITY.md).

## What isn't ready

Cymatix is **beta** software. The open problems:

- **Finding the right document is still hard on some material.** Financial filings, library documentation and questions that need reasoning are the weakest; see the table above.
- **`know` / `miss` needs calibration** on each store.
- **The Rust engine is experimental.** After v0.15.0 it can ingest and answer without Python, but it is not released: you have to build it from source.
- **Split ("sharded") stores** deliver about as much as a single store but answer several times slower.
- **The cymatics stage is unproven.** The 256-bin word spectrum that gave the project its name is a cheap re-ordering signal. In a [test on 18 questions](docs/benchmarks/2026-07-29-cymatics-ablation-verdict.md) it did no better than plain word hashing, and leaving it out did not lower the average result.

## Learn more

The **[wiki](https://github.com/mbachaud/Cymatix-Context/wiki)** is the main documentation, also at <https://cymatixcontext.com/wiki/>. In this repository, [docs/README.md](docs/README.md) maps the rest, [CONTRIBUTING.md](CONTRIBUTING.md) explains how to help and [CHANGELOG.md](CHANGELOG.md) lists what changed. Questions, and arguments about the receipts: [Discord](https://discord.gg/pX7x7pA3Da).

## License and built on

[Apache-2.0](LICENSE); third-party notices are in [NOTICE](NOTICE). The core install and the native extension use only permissively licensed parts. The one copyleft extra we know of is `launcher-tray` (pystray, LGPL-3), which is why `all` leaves it out. `scorerift` and any model you load have licenses of their own.

Built on [SQLite](https://sqlite.org/), [Tantivy](https://github.com/quickwit-oss/tantivy) and [PyO3](https://pyo3.rs/). Optional: [spaCy](https://spacy.io/), [Headroom](https://github.com/chopratejas/headroom), [bge-reranker-v2-m3](https://huggingface.co/BAAI/bge-reranker-v2-m3) and [ONNX Runtime](https://onnxruntime.ai/). Ideas from Howard's temporal context model (2005) and Stachenfeld's successor representation (2017).
