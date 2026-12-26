# Gemini CLI + `cymatix-context`

Official references: [Gemini CLI Agent Skills](https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/using-agent-skills.md)
and [Gemini CLI MCP](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md)
(accessed 2026-08-27). See the [shared overview](cymatix-context.md) for
identity and readiness semantics.

## Quick install (Gemini CLI extension or CLI)

This repository ships `gemini-extension.json` at the root, so you can install
or link Cymatix Context directly as a native Gemini CLI extension:

```bash
# Install from GitHub
gemini extensions install https://github.com/mbachaud/Cymatix-Context

# Or link a local checkout for development
gemini extensions link .
```

Or write `.gemini/settings.json` and install the shared skill via the Cymatix
CLI:

```bash
cymatix mcp install --host gemini-cli --with-skill
```

## Install the shared skill

Copy the canonical artifact unchanged to one of these workspace or user
destinations:

```bash
# Workspace scope
mkdir -p .agents/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md .agents/skills/cymatix-context/SKILL.md
mkdir -p .gemini/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md .gemini/skills/cymatix-context/SKILL.md

# User scope (choose the native directory you use)
mkdir -p ~/.agents/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md ~/.agents/skills/cymatix-context/SKILL.md
mkdir -p ~/.gemini/skills/cymatix-context
cp <absolute-repo-path>/skills/cymatix-context/SKILL.md ~/.gemini/skills/cymatix-context/SKILL.md
```

## Configure native MCP

Add this block to workspace `.gemini/settings.json` or user
`~/.gemini/settings.json`:
Before editing an existing JSON file, create a same-directory backup, for
example `cp <config-path> <config-path>.bak-<timestamp>`. The full generated
object below is suitable only for an otherwise empty/new target. For an
existing JSON object, merge only the canonical `mcpServers.cymatix-context`
entry into its existing `mcpServers` object and preserve every unrelated root
setting and server; do not replace the root object.

<!-- BEGIN GENERATED MCP: gemini-cli -->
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
        "CYMATIX_AGENT_KIND": "gemini",
        "CYMATIX_MCP_HANDLE": "<agent-handle>",
        "CYMATIX_MCP_HOST": "gemini-cli"
      }
    }
  }
}
```
<!-- END GENERATED MCP: gemini-cli -->

Direct MCP needs neither the model proxy nor the tray. Restart Gemini CLI after
MCP edits; use `/skills reload` after skill edits.

## Activate, refresh, and verify

Run `gemini mcp list` or `/mcp`, `/skills reload`, and `/skills list`. Confirm
the 10 lean tools and call `cymatix_health`.

What Cymatix sees of it is on the dashboard of `cymatix launcher`:
[Status and readiness](cymatix-context.md#status-and-readiness).

## Disable or roll back

Disable natively with `gemini mcp disable cymatix-context`; roll back with
`gemini mcp enable cymatix-context` after health and smoke checks. A timestamped
settings backup is an alternative rollback. If the adapter is unavailable,
continue with native repository tools.
