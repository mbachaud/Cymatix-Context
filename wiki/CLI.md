# CLI

- `cymatix` is the **cold-start** surface. Every invocation is a fresh Python
  process: it opens the SQLite knowledge store (read-only by default), runs one
  operation, and exits. No daemon, no long-lived state, no server required.
- That makes it the natural surface for **scripts, CI, and subprocess-driving
  agents**. An agent can run a full retrieve → verify → drill → reread loop
  without an MCP host or an HTTP port.
- **Every agent-facing command takes `--json`,** built by the same code as the
  matching MCP tool and HTTP endpoint, so the item shapes match and a caller
  can swap surfaces with little or no parser change. The envelopes differ in
  a few places; see the shapes table under the `--json` workflow below.
- **Canonical spellings come first.** `cymatix document get` and `--max-docs`
  are the software-lexicon forms; `cymatix gene get` and `--max-genes` are
  legacy aliases and remain fully supported, not deprecated.
- The long-lived HTTP surface is a separate entry point: `cymatix-server`. See
  [HTTP API](HTTP-API).

## Commands

| Command | Purpose |
|---|---|
| `cymatix query "<text>"` | Run the retrieval pipeline once and print the result |
| `cymatix packet "<text>"` | Freshness-labeled agent-safe evidence bundle: `verified` / `stale_risk` items plus a `refresh_targets` reread plan |
| `cymatix refresh-targets "<text>"` | The reread plan only, no evidence items |
| `cymatix document get <id>` *(legacy: `cymatix gene get`)* | Full document model — content, tags, signals, fragments, lifecycle tier, embedding |
| `cymatix document preview <id>` *(legacy: `cymatix gene preview`)* | Content-only char-capped snippet for a cheap relevance check |
| `cymatix neighbors "<text>"` | Kept for compatibility; always empty from 0.14.0 (it was a SEMA vector search, removed in #593) |
| `cymatix ingest <path>` | Add a file or directory to the knowledge store |
| `cymatix status` | Store reachable, config valid, optional server probe |
| `cymatix diag corpus` | Corpus shape: documents, fragments, tier mix, compression ratio, staleness |
| `cymatix diag bed [--db PATH] [--identity]` | Bed provenance: what built this store, on what code, and how it has aged. `--identity` adds the live document-id digest (a full scan) |
| `cymatix config show [--text] [--config PATH]` | The effective configuration — TOML merged with env overrides. JSON by default; `--text` prints flat `key=value` lines |
| `cymatix mcp lanes` | List the configured lanes: name, role, URL, MCP entry name, store path (0.11.0) |
| `cymatix mcp install --host H [--lane L] [--with-skill]` | Point a chat host's MCP config at a lane (0.11.0), optionally with the shared skill |
| `cymatix mcp install-skill --host H` | Install only the shared `SKILL.md` for a host |
| `cymatix mcp install-plugin --host antigravity` | Install a self-contained Antigravity plugin (MCP entry and skill) |
| `cymatix mcp remove (--host H \| --all) [--lane L]` | Take Cymatix entries out of a chat host's MCP config (0.15.0) |
| `cymatix uninstall [--dry-run] [--delete-data]` | Remove Cymatix from this machine; stores are kept unless you ask (0.15.0) |
| `cymatix compare --lanes A,B --queries FILE` | Run the same queries against two lanes and write a diff receipt (0.11.0) |
| `cymatix mcp serve --http [--port N] [--lane L] [--profile P]` | Serve the MCP tools over loopback streamable HTTP for clients that cannot spawn a stdio process (0.12.0) |
| `cymatix trace export --in SRC --out DIR` | Shareable, re-keyed export of metadata-level packet traces (0.11.3) |
| `cymatix uninstall [--dry-run] [--delete-data]` | The same for the Rust program, and for what a Python version that is gone left behind (not released yet) |
| `cymatix marks draw\|check\|right\|wrong\|unsure\|undo\|status` | Say which answers were right, for `[know] self_calibrate` and `require_marks` (Rust program, not released yet) |
| `cymatix trace on\|off\|full\|status` | Turn the packet trace on or off (Rust program, not released yet) |
| `cymatix report [PACKET_ID] [--full]` | Write one file to attach to a bug report; nothing is sent (Rust program, not released yet) |
| `cymatix plugins list` | The add-ons found, with source, signature check and status (0.12.0) |
| `cymatix serve` | Deferred. Prints a pointer at `cymatix-server` and exits **4** |

`cymatix document` and `cymatix gene` resolve to the same module, so
`cymatix document get abc123 --json` and `cymatix gene get abc123 --json` are
byte-identical in behavior.

### Which one to reach for

| You want to… | Command |
|---|---|
| Understand what a term means in this codebase | `cymatix query` |
| Check whether what you know is still fresh, before editing | `cymatix packet --task-type edit` |
| Know what to reread before a destructive operation | `cymatix refresh-targets` |
| Inspect one specific document | `cymatix document get` / `cymatix document preview` |
| Check that the store is healthy | `cymatix status`, `cymatix diag corpus` |
| See what config actually loaded | `cymatix config show` |
| Check an engine change 1:1 against the live build | `cymatix compare` |

## Flags that matter

**`cymatix query "<text>" [--k N] [--json] [--tier focused] [--learn]`**

- `--k N` — cap on returned documents. Omitted, it honors
  `[budget] max_docs_per_turn` (legacy `max_genes_per_turn`, default 12).
- `--tier focused` — walk-tier hint, mapping to the internal
  `decoder_mode = "condensed"`. **`focused` is the only accepted value today**;
  the full `broad` / `focused` / `tight` vocabulary lands in v1.1, and anything
  else is rejected by argparse with exit 2.
- `--learn` — replicate the query back into the store. **Off by default**, so
  repeated CLI calls never silently mutate state.

**`cymatix packet "<text>" [--task-type T] [--max-docs N] [--include-raw] [--json]`**

- `--task-type` ∈ `{plan, explain, review, edit, debug, ops, quote}`, default
  `explain`. Higher-risk types apply stricter freshness and
  coordinate-confidence gates — the same query can come back `verified` under
  `explain` and `needs_refresh` under `edit`.
- `--max-docs N` *(legacy `--max-genes`)* — retrieval top-K, default **8**.
  Both spellings share one argparse destination, so passing both is plain
  last-wins; the config-surface "legacy wins" collision rule does not apply
  here.
- `--include-raw` — full document content per item instead of the compressed
  thumbnail. Use it when the packet is the only context source and the
  downstream model needs real bytes.

**`cymatix refresh-targets "<text>" [--task-type T] [--max-docs N] [--json]`** —
same flags, but `--task-type` defaults to `edit` (the usual caller).

**`cymatix document preview <id> [--chars N] [--json]`** — `--chars` sets the
preview budget, default 240.

**`cymatix neighbors "<text>" [--k N] [--json]`** — `--k` defaults to 10.
From 0.14.0 it always returns `count: 0` with **no error**: it was a SEMA
vector search, and SEMA was removed
([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)). The
command and its `--json` shape stay so scripts keep working.

**`cymatix ingest <path>`**

| Flag | Effect |
|---|---|
| `--recursive` / `-r` | Walk subdirectories. Without it, top-level files only |
| `--ext .EXT` | Add an extension. Repeatable. Default set: `.txt .md .rst .py .ts .js .json .toml .yml .yaml` |
| `--exclude-dir NAME` | Skip a directory name during a recursive walk. Repeatable; adds to the default set |
| `--no-default-excludes` | Walk vendored and generated trees too (`.venv`, `node_modules`, `.git`, `__pycache__`, `dist`, `build`, …). Off by default — ingesting a virtualenv poisons the store with third-party source |
| `--okf` | Treat the path as an OKF v0.1 knowledge bundle directory. Walks every non-reserved `.md` file itself; `--recursive` / `--ext` do not apply |
| `--bundle-id ID` | Override the OKF bundle id (default: the directory name). `--okf` only |
| `--deterministic` | Accepted and ignored from 0.14.0: ingest writes no float embeddings at all since SEMA was removed (#593). On 0.13.3 and earlier it skipped SEMA encodes. `--okf` only |
| `--workers N` | Tag N files at once in worker processes; writes stay in one process in file order, so the store is the same as a serial ingest. Without the flag: `[ingestion] ingest_workers`, `0` (size to the machine) from 0.13.2. `1` = serial. Single files stay in-process |
| `--no-defer-indexes` | Keep secondary indexes live. By default (0.13.2) a parallel run of 50 or more files drops them and rebuilds them once at the end |
| `--no-sidecars` | Skip building `<db>.tagidx` + `<db>.tantivy` after ingest. Built by default from 0.13.2 when `cymatix_native` is installed; a fresh `.tantivy` moves query-time BM25 from FTS5 to Tantivy |

Single-file inputs are extension-filtered too — `cymatix ingest binary.exe`
errors rather than silently ingesting garbage. `--json` prints a
machine-readable summary.

## Lanes, MCP over HTTP, compare, trace export, and plugins

**`cymatix mcp install --host H [--lane L] [--scope workspace|user] [--with-skill] [--dry-run]`**

- `--host` ∈ `{claude-code, claude-desktop, codex, gemini-cli, antigravity,
  cursor, vscode, windsurf, qwen-code, kimi-code, t3-code, grok-build, pi,
  opencode, roo-code, cline}`. The primary
  lane is written as the canonical `cymatix-context` entry; any other lane as
  `cymatix-context-<lane>` beside it, so one host can reach several lanes.
- Only the entry's `CYMATIX_MCP_URL` and host tags are rewritten; its command,
  args and any env keys you added are kept. The file is backed up and
  replaced atomically. Codex and Grok Build get TOML, the rest JSON.
  `--dry-run` prints the entry without writing.
- `--with-skill` also installs the shared `SKILL.md`. It is refused, with
  nothing written, for `vscode`, `windsurf`, `qwen-code` and `kimi-code`,
  which have no skill path here.
- `--server-command` / `--server-arg` (repeatable) override the launch
  command; the desktop app passes its bundled engine here.

**`cymatix mcp remove (--host H | --all) [--lane L] [--scope workspace|user] [--workspace PATH] [--dry-run]`** (0.15.0)

- Removes every `cymatix-context` and `cymatix-context-<lane>` entry, in the
  user config and in the project (`--workspace`, default the current folder).
  `--lane` and `--scope` narrow that. Other projects are not touched.
- Same safety as `install`: a backup, an atomic replace, and unreadable files
  left alone. Comments in TOML configs survive. An entry with our name that
  does not start Cymatix is kept.
- Skill files and plugin folders stay, since several hosts can share them.
  `cymatix uninstall` removes them.
- Exit **0** removed or nothing found, **1** a file could not be edited.

**`cymatix uninstall [--dry-run] [--yes] [--delete-data] [--workspace PATH]... [--json]`** (0.15.0)

- Lists processes, MCP entries, skills, shortcuts, the login service, add-ons,
  the account token, telemetry and launcher state, asks once, removes them,
  then checks again.
- Knowledge stores, packet traces, vault exports, `cymatix.toml` and anything
  not recognised are kept. `--delete-data` adds the stores this config and the
  launcher name, their traces and the default vault exports, and asks you to
  type `delete`. It is refused when `cymatix.toml` can't be read.
- What another install on the machine also uses is kept, and the output says why.
- It prints the command that removes the package; it does not run it.
- Exit **0** done, **1** something is left or you declined, **2** no terminal
  to ask on and no `--yes`. Details:
  [`docs/SETUP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/SETUP.md#uninstall--cleanup).

**`cymatix mcp serve --http [--port N] [--lane NAME] [--profile lean|full|remote-read] [--host 127.0.0.1]`** (0.12.0)

- Serves the MCP tools over stateless streamable HTTP at `/mcp`. Defaults:
  port `11441`, lane `stable` (the lane's port becomes the proxied Cymatix
  URL, as in `install`), profile `lean` (the same tools as stdio).
- **Loopback only.** Any `--host` other than `127.0.0.1` exits **2**, and a
  request whose `Host` or `Origin` is not loopback is rejected.
- `remote-read` exposes only `cymatix_context`, `cymatix_context_packet`,
  `cymatix_health` and the five `cymatix_document_*` read tools, and refuses
  to start if the surface cannot be pruned to exactly that set.
- Identity, the optional `CYMATIX_MCP_HTTP_TOKEN` bearer, and the session
  rules for this transport: "Streamable HTTP transport" on
  [MCP and IDE Integration](MCP-and-IDE-Integration).
- Exit **0** clean stop, **2** unknown lane, non-loopback host or missing
  `--http`.

**`cymatix compare --lanes A,B --queries FILE [--max-docs N] [--out PATH] [--token T]`**

- Sends each query to both lanes' `/context/packet` with `ignore_delivered`,
  and writes a receipt (default `compare-<a>-vs-<b>-<timestamp>.json`) with
  per-query delivered ids, `identical` / `same_set` / `top1_same` /
  `jaccard`, the know/miss verdict of each side, and each lane's
  `/admin/config-dump`. Queries are matched by text, never by position.
- `--queries` reads `.txt` (one per line, `#` comments), `.jsonl` or `.json`
  (strings, or objects with `question` / `query`). `--max-docs` defaults to
  8. `--token` defaults to `$CYMATIX_ADMIN_TOKEN`.
- Tie-breaks can depend on Python's hash seed: start both lanes with the same
  `PYTHONHASHSEED` before reading a small diff as a change. Lane setup:
  [Configuration](Configuration).

**`cymatix trace export --in SRC --out DIR`**

- `SRC` is a trace directory or a `packets*.jsonl` file. The export refuses
  `full`-level records, re-keys every hash and every content- or path-derived
  id under a fresh per-export key (document ids are content hashes, so they
  are never exported in the clear), drops raw text and the chain hash, aborts
  on a secret-scan hit, and writes a per-field keep / rekey / drop manifest.
- The output is JSONL; a Parquet copy is written beside it only when
  `pyarrow` is installed (the `trace-export` extra,
  `pip install "cymatix-context[trace-export]"`). Exit **1** when the export
  is refused or the input is missing.

**`cymatix marks draw|check|right|wrong|unsure|undo|status`** (Rust program, not released yet)

- `draw [-n 10]` shows questions from the log, drawn at random, with the documents
  their answers hold. `right QUESTION DOCUMENT...` names the documents that hold the
  answer, `wrong QUESTION` says that none does, `unsure QUESTION` counts as wrong,
  and `undo QUESTION` takes a mark back.
- `check [-n 10]` shows answers that the store called known by its own estimate. Too many
  wrong ones silence that. It searches up to 500 questions again, so it can take a while.
- It asks the running server, with the admin token of the settings when that server is on this
  computer. Flags: `--url URL`, `--json`. What the marks do:
  [Configuration](Configuration), `[know] self_calibrate` and `require_marks`.

**`cymatix trace on|off|full|status`** (Rust program, not released yet)

- `on` records ids, keyed hashes, ranks and times, never a question or a text.
  That is the default. `full` records questions and texts of documents as well,
  in a file on this computer. `off` records nothing.
- It changes `[trace]` in `cymatix.toml` and leaves the rest of the file as it
  is, comments included. The file from before stays beside it as
  `cymatix.toml.bak-<time>`. A file that cannot be read is not changed.
- A running Rust server with the same settings file follows at once. A Python
  server has to be restarted, and the command says so. A `CYMATIX_TRACE_*`
  variable goes before the file; that is said too.
- Flags: `--config FILE`, `--url URL` of the server, `--no-network`; `status`
  also takes `--json`. A server on another computer is asked only when `--url`
  names it. That goes for `report` too.

**`cymatix report [PACKET_ID] [--full] [--out FILE]`** (Rust program, not released yet)

- Writes one JSON file for a GitHub issue and says what is in it and where it
  is. Nothing is sent anywhere, and no file is written over.
- **The usual report is safe to share.** It has versions, the system, settings,
  the size and state of the store, the running server's state, known problems
  found in the logs, and the last 20 trace records (or those of `PACKET_ID`, the
  `packet_id` of an answer). It has no question, no text of a document or an
  answer, no path, address or key, and no name of a person, computer, party or
  agent. Documents, sessions and questions are called `document-1` and so on,
  the same thing always the same. Of a setting that is a free text it says only
  whether it was changed.
- **`--full` is private.** It is for finding out why an answer was wrong: the
  question, the documents with the score each search gave them, what was
  delivered, why the others were left out, the know/miss verdict, all settings
  and the ends of the logs. Keys and passwords are looked for and taken out, but
  one that does not look like one can stay in a text, so read the file before
  you give it to somebody. There is no setting that makes it the default.
- With `--full`: `--expected TEXT` marks the documents that hold the right
  answer, `--answer FILE` adds the answer the model gave, and `--question TEXT`
  gives the question, which a trace has only at level `full`. The question is
  asked again without writing anything to the store.
- It reads the traces of the Python server as well. Other flags: `--config FILE`,
  `--log FILE` for a log the launcher did not write, `--url URL`,
  `--no-network`.

**`cymatix plugins list`** (0.12.0)

- One row per add-on found in the `cymatix.plugins` entry-point group and the
  plugin directory: name, version, source (`entry_point` or `directory`),
  whether its signature verified, and status (`loaded`, `skipped` or
  `disabled`, with the reason). Exit **0**.
- A plugin can add its own subcommands. They run as `cymatix <command> ...`
  but are not listed in `cymatix --help`. Configuration: `[plugins]` on
  [Configuration](Configuration).

## The `--json` agent workflow

The four retrieval commands compose into a walk an agent can drive entirely
through subprocess calls:

```bash
# 1. What do we know?
cymatix query "how does the freshness gate demote stale docs?" --json

# 2. About to edit — is what we know still true?
cymatix packet "edit the freshness gate" --task-type edit --json

# 3. Drill into a specific document the packet named
cymatix document get c084a6dc1f2b --json

# 4. Before acting: what must be reread first?
cymatix refresh-targets "edit the freshness gate" --json
```

The shapes:

| Command | `--json` shape |
|---|---|
| `query` | `verdict` (`know` / `miss` / `unknown`), `expressed_context`, `evidence` (document ids), `estimated_tokens`, `decision_reason`, `next_action`, plus the `know` **or** `miss` block |
| `packet` | The full `ContextPacket` — `task_type`, `query`, `verified[]`, `stale_risk[]`, `companions[]`, `contradictions[]`, `refresh_targets[]`, `coordinate_confidence`, `file_coverage`, `know` / `miss`, `delivery`, `notes`. Same model as `POST /context/packet`, but printed as-is: the unused one of `know` / `miss` is present as `null`, and there is no `packet_id`, `response_mode` or `plr_confidence` |
| `refresh-targets` | `{ refresh_targets: [...], count: int }`. The rows are the same `RefreshTarget` objects `POST /context/refresh-plan` returns; the HTTP envelope is `{ query, task_type, refresh_targets, response_mode }` |
| `document get` | The full document model |
| `document preview` | `{ gene_id, preview, truncated, total_chars, path }` |
| `neighbors` | `{ query, k, neighbors: [], count: 0 }` from 0.14.0 (SEMA removed, #593). Same shape as `GET /debug/neighbors` |

Two things to branch on, in order:

1. **`verdict` / the `miss` block.** `do_not_answer_from_genome: true` is
   load-bearing: do not answer from the store. `false` (after 0.15.0) means that
   nothing rated the match or its source is gone: answer only what the text
   states. `next_action` is the pre-composed hint: `answer_from_evidence` on a
   know, `answer_if_stated_…` on such a miss, else the escalate or refresh plan.
2. **`decision_reason`.** One string explaining *why* the verdict landed where
   it did, so a failing run is diagnosable without re-reading the bytes.

*The JSON keeps legacy field names on the wire by default — `gene_id` in the
preview and neighbor shapes above is verbatim, not a typo. Since 0.10.0 the
opt-in, experimental `[budget] wire_format = "canonical"` renames those fields
(`gene_id` → `document_id`, …) in every `--json` output; the legacy names stay
the default. See [Configuration](Configuration) and [Lexicon](Lexicon).*

## `cymatix status`

Three checks, then a single next-action line:

```
Genome: up (genomes/main/genome.db)
  gene_count: 18547
Config: valid (cymatix.toml)
Server: up (http://127.0.0.1:11437)

Next action: ...
```

- **Store** — opens the `.db` read-only (URI mode, so it never takes a lock)
  and counts rows. A missing file reports `file_not_found` with the fix
  (`cymatix ingest <path>`); a non-Cymatix file reports
  `not_a_cymatix_genome`.
- **Config** — confirms `cymatix.toml` loads, and echoes the resolved store
  path and server port. This is the fastest way to check that a
  `CYMATIX_STORE_PATH` override actually took.
- **Server** — an optional HTTP / launcher probe. `--no-network` skips it; a
  `down` server is not a failure for the CLI workflow.

Flags: `--json`, `--no-network`, `--config PATH`. Exit **0** healthy,
**3** if the store or config check failed.

The rendered labels above (`Genome:`, `gene_count:`) are the literal strings the
command prints today — the CLI's own text output has not been through the
lexicon pass. Read them as "knowledge store" and "document count".

## `cymatix diag corpus`

```
total_genes: 18547
total_codons: 91234
compression_ratio: 5.0
tier_distribution:
  open: 14200
  euchromatin: 3100
  heterochromatin: 1247
staleness:
  ...
```

- `total_genes` / `total_codons` — documents and fragments.
- `tier_distribution` — the lifecycle mix. `open` is full content, `euchromatin`
  is summarized, `heterochromatin` is cold (content preserved but demoted by
  the density gate, and not retrieved by default; the opt-in cold tier that
  searched it was removed in 0.14.0).
- `compression_ratio` — raw characters over compressed characters across the
  whole store.
- `staleness` — best-effort, from the store's health summary. Prints
  `(unavailable)` when the summary cannot be computed rather than failing.

**Fixed after the 0.9.1 tag ([#419](https://github.com/mbachaud/Cymatix-Context/pull/419)):** the tier counts were previously reported as zero. The CLI's
stats projection read `chromatin_open` / `chromatin_euchromatin` /
`chromatin_heterochromatin`, but `/stats` emits `open` / `euchromatin` /
`heterochromatin`. The projection now accepts both, so `cymatix diag corpus`
and `cymatix status` show the real distribution. If you have an old script
asserting zeros here, it will start seeing real numbers.

Exit **0** success, **1** if the stats call failed.

## No daemon — what that costs

- Each invocation pays its own process start-up and store open. For a handful
  of calls that is the right trade; for a tight query loop, run
  `cymatix-server` and hit [HTTP API](HTTP-API) instead.
- `[hardware] lazy_encoders = true` (the default) keeps the cost down by
  deferring heavy encoder construction to first use. The SEMA, SPLADE and
  dense encoders were removed in 0.14.0, so the default retrieval path
  constructs no encoder at all.
- `cymatix --help` deliberately does not import the retrieval stack:
  subcommand modules import their dependencies lazily inside `run()`.
- Daemon mode (`cymatix serve`) is deferred with no design doc. It exits **4**
  and points at `cymatix-server`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Operation failed |
| 2 | Bad CLI arguments (argparse default) |
| 3 | Status check failed (`cymatix status` only) |
| 4 | Subcommand deferred / not implemented |

## Environment

- `CYMATIX_CONFIG` — path to `cymatix.toml`. Default `./cymatix.toml`.
- `CYMATIX_STORE_PATH` *(legacy `CYMATIX_GENOME_PATH`, which wins on conflict)*
  — overrides the store path. Use `:memory:` for tests and ephemeral runs.
- `CYMATIX_ADMIN_TOKEN` — the bearer `cymatix compare` sends (its `--token`
  default), for lanes with `[server] admin_token` set.
- `CYMATIX_MCP_HTTP_TOKEN` — when set, `cymatix mcp serve --http` requires
  `Authorization: Bearer <token>` on every request.
- `CYMATIX_ALLOW_UNSIGNED_PLUGINS=1` — load unsigned directory plugins.

Full env table: [Configuration](Configuration).

## When `cymatix` is not on PATH

The console scripts (`cymatix`, `cymatix-server`, `cymatix-status`,
`cymatix-vault`, `cymatix-launcher`) are generated at install time and hardcode
the absolute interpreter path. Two recoveries:

```bash
# The script resolves to a deleted editable-install path (you moved the source tree)
pip install --force-reinstall --no-deps cymatix-context

# Or bypass the console script entirely — this always works
python -m cymatix_context.cli --help
```

## Go deeper

- [`docs/clients/cli.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/cli.md) — the operator reference: per-command detail, install recovery, the full exit-code contract
- [`docs/config-reference.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/config-reference.md) — every setting the CLI reads
- [`docs/operator-runbooks.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/operator-runbooks.md) — backfill and calibration procedures with timings
- Next: [Getting Started](Getting-Started) · [HTTP API](HTTP-API) · [MCP and IDE Integration](MCP-and-IDE-Integration) · [Troubleshooting](Troubleshooting)
