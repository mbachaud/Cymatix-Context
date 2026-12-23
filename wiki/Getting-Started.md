# Getting Started

Install, ingest, query, verify — then pick one of three workflows. This page
is the condensed path; the canonical install document with every nuance is
[`docs/SETUP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/SETUP.md).

## Requirements

- **Python 3.11–3.13.** The wheel classifies exactly these three. 3.14 works
  in practice but is not classified — `torch` and `pystray` wheels lag
  upstream Python by months, so 3.14 may force a source build. Pin 3.12 or
  3.13 if you have a choice.
- **SQLite with FTS5.** Bundled on Windows and Linux with CPython 3.11+.
  **macOS: the system SQLite that ships with Apple Python often lacks FTS5** —
  install a current SQLite via Homebrew and make sure your Python links it.
  Without FTS5 the BM25 tier is unavailable and `cymatix ingest` fails at
  document-table init.

  ```bash
  python -c "import sqlite3; c = sqlite3.connect(':memory:'); \
    c.execute('CREATE VIRTUAL TABLE t USING fts5(x)'); print('ok')"
  ```

- **Ollama** (reachable at `http://localhost:11434`) — the default chat
  upstream for the OpenAI-compatible proxy, and the usual local target of
  the optional compressor (legacy: ribosome) when it runs through the
  `litellm` backend with an `ollama/` model. The retrieval path makes no
  model call, so with the compressor disabled (the shipped default) the CLI
  and `/context` work without it. Verify with
  `curl -s http://localhost:11434/api/tags` — the response must be JSON.
- **Disk.** A full `[all]` install pulls roughly 2 GB (dominated by `torch`,
  `headroom-ai`, tree-sitter parsers). The lean
  proxy-only path (`cpu,plr`) is roughly 150 MB. The knowledge store
  (legacy: genome) grows linearly with corpus size — an 18.5k-document store
  is ~250 MB.

## Which extras to install

Core install is dependency-light (FastAPI + SQLite, no torch). Most operators
install two or three extras, not `[all]`.

| Extra | Enables | Install when |
|---|---|---|
| *(core)* | HTTP server, `/context`, `/context/packet`, FTS5 retrieval | Always — it is the base wheel |
| `cpu` | The spaCy NER ingest tagger | You set `[ingestion] tagger_impl = "spacy"`. On 0.13.1 and earlier spaCy is the only tagger, so it is needed for any ingest; from 0.13.2 the default rules tagger needs no extra |
| `plr` | `numpy` + `joblib` + `scikit-learn` for the PLR query-confidence head (`[plr] enabled = true` ships on) | You want `plr_confidence` on `/context/packet`; without it the head turns itself off |
| `rerank` | `torch` + `transformers` for the in-process cross-encoder rerank (the shipped model-free `"coverage"` rerank needs neither) | You set a neural `[retrieval] rerank_model` and no `[encoder_daemon] url` |
| `embeddings` | **Deprecated alias** (#593): installs `plr` + `rerank`. It used to pull `sentence-transformers` for SEMA and BGE-M3 dense, both removed in 0.14.0 | Never for a new install; name `plr` / `rerank` instead |
| `mcp` | `python -m cymatix_context.mcp_server` | Claude Code, Codex, Gemini CLI, Antigravity, or any MCP host |
| `ast` | Tree-sitter chunking for Python / Rust / JS / TS | You ingest source code, not just prose |
| `nli` | Standalone `torch` + `transformers` for the DeBERTa backend | You flipped the compressor backend to `"deberta"` |
| `otel` | OpenTelemetry SDK + OTLP gRPC exporter + FastAPI instrumentation | You want the Grafana dashboards to have data |
| `launcher` | `cymatix-launcher` / `cymatix-status` console scripts, supervisor | Any flow that uses the tray or the batch launchers |
| `launcher-native` | `launcher` plus `pywebview` native-window dashboard | You want a desktop window and cannot take LGPL deps |
| `launcher-tray` | `launcher` plus `pystray` + Pillow + pywin32 (Windows) — the system-tray icon | Daily-driver desktop flow. `pystray` is **LGPL-3**, runtime-only optional |
| `codec` | `headroom-ai[proxy,code]` — the CPU-resident compression proxy + dashboard | You want the Headroom proxy lifecycle |
| `accel` | `orjson` fast path on `/context` and `/ingest` | Small always-on perf win |
| `trace-export` | `datasets` + `pyarrow` + `jsonschema` for `cymatix trace export` | You export packet traces (new in 0.11.3) |
| `scorerift` | The ScoreRift companion package | You run the ScoreRift integration (most do not) |
| `all` | The full feature surface minus `dev` (contributor-only), `launcher-tray` (LGPL), `launcher-native` (pywebview), `trace-export`, and `scorerift` (separate package); ~2 GB | You want everything Apache-2.0-clean and do not care about disk |

Two things that have bitten operators:

- `[all]` does **not** include `launcher-tray` (LGPL), `scorerift`
  (separate package), or `trace-export`. Add `,launcher-tray` explicitly if
  you want the tray.
- `[embeddings]` is a deprecated alias (#593) for `[plr]` + `[rerank]`, so it
  pulls `torch`. Name the extra you need instead; most installs want
  `[plr]` and not `[rerank]`.

Full matrix with the exact `pyproject.toml` line numbers:
[`docs/SETUP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/SETUP.md).

## Quickstart

```bash
# 1. Install (README's recommended working set)
pip install "cymatix-context[cpu,mcp,plr]"
# Betas of the next release (vX.Y.ZbN, cut from the beta branch) are opt-in:
# pip install --pre "cymatix-context[cpu,mcp,plr]"

# 2. On 0.13.1 and earlier only: install the spaCy pipeline. pip never pulls
#    it, and ingest fails without it. From 0.13.2 the default rules tagger
#    needs no model (skip this step unless you set tagger_impl = "spacy").
python -m spacy download en_core_web_sm

# 3. Ingest your project
cymatix ingest path/to/your/project/ --recursive

# 4. Query — no server, no daemon
cymatix query "how does the splice step work?"
```

For a headless proxy instead of the CLI, the lean set is
`pip install -e ".[cpu,plr]"` (~150 MB) and then `cymatix-server`.

## First ingest

- **Which tagger runs at ingest.** From 0.13.2 the default
  `[ingestion] tagger_impl = "rules"` needs no spaCy. On 0.13.1 and earlier,
  or with `tagger_impl = "spacy"`, the spaCy pipeline is a hard requirement:
  the `cpu` extra installs the spaCy *library*, `en_core_web_sm` is a
  separate artifact, and without it every `/ingest` POST returns HTTP 422
  and nothing is ingested
  ([#313](https://github.com/mbachaud/Cymatix-Context/issues/313)). Pin the
  build if you need reproducibility:
  `python -m spacy download en_core_web_sm-3.8.0 --direct`. The two taggers
  build different stores, so re-ingest after switching
  ([Configuration](Configuration#ingestion-fast-path-ingest-after-0131)).
- **Multi-file ingest (0.13.2)** runs a worker pool sized to the
  machine. A parallel run of 50 or more files defers secondary indexes to the
  end, and the run then builds the native `.tagidx` / `.tantivy` sidecars if
  `cymatix_native` is installed. Flags: [CLI](CLI).
- **Extension filter.** `cymatix ingest` walks top-level only unless you pass
  `--recursive`, and filters to `.txt .md .rst .py .ts .js .json .toml .yml
  .yaml` by default. Repeat `--ext` to add more; single files are filtered too.
- **The synonym map is the most common cause of "no relevant context".**
  Retrieval matches query keywords against the tags assigned at ingest time.
  If your vocabulary differs from your corpus's, add mappings under
  `[synonyms]` in `cymatix.toml` (for example `cache` → `redis`, `ttl`,
  `invalidation`) before concluding that retrieval is broken.
- **Where the store lands.** Default path is `genomes/main/genome.db`,
  relative to the run directory — not the project root. Override per process
  with `CYMATIX_STORE_PATH` (legacy: `CYMATIX_GENOME_PATH`), or in config:

  ```toml
  [knowledge_store]                     # legacy spelling: [genome]
  path = "genomes/main/genome.db"
  ```

- **Keeping a folder fresh.** `cymatix ingest` only adds. To keep tracked
  folders in step with the store (changed files re-ingested, the stale and
  deleted files' chunks tombstoned), turn on `[sync]` with
  `enabled = true` and `roots = [...]` — default off, it runs inside the
  server, and `GET /sync/status` reports it
  ([#473](https://github.com/mbachaud/Cymatix-Context/pull/473), 0.11.0).
- **No dense vectors are written at ingest.** On 0.13.3 and earlier
  `[ingestion] dense_embed_on_ingest` was off by default (since 2026-08-19,
  [#371](https://github.com/mbachaud/Cymatix-Context/issues/371)); from
  0.14.0 BGE-M3 dense is removed entirely
  ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)) and the
  knob is ignored.

## Verify

```bash
cymatix status                # store reachable + config valid (+ optional server probe)
cymatix diag corpus           # corpus shape: documents, fragments, tiers, compression ratio
curl -s http://127.0.0.1:11437/health | python -m json.tool
```

- `cymatix status` runs three checks — knowledge store reachable with a
  document count ≥ 0, config valid, and an optional HTTP-server / launcher
  probe (skip it with `--no-network`). Exit `0` healthy, `3` if the store or
  config check failed.
- `cymatix diag corpus` reports total documents, total fragments, the tier
  distribution (open / euchromatin / heterochromatin), the compression ratio,
  and best-effort staleness.
- `/health` reports `status` (`ok` or `degraded`), the package `version`, the
  document count (`genes`), the compressor, the upstream URL, and
  `upstream_state`. With the compressor disabled (the shipped default) the
  upstream is not probed and reads `"inactive"`; otherwise it is `"ok"` or
  `"unreachable"`. Telemetry state is not on `/health` — see
  [Observability](Observability).

A `Connection refused` on `/health` just means no server is running — the CLI
workflow below does not need one.

## Three workflows

### CLI only — no server, no daemon

- Every command runs the pipeline in-process against the store on disk, so
  there is nothing to start and nothing to keep warm.
- All the agent-facing commands take `--json` and emit the same shapes as the
  MCP and HTTP surfaces, so a subprocess-driving agent can swap freely:
  `cymatix query`, `cymatix packet`, `cymatix refresh-targets`,
  `cymatix document get` (legacy: `cymatix gene get`), `cymatix neighbors`.
- Operator commands: `cymatix ingest`, `cymatix status`,
  `cymatix diag corpus`, `cymatix config show`, `cymatix mcp lanes` /
  `cymatix mcp install`, `cymatix compare`, and `cymatix trace export`.
- Because there is no daemon, each invocation pays its own start-up. Prefer
  the proxy if you are issuing many queries in a tight loop.
- Reference: [CLI](CLI).

### HTTP proxy — IDE and OpenAI-compatible clients

- Start it with `cymatix-server` (binds `127.0.0.1:11437`), or directly:
  `python -m uvicorn cymatix_context._asgi:app --host 127.0.0.1 --port 11437`.
- Point any OpenAI-compatible client at it with no code change:
  `OPENAI_BASE_URL=http://localhost:11437/v1 your-app`.
- The agent-safe surface is `POST /context` and `POST /context/packet`:

  ```bash
  curl -s http://127.0.0.1:11437/context/packet \
    -H "content-type: application/json" \
    -d '{"query": "how does the freshness gate demote stale docs?"}'
  ```

- Each of those responses carries a `packet_id` (also the
  `X-Cymatix-Packet-Id` header) whether or not tracing is on. Tracing is on
  by default, so you can read the packet back with `GET /trace/{packet_id}`;
  the default `metadata` level stores keyed hashes and ids, no raw query or
  chunk text. Set `[trace] enabled = false` to record nothing.
- In Continue IDE, use **Chat mode, not Agent mode** — the proxy does not
  handle tool routing.
- A loopback bind is **not** authentication: any process on the host can reach
  the port. Set `[server] admin_token` to gate `/admin/*`, `/ingest`,
  `/consolidate`, and `/trace/*`. Reference: [HTTP API](HTTP-API),
  [Configuration](Configuration).

### MCP — Claude Code, Codex, Gemini CLI, Antigravity

- Install the `mcp` extra, run the backend, then register the shim. For
  Claude Code, Claude Desktop, Codex, Cursor, Gemini CLI and eleven more hosts,
  `cymatix mcp install --host claude-code` (or another id from
  [CLI](CLI)) writes the entry for you, backing up the file first. By hand:

  ```json
  {
    "mcpServers": {
      "cymatix-context": {
        "command": "python",
        "args": ["-m", "cymatix_context.mcp_server"],
        "cwd": "/absolute/path/to/your/project",
        "env": { "CYMATIX_MCP_URL": "http://127.0.0.1:11437" }
      }
    }
  }
  ```

- The server self-identifies as `cymatix` and its tools are named
  `cymatix_*`; hosts prefix them with the entry name, so Claude Code shows
  `mcp__cymatix-context__cymatix_health`.
- Set `CYMATIX_AGENT`, `CYMATIX_USER`, and `CYMATIX_PARTY_ID` in that `env`
  block so multi-agent sessions do not collide on the same attribution
  identity. If the server has `[server] admin_token` set, add
  `CYMATIX_ADMIN_TOKEN` too, or `cymatix_ingest` gets a 401.
- **The consuming agent must import the prompt fragment.** Without it, capable
  models paint over `do_not_answer_from_genome=true` and answer from their
  training prior. Prepend `cymatix_context.agent_prompt.full_fragment()` to
  the system prompt. See [Agent Contract](Agent-Contract).
- Reference: [MCP and IDE Integration](MCP-and-IDE-Integration), and the
  per-host guides under [`docs/clients/`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/cymatix-context.md).
  Direct MCP needs neither the model proxy nor the tray.

## When something goes wrong

Start at [Troubleshooting](Troubleshooting) — port conflicts, missing extras,
malformed config, an unreachable upstream, a locked or frozen knowledge
store, all-stale misses, and the empty-`/context` cases are all indexed there
by symptom.

## Removing Cymatix

`cymatix uninstall --dry-run` shows everything Cymatix has put on your machine;
`cymatix uninstall` removes it (after 0.14.2). Your knowledge stores, vault
exports and `cymatix.toml` are kept unless you add `--delete-data`. The last
line it prints removes the Python package itself. Don't delete `~/.cymatix` by
hand: the default vault export lives in it. More on [CLI](CLI).

## Go deeper

- [`docs/SETUP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/SETUP.md) — full extras matrix, tray flow, env-var table, uninstall
- [`docs/TROUBLESHOOTING.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/TROUBLESHOOTING.md) — symptom / cause / fix / verify / prevention for each failure mode
- [`docs/config-reference.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/config-reference.md) — every setting and every env override
- [`docs/clients/cli.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/cli.md) — the operator CLI reference
- [`docs/operator-runbooks.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/operator-runbooks.md) — backfill and calibration procedures with timings
- Next: [Configuration](Configuration) · [CLI](CLI) · [HTTP API](HTTP-API) · [MCP and IDE Integration](MCP-and-IDE-Integration)
