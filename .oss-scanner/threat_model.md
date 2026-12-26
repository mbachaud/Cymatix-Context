# Threat model

Read by Anthropic's OSS Scanner before it audits this repository. Maintainers:
edit freely; the scanner reads this file from the default branch.

## What this project does and where untrusted input enters

Cymatix Context is a local-first retrieval layer for LLM agents, one program
written in Rust (`rust/`). It reads documents into a SQLite knowledge store
(`rust/cymatix-core`) and gives compressed context back over an HTTP server
(`rust/cymatix-server`, `127.0.0.1:11437` by default), an OpenAI-compatible proxy
(`POST /v1/chat/completions`), MCP over stdio or loopback HTTP
(`rust/cymatix-server/src/mcp`) and the `cymatix` command (`rust/cymatix`). The
launcher (`rust/cymatix/src/launcher`, `127.0.0.1:11438`) starts and stops
servers and shows a dashboard.

Treat as untrusted:

- **Document content and metadata** from any ingest path: `POST /ingest`,
  `cymatix ingest` on a directory, synced folders (`[sync]`), chat messages saved
  by the proxy, and file paths and names found inside those sources.
- **Query text and JSON bodies** on every HTTP route and MCP tool, including
  the FTS5 query built from them.
- **Requests that reach the loopback server from a browser** (a hostile web
  page posting to `127.0.0.1:11437` or `:11438`, DNS rebinding). The default
  config has no auth (`[server] admin_token = ""`), so this is a real path.
- **Upstream LLM responses** relayed by the proxy.
- **Downloads**: a release that `cymatix update` fetches, the plugin catalog and
  plugin bundles. Both have to be signed (Ed25519).
- **Answers of plugins** (`docs/plugins.md`), as far as they are shown or stored.

Trusted: the operator's `cymatix.toml`, environment variables, plugins the
operator installed and that are signed, and the store file itself as written by
this code. Other users on the same host are not a security boundary unless
`admin_token` is set.

## Components that matter most / least

Most important:

- `rust/cymatix-server/src`: `access.rs`, `protect.rs`, `caller.rs`, `routes/`,
  `proxy.rs`, `mcp/`.
- Ingest and parsing in `rust/cymatix-core/src`: `ingest.rs`, `chunk.rs`,
  `chunk_code.rs`, `tagger/`, `sync.rs`, and anything that turns names from
  documents into paths (`paths.rs`, `files.rs`).
- SQL and full-text queries: `tiers.rs`, `retrieve.rs`, `store.rs`, `upsert.rs`.
- Who may see what: `ownership.rs`, `principal.rs`, `scope.rs`, `policy.rs`.
- `rust/cymatix/src/lifecycle` (update, uninstall) and `rust/cymatix-plugins`
  (signatures, unpacking bundles).
- `rust/cymatix/src/launcher`: its web pages and what they can start.

Lower priority but in scope: `desktop/`, `scripts/install.sh`,
`scripts/install.ps1`, `rust/rerank-daemon`.

Out of scope: `benchmarks/`, the other `scripts/`, `archive/`, `docs/`, `wiki/`,
`deploy/`, `tests/`, and third-party dependencies unless this project uses them
unsafely.

## How to exercise it

- `cd rust && cargo test`, then
  `CYMATIX_RS=$PWD/target/debug/cymatix python -m pytest ../tests -q`. No model and
  no network needed.
- `cymatix ingest <dir> --recursive`, `cymatix query "<text>"`.
- `cymatix serve` for HTTP, `cymatix launcher` for the dashboard,
  `cymatix mcp serve` for MCP.
- The store defaults to `genomes/main/genome.db`; deleting it starts fresh.

## How you rate severity

- **Critical**: code execution, or arbitrary file write, triggered by ingested
  content or by an HTTP/MCP request (including one sent cross-origin from a
  browser to the loopback server).
- **High**: arbitrary file read or path traversal outside configured roots;
  reading or exfiltrating store contents cross-origin from a browser; bypass
  of `admin_token` when it is set; SQL injection.
- **Medium**: denial of service from a single crafted document or request
  (unbounded CPU, memory or disk, crash loops, store corruption); secrets
  leaking into logs, traces or a problem report.
- **Low**: issues that need a same-host local user while no `admin_token` is
  set, or that need a malicious `cymatix.toml`.

## Anything to leave alone

- Prompt injection in ingested documents being passed through to the LLM is
  expected behaviour (the product delivers document text to agents), not a
  vulnerability, unless it makes Cymatix itself take an action.
- The unauthenticated admin routes under the default loopback bind are
  documented; report them only with a concrete cross-origin or remote path.
