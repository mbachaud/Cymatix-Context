# Claude Code + `cymatix-context`

Official references: [Claude Code skills](https://code.claude.com/docs/en/slash-commands)
and [Claude Code MCP](https://code.claude.com/docs/en/mcp) (accessed 2026-08-27).
For the shared contract, identity fields, status semantics, and smoke test, see
the [`cymatix-context` overview](cymatix-context.md).

Related operator references: [session registry](../architecture/SESSION_REGISTRY.md).

## Quick install (plugin or CLI)

This repository ships a native Claude Code plugin manifest (`.claude-plugin/plugin.json`
and `.claude-plugin/marketplace.json`) that bundles both `skills/cymatix-context/SKILL.md`
and the canonical MCP entry. You can also install both via the CLI:

```bash
cymatix mcp install --host claude-code --with-skill
```

## Install the shared skill

Copy the one canonical artifact to either supported destination:

```bash
# Workspace scope
mkdir -p .claude/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md .claude/skills/cymatix-context/SKILL.md

# User scope
mkdir -p ~/.claude/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md ~/.claude/skills/cymatix-context/SKILL.md
```

The file is instructional only. When this canonical file is present at a
native destination, the dashboard shows the skill as present and enabled. That confirms installation, not that Claude Code
has loaded or discovered it; restart or refresh the host to establish runtime
discovery.

## Configure native MCP

Put this generated block in the project `.mcp.json` or the user
`~/.claude.json` MCP configuration. Do not add a second, forked skill body.
Before editing an existing JSON file, create a same-directory backup, for
example `cp <config-path> <config-path>.bak-<timestamp>`. The full generated
object below is suitable only for an otherwise empty/new target. For an
existing JSON object, merge only the canonical `mcpServers.cymatix-context`
entry into its existing `mcpServers` object and preserve every unrelated root
setting and server; do not replace the root object.

<!-- BEGIN GENERATED MCP: claude-code -->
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
        "CYMATIX_AGENT_KIND": "claude-code",
        "CYMATIX_MCP_HANDLE": "<agent-handle>",
        "CYMATIX_MCP_HOST": "claude-code"
      }
    }
  }
}
```
<!-- END GENERATED MCP: claude-code -->

The adapter identifies its stable MCP protocol namespace as `cymatix`, so the
host-visible tool namespace remains `cymatix_*`. Direct MCP does not require
the optional model proxy or tray.

## Activate, refresh, and verify

Project approval and the host session determine activation; a configured file
cannot prove that approval. Restart Claude Code after project approval or MCP
configuration changes, then run `claude mcp get cymatix-context`,
`claude mcp list`, or `/mcp`. Confirm the 10 lean tools are listed and call
`cymatix_health`.

What Cymatix sees of it is on the dashboard of `cymatix launcher`:
[Status and readiness](cymatix-context.md#status-and-readiness).

## Disable or roll back

Use Claude Code's native `/mcp` disable/rejection control, or restore a
timestamped backup of the config. File presence alone remains activation
unknown. If MCP is disabled or unavailable, continue with native repository
and file tools; the backend can still be started independently with:

```bash
cymatix serve
```
