# Setup

Cymatix is one program. It needs no Python, no database server and no model.
The short way in is [Getting Started](../wiki/Getting-Started.md) in the wiki;
this page has the details of installing, running and removing it.

## Install

| Way | Command | Updates |
|---|---|---|
| Script, Linux and macOS | `curl -fsSL https://raw.githubusercontent.com/mbachaud/Cymatix-Context/master/scripts/install.sh \| sh` | `cymatix update` |
| Script, Windows (PowerShell) | `irm https://raw.githubusercontent.com/mbachaud/Cymatix-Context/master/scripts/install.ps1 \| iex` | `cymatix update` |
| pip, pipx or uv | `pip install cymatix-context` | `pip install -U cymatix-context` |
| Download | the archive for your system from the [releases](https://github.com/mbachaud/Cymatix-Context/releases) | by hand |

- **Systems:** Windows on x64; macOS on Apple and Intel processors; Linux on x64
  and ARM with glibc 2.28 or newer (Debian 10, Ubuntu 20.04, RHEL 8).
- **The scripts** check the hash of what they download, install for one user and
  never ask for admin rights. The program goes to `~/.local/share/cymatix/bin`
  with a link in `~/.local/bin`, on Windows to
  `%LOCALAPPDATA%\Programs\cymatix-cli`. To look before you run one, download it
  first and read it.
- **With pip** the package holds the program and nothing else. There are no
  extras, and nothing to import.
- **`cymatix update`** checks the signature of a release before it uses it, and
  starts running servers again. It leaves installs of pip, pipx, uv and the
  desktop app to them, and says so.

You had a Python version before? See
[Coming from Python](../wiki/Coming-from-Python.md).

## Settings

Cymatix reads `cymatix.toml` in the folder it is started in, or the file that
`CYMATIX_CONFIG` names. Without one the built-in defaults apply. They differ from
the [`cymatix.toml`](../cymatix.toml) in this repository, which is the one the
benchmarks use: copy it if you want the same behaviour.

`cymatix config show` prints what is in effect. Every key is in the
[settings reference](config-reference.md), and the reasons are in the
[wiki](../wiki/Configuration.md). A setting this version cannot do, such as a
language model inside Cymatix, stops the start and names the key.

## Run it

```bash
cymatix serve          # the server alone, http://127.0.0.1:11437
cymatix launcher       # dashboard at http://127.0.0.1:11438, starts the server
```

- **At login:** `cymatix launcher install-service` writes a systemd unit (Linux)
  or a launch agent (macOS) and says how to switch it on. On Windows it prints
  the steps for NSSM; the desktop app can start at login by itself.
- **Several stores:** give each its own server with
  [`[[lanes]]`](../wiki/Configuration.md#lanes-several-stores-and-engine-builds-at-once-0110).
- **From other computers:** the server listens there only with
  `[server] require_auth = true` and an `admin_token`.
- **The chat proxy** at `/v1` passes questions on to a model server, Ollama at
  `http://localhost:11434` by default (`[server] upstream`). Nothing else needs one.

## Connect a chat program

```bash
cymatix mcp install --host claude-code --with-skill     # --dry-run shows it first
```

Guides for each program: [`clients/`](clients/cymatix-context.md).

## Dashboards for metrics

Optional, with Docker: `docker compose up -d` in
[`deploy/otel`](../deploy/otel/README.md), then start the server with
`CYMATIX_OTEL_ENABLED=1`. What is measured:
[OBSERVABILITY.md](architecture/OBSERVABILITY.md).

## The verdict: `know` and `miss`

With the shipped settings nearly every answer is a `miss`, even when the right
document is there ([#535](https://github.com/mbachaud/Cymatix-Context/issues/535)).
The numbers in `[know]` were fitted to an older way of scoring. Such a miss says
`do_not_answer_from_genome: false` and asks to answer only what the documents
state. So go by the documents and the `reason`, not by `know` appearing.

- On a store whose files do not change, set `[context] freshness_basis =
  "source"`. By default everything counts as stale about 15 days after ingest.
- `cymatix marks` lets you say which answers were right. With `[know] require_marks =
  true` the store then says `know` only on that ground, from 30 marks on; many stores
  need more. See the wiki page Configuration. The numbers themselves cannot be fitted
  again: the scripts of the
  Python version are in [`archive/scripts`](../archive/README.md). Those that fit
  the `lanes` model are of no use here, as the program does not have that model.

## Uninstall

```bash
cymatix uninstall --dry-run   # shows what is here and what would happen
cymatix uninstall             # shows it, asks, then does it
```

Run it from the folder you run Cymatix in, so that it reads the same settings.
It ends Cymatix's processes and removes its entries, skills and plugins in chat
programs, the service, shortcuts, add-ons, the account token and the launcher's
state in `~/.cymatix`. It also finds what a Python version left behind. If the
install script put the program there, that goes last. After `pip install` it
prints the command that removes the package. Then it looks again, and exits with
1 if something is left.

**Kept:** stores, packet traces, vault exports, `cymatix.toml` and every file it
does not know. The vault of the Python version is in `~/.cymatix/vault`, so do
not delete `~/.cymatix` by hand if you want to keep that.

| Option | Effect |
|---|---|
| `--delete-data` | Deletes the listed stores, traces, vault exports and data of plugins too. Asks you to type `delete` |
| `--yes` | Does not ask, not even with `--delete-data` |
| `--workspace PATH` | Looks for entries in this project too. May be repeated |
| `--json` | JSON, with `--dry-run` or `--yes` |

If another install is found, such as the desktop app, everything both use stays
until you remove the last one. Stores in other folders are not listed: they are
`.db` files with `-wal`, `-shm`, `.tagidx`, `.tantivy` and `.cymatix.json`
beside them.

To disconnect chat programs only: `cymatix mcp remove --all`, or `--host NAME`.

## Something is wrong

[Troubleshooting](../wiki/Troubleshooting.md). `cymatix status` checks the store,
the settings and the servers, and `cymatix report` writes a file for a bug report
that is safe to share.
