# Claude Desktop + `cymatix-context`

Official references: [MCP for Claude Desktop](https://modelcontextprotocol.io/quickstart/user)
and [MCP Bundles (`.mcpb`)](https://github.com/modelcontextprotocol/mcpb)
(accessed 2026-12-12). For the shared contract, identity fields, status
semantics, and smoke test, see the [`cymatix-context` overview](cymatix-context.md).

## Option 1: One-click `.mcpb` desktop extension (recommended)

Download the `.mcpb` file for your system from the
[releases](https://github.com/mbachaud/Cymatix-Context/releases). It holds the
`cymatix` program, an icon and `skills/cymatix-context/SKILL.md`. (To build one
yourself: `python scripts/build_mcpb.py PROGRAM --system SYSTEM`.)

Then open Claude Desktop → **Settings > Manage > Advanced settings > Extension
Developer > Install Extension...** and select the `.mcpb` file. Fill in your
Cymatix Server URL (default `http://127.0.0.1:11437`), optional user handle,
and optional admin bearer token.

## Option 2: CLI installer (MCP + shared skill)

Install both the native MCP configuration and the canonical `SKILL.md` in one
command:

```bash
cymatix mcp install --host claude-desktop --with-skill
```

The skill goes to `~/.claude/skills/`, which Claude Desktop's local Code
sessions read. Chat and Cowork take skills from your claude.ai account, so add
it there separately if you want it in them.

Or install the shared skill on its own:

```bash
cymatix mcp install-skill --host claude-desktop
```

## Configure native MCP manually

Claude Desktop reads user-level MCP servers from:

- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Linux: `~/.config/Claude/claude_desktop_config.json`

Before editing an existing JSON file, create a same-directory backup, for
example `cp <config-path> <config-path>.bak-<timestamp>`. The full generated
object below is suitable only for an otherwise empty/new target. For an
existing JSON object, merge only the canonical `mcpServers.cymatix-context`
entry into its existing `mcpServers` object and preserve every unrelated root
setting and server; do not replace the root object.

<!-- BEGIN GENERATED MCP: claude-desktop -->
```json
{
  "mcpServers": {
    "cymatix-context": {
      "command": "cymatix",
      "args": [
        "mcp",
        "serve"
      ],
      "env": {
        "CYMATIX_MCP_URL": "http://127.0.0.1:11437",
        "CYMATIX_ORG": "<org>",
        "CYMATIX_PARTY_ID": "<party-id>",
        "CYMATIX_DEVICE": "<party-id>",
        "CYMATIX_USER": "<user>",
        "CYMATIX_AGENT": "<agent-handle>",
        "CYMATIX_AGENT_KIND": "claude-desktop",
        "CYMATIX_MCP_HANDLE": "<agent-handle>",
        "CYMATIX_MCP_HOST": "claude-desktop"
      }
    }
  }
}
```
<!-- END GENERATED MCP: claude-desktop -->

Direct MCP does not require the optional model proxy or tray; a healthy
headless server is sufficient.

## Activate, refresh, and verify

Fully quit and reopen Claude Desktop after editing `claude_desktop_config.json`
or installing a `.mcpb` bundle. Open **Settings > Developer** (or **Extensions**)
to confirm `cymatix-context` is running, confirm the 10 lean tools, and call
`cymatix_health`.

What Cymatix sees of it is on the dashboard of `cymatix launcher`:
[Status and readiness](cymatix-context.md#status-and-readiness).

## Disable or roll back

Disable the extension in **Settings > Extensions**, or remove the
`cymatix-context` entry (or restore your timestamped backup of
`claude_desktop_config.json`) and restart Claude Desktop.
