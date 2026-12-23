# Additional AI Clients + `cymatix-context`

Beyond the five primary status-tracked hosts ([Claude Code](claude-code.md),
[Claude Desktop](claude-desktop.md), [Codex](codex.md),
[Gemini CLI](gemini-cli.md), and [Antigravity](antigravity.md)),
`cymatix mcp install` and `cymatix mcp install-skill` support additional
desktop and terminal AI coding hosts out of the box.

## Quick Matrix

| Host | `--host` id | Native MCP config path | Format | Native skill path |
| --- | --- | --- | --- | --- |
| **T3 Code** | `t3-code` | `~/.t3/userdata/settings.json` | JSON (`mcpServers`) | `~/.agents/skills/cymatix-context/SKILL.md` |
| **Grok Build** | `grok-build` | `~/.grok/config.toml` / `.grok/config.toml` | TOML (`mcp_servers`) | `~/.grok/skills/cymatix-context/SKILL.md` |
| **Pi Coding Agent** | `pi` | `~/.pi/agent/mcp.json` / `.pi/mcp.json` | JSON (`mcpServers`) | `~/.agents/skills/cymatix-context/SKILL.md` |
| **OpenCode** | `opencode` | `~/.config/opencode/opencode.json` / `opencode.json` | JSON (`mcp.servers`) | `~/.agents/skills/cymatix-context/SKILL.md` |
| **Roo Code** | `roo-code` | `.roo/mcp.json` | JSON (`mcpServers`) | `.roo/skills/cymatix-context/SKILL.md` |
| **Cline** | `cline` | `~/.cline/data/settings/cline_mcp_settings.json` | JSON (`mcpServers`) | `~/.cline/skills/cymatix-context/SKILL.md` |
| **Perplexity Desktop** | UI Connector | UI Advanced JSON (`deploy/perplexity/connector.json`) or Streamable HTTP | JSON / HTTP | N/A (UI connector) |

---

## T3 Code

Install both the centralized MCP server entry (`~/.t3/userdata/settings.json`)
and the shared skill (`~/.agents/skills/cymatix-context/SKILL.md`):

```bash
cymatix mcp install --host t3-code --with-skill
```

Restart T3 Code (or reload MCP servers in **Settings → Providers → MCP servers**).
Invoke the skill in threads via `$cymatix-context`.

---

## Grok Build (xAI `grok-cli`)

Write `[mcp_servers.cymatix-context]` to `~/.grok/config.toml` (or workspace
`.grok/config.toml` with `--scope workspace`) and install `SKILL.md` to
`~/.grok/skills/cymatix-context/SKILL.md`:

```bash
cymatix mcp install --host grok-build --with-skill
```

Verify inside Grok Build:

```bash
grok inspect
grok mcp doctor
```

---

## Pi Coding Agent (`pi-mono`)

Write `~/.pi/agent/mcp.json` (or trusted workspace `.pi/mcp.json` with
`--scope workspace`) and install `SKILL.md` to `~/.agents/skills/cymatix-context/SKILL.md`:

```bash
cymatix mcp install --host pi --with-skill
```

---

## Perplexity Desktop

Perplexity Desktop registers local and remote MCP connectors through its UI
rather than a flat user JSON file:

1. **Local Stdio Connector (recommended for localhost):**
   Open **Settings / Plugins → Connectors → Add Connector → Advanced** and paste
   [`deploy/perplexity/connector.json`](../../deploy/perplexity/connector.json):

   ```json
   {
     "command": "python",
     "args": ["-m", "cymatix_context.mcp_server"],
     "env": {
       "CYMATIX_MCP_URL": "http://127.0.0.1:11437",
       "CYMATIX_AGENT_KIND": "perplexity",
       "CYMATIX_MCP_HOST": "perplexity"
     }
   }
   ```

2. **Streamable HTTP Connector:**
   Start the loopback HTTP MCP listener:

   ```bash
   cymatix mcp serve --http
   ```

   Then add a custom HTTP connector in **Plugins → Add Custom → Connector**
   pointing to `http://127.0.0.1:11441/mcp` (add a Bearer token if
   `CYMATIX_MCP_HTTP_TOKEN` is set).

---

## OpenCode, Roo Code, and Cline

```bash
# OpenCode (writes mcp.servers.cymatix-context with type="local" + command array)
cymatix mcp install --host opencode --with-skill

# Roo Code (workspace .roo/mcp.json + .roo/skills/cymatix-context/SKILL.md)
cymatix mcp install --host roo-code --with-skill

# Cline CLI (user ~/.cline/data/settings/cline_mcp_settings.json + ~/.cline/skills/)
cymatix mcp install --host cline --with-skill
```

This writes the Cline CLI's config. The Cline VS Code extension keeps its own
`cline_mcp_settings.json` under VS Code's `globalStorage`; add the same entry
there from the extension's MCP settings.
