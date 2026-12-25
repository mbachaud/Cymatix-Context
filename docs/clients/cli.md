# Cymatix CLI — operator reference

`cymatix` is the cold-start command-line surface for the Cymatix Context
knowledge store. Every invocation is a fresh Python process: it opens the
SQLite knowledge store (read-only by default; legacy file name `genome.db`),
runs the requested operation, and exits. No daemon, no long-lived state.
Daemon mode is parked until walk-bench
numbers come in (no design doc yet); the long-lived HTTP surface is
`cymatix-server`.

## Install

```bash
pip install cymatix-context
cymatix --help
```

The legacy FastAPI launcher is still available as `cymatix-server` (or
`python -m uvicorn cymatix_context._asgi:app`).

### If `cymatix` says "no such command" or points at a deleted path

The pip console script (`cymatix`, `cymatix-server`, `cymatix-status`,
`cymatix-vault`, `cymatix-launcher`) is generated at install time and
hardcodes the absolute path of the Python interpreter and the
`cymatix_context` package. Two recovery cases:

1. **`cymatix` is on PATH but resolves to a deleted editable-install
   path** (you moved or removed the source tree). Re-install:
   ```bash
   pip install --force-reinstall --no-deps cymatix-context
   ```
   `--no-deps` keeps the long dependency chain from re-resolving;
   `--force-reinstall` rewrites the console scripts against the
   currently-active Python.

2. **`cymatix` is not on PATH at all.** The console scripts land in
   `<python-prefix>/Scripts` on Windows or `<python-prefix>/bin` on
   POSIX. Either add that directory to PATH or invoke the entry point
   directly:
   ```bash
   python -m cymatix_context.cli --help              # always works
   python -c "from cymatix_context.cli import main; main()" status
   ```

The module-direct form (`python -m cymatix_context.cli`) bypasses the
console script entirely and is the most reliable fallback when an
agent or operator is debugging a broken install.

## Title page — what the CLI does for an agent vs. an operator

| Use case | Reach for |
|---|---|
| Agent: "what does X mean in this codebase?" | `cymatix query` |
| Agent about to edit a file: "is what I know fresh?" | `cymatix packet --task-type edit` |
| Agent before a destructive op: "what should I reread first?" | `cymatix refresh-targets` |
| Agent: "show me document gene-abc123" | `cymatix document get` / `cymatix document preview` |
| Operator: "is the knowledge store healthy?" | `cymatix status`, `cymatix diag corpus` |
| Operator: "what config is actually loaded?" | `cymatix config show` |
| Operator: "add a file to the knowledge store" | `cymatix ingest` |
| Operator (legacy): "run the FastAPI proxy" | `cymatix-server` (separate entry point) |

## Agent-driven walk surface (v1.x)

The four commands below are the **agent-facing** retrieval surface —
the same operations the MCP tools `cymatix_context`, `cymatix_context_packet`,
`cymatix_refresh_targets`, `cymatix_document_get` (legacy: `cymatix_gene_get`),
and `cymatix_document_neighbors` (legacy: `cymatix_neighbors`) expose,
but reachable from the CLI without an MCP host or a running HTTP server.
An agent can drive a full retrieval-and-walk loop (query → packet → drill
into specific documents → fetch neighbors → refresh-targets before acting)
entirely through subprocess calls. All four default to JSON when `--json`
is passed; the shape is identical to the matching MCP / HTTP surfaces so
callers can swap freely.

### `cymatix query "<text>" [--k N] [--json] [--tier focused] [--learn]`

Run the retrieval pipeline once and print the result.

- `--k N` — cap on returned documents. Default: honor the static
  config (`[budget] max_genes_per_turn` in cymatix.toml).
- `--json` — emit `to_agent_json()` shape (verdict / evidence /
  expressed_context / estimated_tokens / decision_reason / next_action).
  This is the format the walk-bench harness expects.
- `--tier focused` — walk-tier hint. Maps to internal `decoder_mode=
  condensed` (fewer genes, tighter). v1 only exposes `focused` because
  it is the only spec-vocab value the internal decoder honors today.
  The full bench-spec vocabulary (`broad` / `focused` / `tight`) lands
  in v1.1 alongside the corresponding decoder modes; until then, passing
  any value other than `focused` is rejected by argparse with exit 2.
- `--learn` — persist the query back into the knowledge store (legacy:
  replicate; default off, so repeated CLI calls never silently mutate
  state).

Exit codes: `0` success, `1` pipeline error.

### `cymatix packet "<text>" [--task-type T] [--max-docs N] [--include-raw] [--json]`

Build a freshness-labeled agent-safe evidence bundle. Use this instead
of `cymatix query` when an agent is about to take a high-risk action (edit,
ops, debug) — the packet returns evidence labeled `verified` / `stale_risk`
plus an explicit `refresh_targets` reread plan, rather than raw bytes that
may be stale.

- `--task-type` ∈ `{plan, explain, review, edit, debug, ops, quote}`.
  Default `explain`. Higher-risk types apply stricter freshness +
  coordinate-confidence gates.
- `--max-docs N` (alias: `--max-genes`) — retrieval top-K (default 8).
- `--include-raw` — emit full `gene.content` per item (48k cap) instead
  of the compressor-compressed summary. Use when the packet is the only
  context source and the downstream model needs real bytes.
- `--json` — emit the full `ContextPacket` shape: `task_type`, `query`,
  `verified[]`, `stale_risk[]`, `refresh_targets[]`, `coordinate_confidence`,
  `file_coverage`, `know` / `miss`, `notes`. Identical to the
  `POST /context/packet` endpoint response.

Exit codes: `0` success, `1` builder error.

### `cymatix refresh-targets "<text>" [--task-type T] [--max-docs N] [--json]`

Return only the reread plan (no evidence items). Cheaper than a full
packet when the caller already has content cached and just wants to know
which sources are stale enough to require a reread before acting.

- `--task-type` — defaults to `edit` (the usual caller).
- `--max-docs N` (alias: `--max-genes`) — retrieval top-K (default 8).
- `--json` — `{ refresh_targets: [...], count: int }`. Identical shape
  to the `POST /context/refresh-plan` endpoint.

Exit codes: `0` success, `1` builder error.

### `cymatix document get <id> [--json]` / `cymatix document preview <id> [--chars N] [--json]`

Inspect a single document by ID. `get` returns the full `Document` model
(legacy: `Gene`; content, tags, signals, fragments, lifecycle tier,
embedding). `preview` returns a content-only char-capped snippet
(default 240 chars) for cheap relevance checks.

- `get --json` — full `Document.model_dump()`.
- `preview --chars N` — preview character budget.
- `preview --json` — `{ gene_id, preview, truncated, total_chars, path }`.

Exit codes: `0` success, `1` unknown gene_id or read failure.

`document` is the canonical subcommand name; `gene` is a fully
supported legacy alias (`cymatix gene get` / `cymatix gene preview`
still work, matching the legacy MCP tool `cymatix_gene_get`). Both
resolve to the same document model — see [`docs/ROSETTA.md`](../ROSETTA.md).

### `cymatix neighbors "<text>" [--k N] [--json]`

Kept for compatibility. It was a top-k SEMA vector search; SEMA was removed
in 0.14.0 (#593), so it always returns no neighbors (`count: 0`, exit 0).

- `--k N` — accepted (default 10).
- `--json` — `{ query, k, neighbors: [], count: 0 }`. Same shape as the
  `/debug/neighbors` HTTP endpoint and the `cymatix_neighbors` MCP tool.

Exit codes: `0` success, `1` read error.

## Operational subcommands

### `cymatix ingest <path> [--recursive] [--ext .EXT] [--workers N] [--no-defer-indexes] [--no-sidecars] [--json]`

Add a file or directory to the knowledge store. Top-level only by default; pass
`--recursive` to walk subdirectories. The default extension filter is:
`.txt .md .rst .py .ts .js .json .toml .yml .yaml`. Repeat `--ext`
to add more. Single-file inputs are also filtered by extension —
`cymatix ingest binary.exe` errors instead of silently ingesting garbage.

`--workers N` tags N files at once in worker processes (`0` sizes it to the
machine). Without the flag the count comes from `[ingestion] ingest_workers`,
which defaults to `0` from 0.13.2 (it was serial before); `1` forces the
serial path. The writes stay in one process, in file order, so the store is
identical to a one-file-at-a-time ingest. Single-file inputs always ingest
in-process. With `tagger_impl = "spacy"` each worker loads its own spaCy
pipeline (~400 MB).

On a parallel run of 50 or more files, the secondary SQLite indexes are
dropped for the run and rebuilt once at the end (`[ingestion] defer_indexes`,
default `true` from 0.13.2; `CYMATIX_DEFER_INDEXES=0` or
`--no-defer-indexes` turns it off). The rows written are the same.

After a successful ingest, when the `cymatix_native` extension is installed,
the command builds the `<db>.tagidx` and `<db>.tantivy` sidecars
(`[ingestion] build_sidecars_on_ingest`, default `true` from 0.13.2;
`CYMATIX_BUILD_SIDECARS=0` or `--no-sidecars` skips it). Without the
extension, or on a `:memory:` store, it skips them and says why. While the
`.tantivy` sidecar is fresh, query-time BM25 reads it instead of SQLite FTS5;
a later write to the store sends queries back to FTS5 until the next
`cymatix ingest`. `--json` adds a `sidecars` object (`tagidx`, `tantivy`,
`skipped`, `errors`).

Exit codes: `0` success, `1` file error or write failure.

### `cymatix status [--json] [--no-network] [--config PATH]`

Three checks: (1) knowledge store reachable and gene_count >= 0, (2) config
valid, (3) optional HTTP server / launcher probe (skipped if
`--no-network`).

Exit codes: `0` healthy, `3` knowledge store or config check failed.

### `cymatix diag corpus [--json]`

Reports corpus shape: total_genes, total_codons, tier_distribution
(open / euchromatin / heterochromatin), compression_ratio, and
best-effort staleness from the knowledge store's health summary.

Exit codes: `0` success, `1` stats call failed.

### `cymatix diag bed [--db PATH] [--identity] [--json]`

Reads the append-only `bed_provenance` log inside any bed file on disk
(default: the configured genome path) over a read-only connection —
no retrieval stack, no config load beyond resolving the path. Reports
file size, live gene / FTS counts, every recorded build / ingest /
stamp event (cymatix version, git sha + dirty flag, `ingest_c`,
gene count, notes) and the config drift between consecutive events.
`--identity` also computes the live gene-id digest (full scan; slow on
large beds). A bed that predates stamping reports `events: (none ...)`;
retro-stamp it with `scripts/stamp_bed_provenance.py --db PATH`.

Exit codes: `0` success, `1` bed missing or unreadable.

### `cymatix config show [--text] [--config PATH]`

Print the effective configuration (cymatix.toml merged with env
overrides). JSON by default; `--text` for flat `dotted.key = value`
lines with json-encoded values.

Exit codes: `0` success.

### `cymatix mcp lanes` / `cymatix mcp install --host HOST [--lane NAME] [--scope workspace|user] [--with-skill] [--dry-run]`

`lanes` lists every lane the launcher would run (primary `stable`, `bench`
when enabled, and each `[[lanes]]` entry) with its port, the MCP entry
name, and its knowledge store.

`install` points a chat host's MCP config at one lane. Hosts:
`claude-code`, `claude-desktop`, `codex`, `gemini-cli`, `antigravity`, `cursor`,
`vscode`, `windsurf`, `qwen-code`, `kimi-code`, `t3-code`, `grok-build`, `pi`,
`opencode`, `roo-code`, `cline`. The primary lane
is written as the canonical `cymatix-context` entry that `cymatix-status`
validates; other lanes go beside it as `cymatix-context-<lane>`. An existing
entry keeps its command, args and any env you added (identity fields such
as `CYMATIX_USER`); only `CYMATIX_MCP_URL` and the host tags change. The
file is backed up (`<file>.bak-<timestamp>`) and replaced atomically; a
file that is not valid JSON (TOML for Codex and Grok Build) is left untouched.
Restart the host afterwards.

`--with-skill` also installs the shared `SKILL.md`. `vscode`, `windsurf`,
`qwen-code` and `kimi-code` have no skill path here, so with them the flag is
refused and nothing is written.

### `cymatix mcp install-skill --host HOST [--scope workspace|user] [--dry-run]`

Write only the shared `SKILL.md` to the host's skill folder. An unchanged file
is left alone; a different one is backed up first.

### `cymatix mcp install-plugin --host antigravity [--lane NAME] [--scope workspace|user] [--dry-run]`

Write a self-contained Antigravity plugin folder: manifest, MCP entry and skill.
Use this or `install --host antigravity --with-skill`, not both, or Antigravity
loads the server twice.

Exit codes: `0` success, `1` target unreadable or unwritable, `2` unknown
lane or unsupported scope.

### `cymatix mcp remove (--host HOST | --all) [--lane NAME] [--scope workspace|user] [--workspace PATH] [--dry-run]`

Take Cymatix entries out of a chat host's MCP config, in both scopes unless
`--scope` is given. Each file is backed up first; comments in TOML files are
kept. Skill files and plugin folders stay.

Exit codes: `0` removed or nothing found, `1` a file could not be read or
edited, `2` not exactly one of `--host` and `--all`.

### `cymatix uninstall [--dry-run] [--yes] [--delete-data] [--workspace PATH]... [--json]`

Remove Cymatix from this machine: list, ask, remove, check again. Knowledge
stores, traces, vault exports and `cymatix.toml` are kept unless
`--delete-data` is given. See [Uninstall](../SETUP.md#uninstall--cleanup).

Exit codes: `0` done, `1` something is left, could not be checked, or you
declined, `2` no terminal to ask on and no `--yes`.

`cymatix-rs uninstall` (Rust program, not released yet) takes the same options.
It also removes what a Python version that is gone left behind, and the program
itself if the install script put it there. The data folders of plugins stay
unless `--delete-data` is given.

### `cymatix plugins list`

List the add-ons (plugins) found in the `cymatix.plugins` entry-point group
and the plugin directory. One row per plugin: name, version, source
(`entry_point` or `directory`), whether its signature verified, and status
(`loaded`, `skipped` or `disabled`, with the reason). Core works the same
with none installed. A plugin can also add its own subcommands; they run as
`cymatix <command> ...` but are not listed in `cymatix --help`. See `[plugins]` in the config
reference.

Exit codes: `0` success.

### `cymatix mcp serve --http [--port N] [--lane NAME] [--profile lean|full|remote-read] [--host 127.0.0.1]`

Serves the MCP tools over streamable HTTP (stateless, endpoint `/mcp`) for
remote clients that cannot spawn a stdio process. The server binds loopback
only: any `--host` other than `127.0.0.1` is refused. Defaults: port `11441`,
lane `stable` (the lane's port becomes the proxied Cymatix URL, as in
`install`), profile `lean` (the same tools as stdio). `remote-read` exposes
only `cymatix_context`, `cymatix_context_packet`, `cymatix_health` and the
five `cymatix_document_*` read tools; no ingest or session tools.

On this transport each request may carry `X-Cymatix-Agent`, `X-Cymatix-User`
and `X-Cymatix-Party` headers; they override the `CYMATIX_AGENT`,
`CYMATIX_USER` and `CYMATIX_PARTY_ID` environment identity for that request
only (values are trimmed, empty means unset, and a value must match
`^[A-Za-z0-9._:@-]{1,64}$` or it is ignored). Stdio ignores these headers.
The headers are self-asserted labels, not authentication: to require a
credential, set `CYMATIX_MCP_HTTP_TOKEN` when serving and clients must send
`Authorization: Bearer <token>`. Over HTTP a caller-supplied `session_id` is
ignored and delivery elision is always off, so remote clients never touch
another session's working set.

Exit codes: `0` clean stop, `2` unknown lane, non-loopback host or missing
`--http`.

### `cymatix compare --lanes A,B --queries FILE [--max-docs N] [--out PATH] [--token T]`

Runs every query against both lanes' `/context/packet` (with
`ignore_delivered`) and writes a JSON receipt:

- per query: each lane's delivered gene ids, whether they are identical, the
  same set, or share top-1, their Jaccard overlap, the ids only one lane
  returned, and each lane's know/miss;
- per lane: `/admin/config-dump`, i.e. the config the server actually
  loaded, its engine commit and its store identity;
- a summary and the sha256 of the query list.

Queries come from `.txt` (one per line, `#` comments), `.jsonl` or `.json`
(strings or objects with `question` / `query`) and are matched across lanes
by text. For an engine A/B, serve the candidate on a lane with
`genome_source = "snapshot:stable"` so both read the same data, and start
both lanes with the same `PYTHONHASHSEED`.

Exit codes: `0` receipt written, `1` a lane did not answer, `2` bad
arguments or unknown lane.

### `cymatix serve` (DEFERRED)

Prints a pointer at `cymatix-server` and exits 4. Daemon mode is
deferred; no design doc exists yet.

## Environment variables

- `CYMATIX_CONFIG` — path to `cymatix.toml`. Default: `./cymatix.toml`.
- `CYMATIX_GENOME_PATH` — overrides `[genome] path` (use `:memory:` for
  tests and ephemeral runs).
- `CYMATIX_SERVER_PORT` — overrides `[server] port`. The launcher sets it
  (with `CYMATIX_LANE`) for each lane it starts.
- `CYMATIX_ADMIN_TOKEN` — read by the MCP server; sent as a bearer token
  so ingest works against a server with `[server] admin_token` set.

## Exit code table

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Operation failed |
| 2 | Bad CLI arguments (argparse default) |
| 3 | Status check failed (`cymatix status` only) |
| 4 | Subcommand deferred / not implemented |
