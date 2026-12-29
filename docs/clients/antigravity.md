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
      "command": "cymatix",
      "args": [
        "mcp",
        "serve"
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
Confirm the 10 lean tools and call `cymatix_health`.

What Cymatix sees of it is on the dashboard of `cymatix launcher`:
[Status and readiness](cymatix-context.md#status-and-readiness).

## Disable or roll back

Set `disabled: true` or use the UI disable action. Roll back with UI enable or
`disabled: false`, or restore a timestamped config backup after the smoke test.
If MCP is disabled, Antigravity continues with native repository and file tools.
