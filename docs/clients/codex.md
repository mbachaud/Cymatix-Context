# Codex + `cymatix-context`

Official references: [Codex skills](https://learn.chatgpt.com/docs/build-skills)
and [Codex MCP](https://learn.chatgpt.com/docs/extend/mcp) (accessed 2026-08-27).
The [shared overview](cymatix-context.md) defines the cross-host tool and
status contract.

## Quick install (plugin or CLI)

This repository ships an OpenAI Codex / ChatGPT Desktop plugin manifest
(`.codex-plugin/plugin.json` + `deploy/codex/mcp.json`) that bundles both
`skills/cymatix-context/SKILL.md` and the canonical STDIO MCP server. You can
also write `.codex/config.toml` and install the shared skill in one command:

```bash
cymatix mcp install --host codex --with-skill
```

For the **ChatGPT Desktop app** (Settings → Plugins → MCPs → **+ Add server**),
configure either STDIO (`cymatix mcp serve` with
`CYMATIX_MCP_URL=http://127.0.0.1:11437`, `CYMATIX_MCP_HOST=codex`,
`CYMATIX_AGENT_KIND=codex`) or loopback Streamable HTTP
(`cymatix mcp serve --http`, endpoint `http://127.0.0.1:11441/mcp`).

## Install the shared skill

Copy the canonical `SKILL.md` unchanged to either supported destination:

```bash
# Workspace scope
mkdir -p .agents/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md .agents/skills/cymatix-context/SKILL.md

# User scope
mkdir -p ~/.agents/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md ~/.agents/skills/cymatix-context/SKILL.md
```

## Configure native MCP

Add this block to the workspace `.codex/config.toml` or user
`~/.codex/config.toml` Codex TOML configuration:
Before editing an existing TOML file, create a same-directory backup, for
example `cp <config-path> <config-path>.bak-<timestamp>`. The full generated
block below is suitable only for an otherwise empty/new target. For an
existing TOML file, merge or append only the canonical
`[mcp_servers.cymatix-context]` and its `.env` table, preserving every
unrelated setting and server table; preserve those entries and do not replace
the whole file.

<!-- BEGIN GENERATED MCP: codex -->
```toml
[mcp_servers.cymatix-context]
command = "cymatix"
args = ["mcp", "serve"]
enabled = true

[mcp_servers.cymatix-context.env]
CYMATIX_MCP_URL = "http://127.0.0.1:11437"
CYMATIX_ORG = "<org>"
CYMATIX_PARTY_ID = "<party-id>"
CYMATIX_DEVICE = "<party-id>"
CYMATIX_USER = "<user>"
CYMATIX_AGENT = "<agent-handle>"
CYMATIX_AGENT_KIND = "codex"
CYMATIX_MCP_HANDLE = "<agent-handle>"
CYMATIX_MCP_HOST = "codex"
```
<!-- END GENERATED MCP: codex -->

Restart Codex after MCP or skill changes. The proxy and tray are optional for
direct MCP; a healthy headless server is sufficient.

## Activate, refresh, and verify

MCP activation follows the native `enabled` field. Restart Codex, confirm the
entry and 10 lean tools, and call `cymatix_health`.

What Cymatix sees of it is on the dashboard of `cymatix launcher`:
[Status and readiness](cymatix-context.md#status-and-readiness).

## Disable or roll back

Set `enabled = false` for MCP. To disable the skill, add a native
`[[skills.config]]` override with its absolute `SKILL.md` path and
`enabled = false`; restore or set `enabled = true` to roll back. A timestamped
config backup is also a reversible rollback. With MCP disabled, use Codex's
native repository and file tools.
