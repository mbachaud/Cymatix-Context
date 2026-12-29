# Getting Started

Install, ingest, ask, then connect your chat program. Everything runs on your own
computer, and nothing here needs Python, a GPU or a model.

You had a version before 0.16.0? Read [Coming from Python](Coming-from-Python)
first.

## Install

Linux and macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/mbachaud/Cymatix-Context/master/scripts/install.sh | sh
```

Windows, in PowerShell:

```powershell
irm https://raw.githubusercontent.com/mbachaud/Cymatix-Context/master/scripts/install.ps1 | iex
```

Or with pip, pipx or uv, if you use them anyway:

```bash
pip install cymatix-context
```

Or take the archive for your system from the
[releases](https://github.com/mbachaud/Cymatix-Context/releases). It is one file,
about 40 MB, for Windows (x64), macOS and Linux (x64 and ARM). The scripts ask
for no admin rights. `cymatix --version` says whether it is there.

## Ingest and ask

```bash
cd path/to/your/project
cymatix ingest . --recursive
cymatix query "how does the splice step work?"
```

- **Where the store lands:** `genomes/main/genome.db` below the folder you are
  in. Run the other commands in the same folder, or name the store with
  `CYMATIX_STORE_PATH` or in `cymatix.toml`:

  ```toml
  [knowledge_store]                     # older spelling: [genome]
  path = "genomes/main/genome.db"
  ```

- **Which files:** those directly in the folder; `--recursive` adds the folders
  inside. By default `.txt .md .rst .py .ts .js .json .toml .yml .yaml`; `--ext`
  names others. `.git`, `.venv`, `node_modules` and build output are left out.
- **Keeping it fresh:** `cymatix ingest` only adds. With `[sync] enabled = true`
  and `roots = [...]` the server ingests changed files again and retires deleted
  ones. `GET /sync/status` reports on it.
- **"No relevant context"** mostly means different words. If your question says
  "cache" and your code says "redis", add the pair under `[synonyms]` in
  `cymatix.toml`.
- **The settings:** without a `cymatix.toml` the built-in defaults apply. The one
  in the repository, which the benchmarks use, differs from them: see
  [Configuration](Configuration).

## Check

```bash
cymatix status                # the store, the settings and the servers
cymatix diag corpus           # how many documents of which kind
```

`cymatix status` ends with 0 when all is well and with 3 when the store or the
settings are not. That no server runs is fine as long as you only use commands.

## Connect a chat program

Start the server and leave it running, or start the launcher, which looks after
the server and shows a dashboard at <http://127.0.0.1:11438>:

```bash
cymatix serve                 # http://127.0.0.1:11437
cymatix launcher              # or this one, instead
```

Then connect the program:

```bash
cymatix mcp install --host claude-code --with-skill     # --dry-run shows it first
```

- The names of the others are in `cymatix mcp install --help`; there are 16. Each
  has a guide under
  [`docs/clients/`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/clients/cymatix-context.md).
- The file it changes is backed up first. By hand the entry is:

  ```json
  {
    "mcpServers": {
      "cymatix-context": {
        "command": "cymatix",
        "args": ["mcp", "serve"],
        "env": { "CYMATIX_MCP_URL": "http://127.0.0.1:11437" }
      }
    }
  }
  ```

  Some programs do not know your `PATH`. Then give the full path of `cymatix`,
  which is what `mcp install` writes.
- `CYMATIX_AGENT`, `CYMATIX_USER` and `CYMATIX_PARTY_ID` in `env` keep several
  agents apart. If the server has `[server] admin_token`, add
  `CYMATIX_ADMIN_TOKEN`, or `cymatix_ingest` gets a 401.
- **Tell your agent what a `miss` means.** Without that, able models tend to
  answer from memory anyway. The text for the system prompt is in
  [`docs/agent-sdk-fragment.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/agent-sdk-fragment.md);
  what it means is on [Agent Contract](Agent-Contract).

More: [MCP and IDE Integration](MCP-and-IDE-Integration).

## Or use it another way

**Commands only.** `cymatix query`, `packet`, `refresh-targets` and
`document get` open the store themselves and need no server. With `--json` they
give the same shapes as MCP and HTTP. For many questions in a row the server is
quicker. See [CLI](CLI).

**HTTP.** For your own tools:

```bash
curl -s http://127.0.0.1:11437/context/packet \
  -H "content-type: application/json" \
  -d '{"query": "how does the freshness gate demote stale docs?"}'
```

Every answer has a `packet_id`. `GET /trace/{packet_id}` reads back how it came
about: by default the server records keyed hashes and ids for each answer, no
question and no text. `cymatix trace off` stops that. See [HTTP API](HTTP-API).

**As a proxy.** Clients that speak to OpenAI can use
`http://127.0.0.1:11437/v1` as their address. Cymatix adds the context and passes
the question on to `[server] upstream`, by default Ollama at
`http://localhost:11434`. In Continue use Chat mode, not Agent mode: the proxy
does not route tool calls.

**Who can reach it?** Every program on your computer, as with anything that
listens there. `[server] admin_token` guards what writes and what administers;
[Configuration](Configuration) has the rest.

## Removing it

```bash
cymatix uninstall --dry-run   # shows everything it would do
cymatix uninstall
```

Your stores and `cymatix.toml` stay unless you add `--delete-data`. Do not delete
`~/.cymatix` by hand: a vault exported by the Python version lies in it. More on
[CLI](CLI).

## Go deeper

- [`docs/SETUP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/SETUP.md): all ways to install, running it at login, uninstall
- [Settings reference](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/config-reference.md): every setting there is
- [Troubleshooting](Troubleshooting), when something goes wrong
- Next: [Configuration](Configuration) · [CLI](CLI) · [HTTP API](HTTP-API) · [MCP and IDE Integration](MCP-and-IDE-Integration)
