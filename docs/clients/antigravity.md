# Google Antigravity + `cymatix-context`

Official references: [Antigravity Agent Skills](https://antigravity.google/docs/skills),
[Antigravity MCP](https://antigravity.google/docs/mcp), and [Gemini CLI migration](https://www.antigravity.google/docs/cli/gcli-migration/)
(accessed 2026-08-27). The [shared overview](cymatix-context.md) covers the
common contract.

## Quick install (native plugin or CLI)

Install Cymatix Context as a self-contained Google Antigravity plugin
(`~/.gemini/config/plugins/cymatix-context/` containing `plugin.json`,
`mcp_config.json`, and `skills/cymatix-context/SKILL.md`):

```bash
cymatix mcp install-plugin --host antigravity
# or workspace-scoped (.agents/plugins/cymatix-context/):
cymatix mcp install-plugin --host antigravity --scope workspace
```

Or install standalone MCP config + shared skill:

```bash
cymatix mcp install --host antigravity --with-skill
```

## Install the shared skill

Copy the canonical file unchanged to either supported destination:

```bash
# Workspace scope
mkdir -p .agents/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md .agents/skills/cymatix-context/SKILL.md

# User scope
mkdir -p ~/.gemini/config/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md ~/.gemini/config/skills/cymatix-context/SKILL.md
```

## Configure native MCP

Add this block to workspace `.agents/mcp_config.json` or global
`~/.gemini/config/mcp_config.json`:
Before editing an existing JSON file, create a same-directory backup, for
example `cp <config-path> <config-path>.bak-<timestamp>`. The full generated
object below is suitable only for an otherwise empty/new target. For an
existing JSON object, merge only the canonical `mcpServers.cymatix-context`
entry into its existing `mcpServers` object and preserve every unrelated root
setting and server; do not replace the root object.

<!-- BEGIN GENERATED MCP: antigravity -->
```json
{
  "mcpServers": {
    "cymatix-context": {
      "command": "python",
      "args": [
        "-m",
        "cymatix_context.mcp_server"
      ],
      "disabled": false,
      "env": {
        "CYMATIX_MCP_URL": "http://127.0.0.1:11437",
        "CYMATIX_ORG": "<org>",
        "CYMATIX_PARTY_ID": "<party-id>",
        "CYMATIX_DEVICE": "<party-id>",
        "CYMATIX_USER": "<user>",
        "CYMATIX_AGENT": "<agent-handle>",
        "CYMATIX_AGENT_KIND": "gemini",
        "CYMATIX_MCP_HANDLE": "<agent-handle>",
        "CYMATIX_MCP_HOST": "antigravity"
      }
    }
  }
}
```
<!-- END GENERATED MCP: antigravity -->

Refresh or restart Antigravity after configuration or skill changes. Direct MCP
does not require the model proxy or tray; a healthy backend can run headless.

## Activate, refresh, and verify

In the MCP manager, use Refresh/Manage Servers and restart the application.
Confirm the 11 lean tools and call `cymatix_health`, then run:

```bash
cymatix-status --host antigravity --json
```

A valid loopback configured URL is probed automatically. To deliberately probe
a remote endpoint, pass `--server-url <validated-url>`; it is a health
diagnostic override, not a change to the selected host's MCP endpoint. JSON
reports `server.source` and `server.configured_url_match`. Only a canonical
match with the configured URL (case-normalized scheme/host, effective port, and
normalized trailing slash/path; never DNS equivalence) may supply session,
live, or readiness evidence. A mismatch can report diagnostic health, but
returns nonzero and tells you to update the config or probe the matching URL.
Malformed URLs, URLs containing credentials, query strings, or fragments, and
implicit non-loopback URLs are not probed. Never put credentials in a URL.

An entry's `disabled: true` is authoritative. Status separates configuration,
activation, health, launcher state, skill state, and live evidence. A canonical
enabled entry plus healthy server yields `configured_ready=true`, but only an
exact active session/handle match yields `mcp.live=connected`. Unknown
activation or live evidence stays `unknown`; readiness is `null` when that
missing evidence prevents a conclusion; status never fabricates true/false.

## Disable or roll back

Set `disabled: true` or use the UI disable action. Roll back with UI enable or
`disabled: false`, or restore a timestamped config backup after the smoke test.
If MCP is disabled, Antigravity continues with native repository and file tools.
