# MCP and IDE Integration

- Three ways an editor or agent host reaches Cymatix: the **MCP shim**
  (Claude Code, Codex, Gemini CLI, Antigravity — any MCP host), the
  **OpenAI-compatible proxy**
  (Continue, or any client that honors `OPENAI_BASE_URL`), and raw
  [HTTP API](HTTP-API).
- **The MCP adapter is a thin shim, not a second engine.** It speaks stdio
  JSON-RPC to the host and proxies every tool call over HTTP to a running
  `cymatix-server`. It does no retrieval of its own — so the backend must be
  up, and everything on [Configuration](Configuration) applies unchanged.
  Since 0.12.0 the same tools can also be served over loopback streamable
  HTTP (`cymatix mcp serve --http`) for clients that cannot spawn a stdio
  process; stdio stays the default. See
  [Streamable HTTP transport](#streamable-http-transport-0120).
- The default tool surface is deliberately **lean**. Every registered tool's
  name, description, and JSON schema is injected into the host's context on
  *every* turn, so the default profile is eleven core tools, hiding the admin,
  diagnostic, and legacy surface behind `CYMATIX_MCP_FULL=1`.
- **Canonical `cymatix_document_*` names are the ones to call.** The legacy
  biology-named tools still work under the full surface, with a deprecation
  nudge in their docstrings. Nothing was removed. (The canonical names come
  from the Tier-2 lexicon pass, [#419](https://github.com/mbachaud/Cymatix-Context/pull/419), which follows the 0.9.1 tag — on a
  0.9.1 wheel call the legacy names.)
- **The consuming agent must carry the prompt fragment.** Without it, capable
  models paint over `do_not_answer_from_genome: true` and answer from their
  training prior anyway. See [Agent Contract](Agent-Contract).

## Setup

Install the extra, run the backend, then register the shim:

```bash
pip install "cymatix-context[mcp]"
cymatix-server                      # binds 127.0.0.1:11437
```

For Claude Code, Claude Desktop, Codex, Gemini CLI, Antigravity, Cursor,
VS Code, Windsurf, Qwen Code, Kimi Code, T3 Code, Grok Build, Pi, OpenCode,
Roo Code, and Cline, the CLI can write the MCP entry (and optionally install
the canonical `SKILL.md`) for you:

```bash
cymatix mcp install --host claude-code --with-skill       # or claude-desktop, codex, gemini-cli, antigravity, cursor, t3-code, grok-build, pi, opencode, roo-code, cline
cymatix mcp install --host vscode                         # or windsurf, qwen-code, kimi-code (MCP entry only, no skill path)
cymatix mcp install --host grok-build --dry-run           # print the TOML/JSON entry, write nothing
cymatix mcp install-skill --host antigravity              # install SKILL.md only
cymatix mcp install-plugin --host antigravity             # install self-contained Antigravity plugin bundle
```

For Perplexity Desktop (UI-managed connectors), paste
`deploy/perplexity/connector.json` into **Connectors → Add Connector →
Advanced** or connect over Streamable HTTP (`cymatix mcp serve --http`). See
[`docs/clients/additional-hosts.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/additional-hosts.md).

It writes the `cymatix-context` entry (with `CYMATIX_MCP_HOST` and
`CYMATIX_AGENT_KIND` set to the host) after backing the target file up; on an
existing entry it keeps your command, args, and `env` keys and rewrites only
`CYMATIX_MCP_URL` and the host tags. By hand:

```json
{
  "mcpServers": {
    "cymatix-context": {
      "command": "python",
      "args": ["-m", "cymatix_context.mcp_server"],
      "cwd": "/absolute/path/to/your/project",
      "env": {
        "CYMATIX_MCP_URL": "http://127.0.0.1:11437"
      }
    }
  }
}
```

- Claude Code reads this from a project-level `.mcp.json` or the user-level
  `~/.claude.json`, and supports the repo's `.claude-plugin/plugin.json`
  bundle. Claude Desktop reads `claude_desktop_config.json` or installs the
  one-click `.mcpb` bundle (`python scripts/build_mcpb.py`). Gemini CLI
  (`.gemini/settings.json` or `gemini-extension.json`) and Antigravity
  (`~/.gemini/config/mcp_config.json` or `~/.gemini/config/plugins/cymatix-context/`)
  take the same `mcpServers` entry; Codex takes the equivalent
  `[mcp_servers.cymatix-context]` table in `.codex/config.toml` (which
  `cymatix mcp install --host codex` writes directly) and ships
  `.codex-plugin/plugin.json` for Codex / ChatGPT Desktop. The native shapes
  and per-host `CYMATIX_MCP_HOST` values are in the guides under
  [`docs/clients/`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/cymatix-context.md).
  Direct MCP needs neither the model proxy nor the tray; a healthy headless
  server is sufficient.
- **Lanes.** If you run extra servers under `[[lanes]]` (0.11.0),
  `cymatix mcp lanes` lists each lane's port and entry name, and
  `cymatix mcp install --host ... --lane NAME` adds a `cymatix-context-<lane>`
  entry beside the primary one, so one host can reach several stores.
- The server self-identifies as `cymatix` and its tools are named
  `cymatix_*`. Hosts prefix them with the entry name, so Claude Code shows
  `mcp__cymatix-context__cymatix_health`.
- On Windows, wrap the stdio launcher as `cmd /c python ...` when `python` is
  not directly resolvable in the host's spawn environment.

## Streamable HTTP transport (0.12.0)

```bash
cymatix mcp serve --http                         # 127.0.0.1:11441, lane stable, profile lean
cymatix mcp serve --http --profile remote-read   # read tools only
```

- Stateless streamable HTTP at `/mcp`, added in
  [#543](https://github.com/mbachaud/Cymatix-Context/pull/543). Flags:
  `--port` (default `11441`), `--lane` (default `stable`; that lane's port
  becomes the proxied Cymatix URL), `--profile lean|full|remote-read`
  (default `lean`, the same tools as stdio). Like stdio, it proxies to a
  running `cymatix-server`.
- **Loopback only.** `--host` other than `127.0.0.1` exits 2. DNS-rebinding
  refusal: a request whose `Host` or `Origin` is not loopback is rejected.
- **`remote-read`** exposes only the eight retrieval and document-read tools
  (`cymatix_context`, `cymatix_context_packet`, `cymatix_health` and the five
  `cymatix_document_*` tools), with no ingest or session tools. It fails
  closed: the server refuses to start if the surface cannot be pruned to
  exactly that set.
- **Identity per request.** `X-Cymatix-Agent`, `X-Cymatix-User` and
  `X-Cymatix-Party` override `CYMATIX_AGENT`, `CYMATIX_USER` and
  `CYMATIX_PARTY_ID` for that request only. Values are trimmed, empty means
  unset, and a value that does not match `^[A-Za-z0-9._:@-]{1,64}$` is
  ignored. Stdio ignores these headers.
- **The headers are labels, not authentication.** To require a credential,
  set `CYMATIX_MCP_HTTP_TOKEN` when serving; a request without
  `Authorization: Bearer <token>` then gets 401.
- **Non-loopback binds are opt-in.** They need
  `CYMATIX_MCP_ALLOW_NON_LOOPBACK=1` and either `CYMATIX_MCP_HTTP_TOKEN` or
  `CYMATIX_MCP_FORWARD_AUTH=1`. Forward-auth passes each caller's bearer to
  the upstream cymatix server, which validates it, so the MCP layer accepts
  any non-empty bearer. For that reason a non-loopback forward-auth listener
  with no local token probes the upstream at startup and refuses to start
  unless an unauthenticated `GET /stats` gets 401 or 403 (#618).
- **No shared working set.** Over HTTP a caller's `session_id` is ignored and
  session delivery elision is off (`ignore_delivered`), so remote clients
  never share or touch another session's delivered set.
- Retrieval-inert: the transport changes how tools are reached, not what
  they return.

## The tool surface

**Core set — what ships by default (eleven tools).**

| Tool | Does | Backed by |
|---|---|---|
| `cymatix_document_query` | Build a compressed context window for a query | `POST /context` |
| `cymatix_context` | The same operation under its original name | `POST /context` |
| `cymatix_context_packet` | Agent-safe bundle: `verified` / `stale_risk` items plus the reread plan and a `know` / `miss` block | `POST /context/packet` |
| `cymatix_document_get` | Fetch one document by id; another party's document is not found | `GET /genes/{id}` |
| `cymatix_document_preview` | Which documents *would* be selected — retrieval through candidate selection, no compression. Takes `max_docs` | `GET /debug/preview` |
| `cymatix_document_fingerprint` | Scores and pointers, no content. Takes `max_results`, `profile` | `POST /fingerprint` |
| `cymatix_document_neighbors` | Kept for compatibility: returns no neighbors from 0.14.0 (it was a SEMA vector search; SEMA was removed, #593). Takes `k` (default 10) | `GET /debug/neighbors` |
| `cymatix_ingest` | Contribute content to the knowledge store | `POST /ingest` |
| `cymatix_health` | Readiness probe — compressor, document count, upstream | `GET /health` |
| `cymatix_sessions_list` | Sibling-agent awareness: who else is registered | `GET /sessions` |
| `cymatix_announce` | Self-report the agent's `model_id` (and optionally override the detected IDE) for the dashboard badge. Call once, after `cymatix_health` | `POST /sessions/{participant}/announce` |

`cymatix_document_query` defaults its `session_id` to the MCP subprocess's own
session, so repeated calls within one host session elide already-delivered
documents automatically. (Over the HTTP transport, elision is off.)

`cymatix_document_query`, `cymatix_context` and `cymatix_context_packet` take
an optional `retrieval_profile` (experimental): the name of a server-side
`[retrieval_profiles.<name>]` bundle to run that one search with, for example
to retry a miss under another profile. Omit it (or pass `"default"`) for the
shipped defaults; an unknown name returns an error listing the allowed names.
Deliveries under a named profile are elided only against that profile's own
earlier deliveries, so a retry is not hidden. See [Configuration](Configuration).

**Canonical and legacy names.** The five `document_*` tools are thin
pass-throughs to existing handlers — identical behavior, better names.

| Canonical (in the core set) | Legacy (full surface only) |
|---|---|
| `cymatix_document_query` | `cymatix_context` *(also in the core set)* |
| `cymatix_document_get` | `cymatix_gene_get` |
| `cymatix_document_preview` | `cymatix_splice_preview` |
| `cymatix_document_fingerprint` | `cymatix_fingerprint` |
| `cymatix_document_neighbors` | `cymatix_neighbors` |

**`CYMATIX_MCP_FULL=1` unhides everything else** — 25 tools in total. Set it
in the same `env` block. What appears:

- **Retrieval / store:** `cymatix_refresh_targets`, `cymatix_stats`,
  `cymatix_resonance`, `cymatix_consolidate`, plus the legacy names above.
- **Session registry:** `cymatix_session_recent`.
- **HITL events:** `cymatix_hitl_emit`, `cymatix_hitl_recent`.
- **Operational:** `cymatix_metrics_tokens`, `cymatix_bridge_status`,
  `cymatix_swap_db`.

Accepted truthy values: `1`, `true`, `yes`, `on`. Pruning is non-fatal — if the
adapter cannot enumerate or remove a tool it logs a warning and leaves the full
surface exposed. Correctness over token savings.

## Identity

The eight identity variables are not optional in spirit. Anything you omit
falls back to a default that erodes attribution: badges read `unknown` and the
`authored_by_*` columns fill with `mcp-<pid>` instead of your handle.

```json
"env": {
  "CYMATIX_MCP_URL":    "http://127.0.0.1:11437",
  "CYMATIX_ORG":        "your-org",
  "CYMATIX_PARTY_ID":   "your-device",
  "CYMATIX_DEVICE":     "your-device",
  "CYMATIX_USER":       "you",
  "CYMATIX_AGENT":      "laude",
  "CYMATIX_AGENT_KIND": "claude-code",
  "CYMATIX_MCP_HANDLE": "laude",
  "CYMATIX_MCP_HOST":   "claude-code"
}
```

| Variable | What it sets |
|---|---|
| `CYMATIX_MCP_URL` | Backend base URL. Default `http://127.0.0.1:11437` |
| `CYMATIX_MCP_TIMEOUT` | Per-request timeout in seconds. Default 30 |
| `CYMATIX_MCP_HANDLE` | This session's handle in the registry. Default `mcp-<pid>` |
| `CYMATIX_PARTY_ID` | Party this participant belongs to, for presence, every search tool (context, packet, refresh targets, fingerprint, preview) and ingest attribution alike. Falls back to `CYMATIX_DEVICE` (unless it holds a hardware device name such as `cpu`), then `CYMATIX_PARTY`. With none set, presence uses the hostname, and searches and ingest leave the party to the server. Trimmed and lowercased |
| `CYMATIX_MCP_HOST` | Which IDE spawned the process — becomes a capability tag. **Optional since 2026-05-06:** the adapter auto-detects the host from `VSCODE_PID` / `CURSOR_TRACE_ID`. Set it only to override the detection |
| `CYMATIX_AGENT_KIND` | The vendor/family axis (`claude-code`, `gemini-cli`, `codex`) — orthogonal to host |
| `CYMATIX_ORG` / `CYMATIX_USER` / `CYMATIX_AGENT` / `CYMATIX_PARTY_ID` | The four attribution layers stamped on ingested content. `CYMATIX_DEVICE` is the legacy name for the party layer, kept in the snippet for older servers |
| `CYMATIX_ADMIN_TOKEN` | Sent as `Authorization: Bearer <token>` on every call (0.11.0). Set it when the server has `[server] admin_token`, or `cymatix_ingest` gets a 401 |
| `CYMATIX_MCP_FULL` | Expose the full tool surface |
| `CYMATIX_MCP_HTTP_TOKEN` | Server side, HTTP transport only (0.12.0): the bearer `cymatix mcp serve --http` requires when set |

Per-host conventions:

| Host | `CYMATIX_MCP_HOST` | Typical `CYMATIX_AGENT` |
|---|---|---|
| Claude Code (CLI) | `claude-code` | `laude` |
| Claude Desktop | `claude-desktop` | `laude` |
| Antigravity (Gemini) | `antigravity` | `raude` |
| Cursor | `cursor` | `taude` |
| VS Code Continue | `vscode-continue` | `laude` or per-user |

## How a call actually travels

Two hops, always:

```
Claude Code  --stdio JSON-RPC-->  cymatix_context.mcp  --HTTP-->  cymatix-server
   (host)                          (thin adapter)                 127.0.0.1:11437
```

- **On subprocess start** the adapter registers itself as a participant:
  it reads the identity env, posts to `/sessions/register`, starts a heartbeat,
  and attaches capability tags `["mcp_tools", "host:<CYMATIX_MCP_HOST>"]`.
  **Registration failure is non-fatal** — tool calls still proxy, and a warning
  is logged to the adapter's stderr.
- **On every tool call** the adapter wraps the arguments into an HTTP request,
  attaches the four identity layers on ingest paths, and forwards the response
  back over stdio.
- **On heartbeat** it pings `/sessions/{participant}/heartbeat` on a timer.
  Stop the host process and the participant TTLs out naturally.

**Verifying the route.** Ask the agent to call `cymatix_health`, then check the
launcher dashboard (`cymatix-launcher`, at `http://127.0.0.1:11438`): the
**Parties** panel should show your `CYMATIX_PARTY_ID`, **Identities** your
`CYMATIX_USER` workspace, and **Agents** a participant matching
`CYMATIX_MCP_HANDLE` with the `host:<...>` capability tag. Without the
launcher, `curl -s http://127.0.0.1:11437/sessions` lists the same
participants.

| Symptom | Cause | Fix |
|---|---|---|
| Tool calls return network errors | `CYMATIX_MCP_URL` unreachable; backend not running | Start `cymatix-server` |
| `cymatix_ingest` returns 401 | The server has `[server] admin_token` set | Set `CYMATIX_ADMIN_TOKEN` in the `env` block |
| `cymatix_ingest` returns 409 | The store is frozen | Unfreeze it in the dashboard; see [Troubleshooting](Troubleshooting) |
| Calls work but no participant in the dashboard | Registration silently failed | Read the adapter's stderr for the `_register_with_registry` warning |
| Ingested content shows `agent=unknown` | `CYMATIX_AGENT` unset in the MCP env | Set it in the `env` block |
| Agent appears as `mcp-<pid>` | `CYMATIX_MCP_HANDLE` did not carry | Set it, or accept the per-process unique default |
| Two panels collide on one handle | Both share `CYMATIX_MCP_HANDLE` | Give each a distinct handle, or omit it |
| `cymatix_sessions_list` empty | The bridge import failed at adapter startup | Check the adapter's startup log — usually a missing dependency in the spawn environment |
| Only eleven tools visible | The lean default profile | Set `CYMATIX_MCP_FULL=1` |

## The agent-side skill

[`skills/cymatix-context/SKILL.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/skills/cymatix-context/SKILL.md)
is the contract the agent follows when calling these tools — the identity
contract and the tool-use rules, portable across all supported hosts. It is
purely instructional; it runs no code, and it is bundled inside the wheel so
`cymatix mcp install --host <host> --with-skill` or
`cymatix mcp install-skill --host <host>` works without cloning the repo:

```bash
cymatix mcp install-skill --host claude-code                # workspace .claude/skills/
cymatix mcp install-skill --host claude-code --scope user   # ~/.claude/skills/
cymatix mcp install-skill --host codex                      # ~/.agents/skills/
cymatix mcp install-skill --host antigravity                # ~/.gemini/config/skills/
cymatix mcp install-skill --host gemini-cli                 # ~/.gemini/skills/
```

## Continue IDE

```yaml
models:
  - name: Cymatix (Local)
    provider: openai
    model: gemma3:e4b
    apiBase: http://127.0.0.1:11437/v1
    apiKey: EMPTY
    roles: [chat]
    defaultCompletionOptions:
      contextLength: 128000
      maxTokens: 4096
```

**Use Chat mode, not Agent mode.** The proxy intercepts messages and injects
context; it does not route tool calls. Agent mode will appear to work and then
fail on the first tool invocation. If you want tool-shaped access from
Continue, add the `mcpServers` block above instead.

## OpenAI-compatible proxy

```bash
OPENAI_BASE_URL=http://localhost:11437/v1 your-app
```

Zero code changes. Cymatix intercepts the messages, runs the retrieval
pipeline, injects the assembled window into the system message, and forwards to
`[server] upstream`. A chat request acts as the server's own party unless the
body carries a `party_id`, so documents an MCP client filed under a different
`CYMATIX_PARTY_ID` stay out of its context. Details: [HTTP API](HTTP-API).

## Which surface to pick

| Surface | Best for | Trade-off |
|---|---|---|
| **MCP** | Claude Code, Codex, Gemini CLI, Antigravity — agents that should *decide* when to retrieve | Costs schema tokens every turn; needs the backend running |
| **HTTP proxy** | Continue, or any OpenAI-compatible app you cannot modify | Retrieval is automatic and unconditional; no tool routing |
| **CLI** | Scripts, CI, subprocess-driving agents, cold starts | No daemon at all, but pays process start-up per call. See [CLI](CLI) |

All three run the same pipeline against the same store and return the same
JSON shapes, so an integration can move between them without changing its
parser.

*Tool responses keep legacy field names on the wire by default — `gene_id` in
a `cymatix_document_get` or `cymatix_document_neighbors` result is verbatim,
not a leak from an unconverted page. The tool names and the prose moved to
software terms. Renaming the JSON contract breaks every existing consumer, so
it ships only as the experimental opt-in `[budget] wire_format = "canonical"`
(0.10.0, [#417](https://github.com/mbachaud/Cymatix-Context/issues/417)),
which switches tags, headers, and JSON fields across HTTP, CLI, and MCP; pair
it with `full_fragment(wire_format="canonical")`. See [Lexicon](Lexicon).*

## Go deeper

- [`docs/clients/cymatix-context.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/cymatix-context.md) — the shared cross-host overview, with native guides for [Codex](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/codex.md), [Gemini CLI](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/gemini-cli.md), and [Antigravity](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/antigravity.md)
- [`docs/clients/claude-code.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/claude-code.md) — the routing reference: the two hops, the full identity contract, per-host variants, request lifecycle
- [`docs/api/mcp-tools.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/api/mcp-tools.md) — per-tool input schemas
- [`skills/cymatix-context/SKILL.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/skills/cymatix-context/SKILL.md) — the agent-side identity contract and tool-use rules
- [`docs/architecture/SESSION_REGISTRY.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/architecture/SESSION_REGISTRY.md) — the server-side presence and attribution model
- [`docs/agent-sdk-fragment.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/agent-sdk-fragment.md) — the prompt fragment the consuming agent must carry
- Next: [Agent Contract](Agent-Contract) · [HTTP API](HTTP-API) · [CLI](CLI) · [Getting Started](Getting-Started)
