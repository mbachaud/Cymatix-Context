# `cymatix-context` client integration

`cymatix-context` is one host-neutral Agent Skill plus one stdio MCP adapter.
It gives an agent a consistent way to retrieve repository context, while the
host keeps its native configuration and lifecycle. It is not a universal model
proxy: direct MCP calls work without configuring a model-proxy route.

## Five independent planes

| Plane | Responsibility | If absent or unavailable |
| --- | --- | --- |
| Agent Skill | Teaches when to retrieve, verify locally, and fall back | The model still works, but without the shared decision policy |
| MCP adapter | Exposes the `cymatix_*` tools over host stdio | Use native repository and file tools |
| Cymatix server | Performs retrieval, ingest, health, and registry operations | MCP calls fail or time out; continue with native tools |
| Optional model proxy | Injects context into OpenAI-compatible model traffic | Direct MCP behavior is unchanged |
| Optional tray/launcher | Supervises and visualizes the server | A separately started healthy server remains available |

The tray is not the backend. `GET /health` on the configured server is the
availability authority; a missing tray does not make a healthy server
unavailable, and a running tray does not make an unhealthy server healthy.

## Canonical names

| Surface | Name |
| --- | --- |
| Product, Agent Skill, MCP entry | `cymatix-context` |
| MCP protocol server/namespace | `cymatix` |
| MCP tool prefix | `cymatix_` |
| Program | `cymatix` |
| Environment prefix | `CYMATIX_` |

The one authored skill is [`skills/cymatix-context/SKILL.md`](../../skills/cymatix-context/SKILL.md).
Host guides copy that exact file to their native workspace or user discovery
directory; they do not maintain host-specific skill bodies.

## Identity contract

The adapter carries these eight independent identity variables:

| Variable | Meaning |
| --- | --- |
| `CYMATIX_ORG` | Tenant or team |
| `CYMATIX_PARTY_ID` | Device/party identity used for presence, context calls and ingest |
| `CYMATIX_DEVICE` | Legacy name for the party, read when `CYMATIX_PARTY_ID` is unset; a hardware device name here (`cpu`, `cuda`) is not used |
| `CYMATIX_USER` | Human participant |
| `CYMATIX_AGENT` | AI persona or author handle |
| `CYMATIX_AGENT_KIND` | Model/tool family |
| `CYMATIX_MCP_HANDLE` | Live session handle |
| `CYMATIX_MCP_HOST` | Host application |

The five supported profile identity rows are:

| Profile | `CYMATIX_AGENT_KIND` | `CYMATIX_MCP_HOST` |
| --- | --- | --- |
| Claude Code | `claude-code` | `claude-code` |
| Claude Desktop | `claude-desktop` | `claude-desktop` |
| Codex | `codex` | `codex` |
| Gemini CLI | `gemini` | `gemini-cli` |
| Antigravity | `gemini` | `antigravity` |

## Native plugin and extension packaging

| Vendor / App | Native bundle / manifest | One-command CLI setup |
| --- | --- | --- |
| Anthropic — Claude Code | `.claude-plugin/plugin.json` + `marketplace.json` | `cymatix mcp install --host claude-code --with-skill` |
| Anthropic — Claude Desktop | `.mcpb` from the [releases](https://github.com/mbachaud/Cymatix-Context/releases) | `cymatix mcp install --host claude-desktop --with-skill` |
| OpenAI — Codex / ChatGPT Desktop | `.codex-plugin/plugin.json` + `deploy/codex/mcp.json` | `cymatix mcp install --host codex --with-skill` |
| Google — Antigravity | `deploy/antigravity-plugin/plugin.json` | `cymatix mcp install-plugin --host antigravity` |
| Google — Gemini CLI | `gemini-extension.json` (`gemini extensions link .`) | `cymatix mcp install --host gemini-cli --with-skill` |

### Model fields

These fields are deliberately distinct:

| Field | Meaning | Effect |
| --- | --- | --- |
| `model` | Downstream model name or family hint | May affect budget and legacy small-model behavior |
| `caller_model_class` | Retrieval/render policy: `generic`, `small_moe`, or `frontier` | Selects the existing retrieval branch |
| `model_id` | Registry/dashboard label sent by `cymatix_announce` | Display and telemetry only; it does not select retrieval |

Pass `model` and `caller_model_class` explicitly to `cymatix_context` when the
caller knows them. An explicit tool argument wins over
`CYMATIX_CALLER_MODEL_CLASS`; an invalid configured default fails adapter
startup with the allowed values. Standard host snippets leave that optional
default unset, so an unidentified caller remains `generic`.

For one compatibility window, the HTTP `/context` route accepts
`downstream_model` only when canonical `model` is absent. This is an HTTP-only
alias; MCP schemas and new client guidance use `model`, and canonical `model`
wins when both are supplied.

## Lean MCP surface

The default profile exposes exactly these 10 tools:

`cymatix_context`, `cymatix_context_packet`, `cymatix_ingest`,
`cymatix_health`, `cymatix_sessions_list`, `cymatix_announce`, and the four
canonical document aliases `cymatix_document_get`, `cymatix_document_query`,
`cymatix_document_preview` and `cymatix_document_fingerprint` (full list:
[MCP and IDE integration](../../wiki/MCP-and-IDE-Integration.md)).

Administrative and debug tools are available only with `CYMATIX_MCP_FULL=1`.
If a host cached an older list, refresh or restart that host before diagnosing
a missing tool.

## Status and readiness

`cymatix status` tells whether the store, the settings and the server are fine.
The dashboard of `cymatix launcher` (<http://127.0.0.1:11438>) shows for each chat
program, without changing anything:

| Dimension | Values |
| --- | --- |
| MCP configuration | canonical, noncanonical, missing, invalid |
| MCP activation | enabled, disabled, unknown |
| MCP live | connected, disconnected, unknown |
| Skill installation / activation | present or missing; enabled, disabled, unknown |
| Readiness | configured and guided, each yes, no or unknown |

"Configured" means a canonical entry that is known to be on, and a healthy
server. "Guided" needs the shared skill too. Neither says that the program has
started the adapter: only "live" does, and it needs an active session with
exactly this handle and host. What cannot be known, such as an approval inside
the program, stays unknown and is not guessed. Never put credentials in the
address of the server.

If a Cymatix call fails, use health if it is callable, then continue with
native repository tools. Cymatix improves a task but never blocks it.

## Manual smoke test

1. Start a healthy backend without a tray or proxy:
   `cymatix serve`
2. Launch `cymatix mcp serve` through the host's native
   stdio configuration.
3. Confirm the 10 lean tools are listed and call `cymatix_health`.
4. Call `cymatix_announce` with a descriptive `model_id`.
5. Call `cymatix_context` with an explicit `caller_model_class` (and `model`
   when known), then inspect its response metadata.
6. Verify `/sessions?status=active` contains the exact configured
   `CYMATIX_MCP_HANDLE` and `CYMATIX_MCP_HOST`.

## Rollback

Disable the entry using the host-native mechanism in its guide, or restore the
timestamped same-directory backup. Re-enable only after health and the smoke
test succeed. Native fallback remains clean: leave MCP disabled and continue
with the repository's normal CLI, search, and file tools.

See the [Claude Code](claude-code.md), [Claude Desktop](claude-desktop.md),
[Codex](codex.md), [Gemini CLI](gemini-cli.md), [Antigravity](antigravity.md),
and [Additional AI Clients](additional-hosts.md) (T3 Code, Grok Build, Pi,
Perplexity Desktop, OpenCode, Roo Code, Cline) guides for native destinations,
generated snippets, activation semantics, and reversible commands.
