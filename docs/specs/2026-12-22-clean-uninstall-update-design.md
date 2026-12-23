# Clean uninstall and update: design

**Status:** approved by Max 2026-12-22. Section 5 (uninstall) is built; 6 and 7 are not.
**Date:** 2026-12-22. Read against `beta` at `d285c8b5`.
**Author note:** drafted by Claude from the code and a conversation with Max.
Items marked **[verify]** are expectations that no one has tested yet.

## 1. Intent

Cymatix should leave a machine cleanly, and move to a new version without
breaking a running setup. This is preparation, not a response to an incident.
We assume it is preparation for people we don't know installing Cymatix, so it
covers both the pip package and the desktop app, and installs that already
exist.

### Goals

1. One command removes everything Cymatix put on the machine, after showing
   the list.
2. One command updates it, and the new version is provably the one running.
3. Knowledge stores survive both unless the user explicitly asks otherwise.
4. The desktop app gets the same behaviour from the same code.

### Non-goals

- Automatic or silent updates of the pip package. The launcher's update check
  stays off by default (#481).
- Removing software Cymatix did not install: Headroom and its cache, Ollama,
  Docker, NSSM, Python.
- Store format migration. Updating never rewrites a store.
- Signing certificates (#477).

### This is a failure if

- a knowledge store, vault export or edited `cymatix.toml` is lost by a
  command that did not name it;
- a chat host's config file is damaged, or loses anything that is not ours;
- removing one install breaks another install on the same machine;
- the command reports success with something left behind.

## 2. What exists today

| Place | Written by | Today's removal |
|---|---|---|
| `cymatix-context` and `cymatix-context-<lane>` MCP entries, 10 hosts, user or workspace scope | `cymatix mcp install` | none |
| `<config>.bak-<timestamp>` beside each of those files | `cymatix mcp install` | none |
| `~/.cymatix/launcher`, `shared`, `lanes`, `bench`, `mem_sync_state.json` | launcher, server | manual `rm -rf` |
| `~/.cymatix/vault` (default vault export) | server | manual, **by the same `rm -rf`** |
| `platformdirs("cymatix")/plugins` | plugin installer | Plugins page, one at a time |
| `platformdirs("cymatix-context")/observability` | telemetry stack | none |
| `tools/native-otel/<service>` binaries | setup script | none |
| OS keyring, service `cymatix`: `account-token`, `account-email` | Plugins page | sign out |
| `Cymatix.lnk` on Desktop and Start Menu | `setup-cymatix.ps1` | manual |
| systemd unit, launchd plist | `install-service` | file removed; the user must stop the service |
| NSSM service `CymatixLauncher` | the user, by recipe | the user, by recipe |
| Desktop user data (`%APPDATA%/Cymatix` on Windows): config, **stores**, browser cache | desktop app | none |
| Desktop login item | desktop app | not checked **[verify]** |

Findings that shape the design:

- **The documented recipe can lose data.** `docs/SETUP.md` says deleting
  `~/.cymatix` loses no documents. The default vault export lives inside it.
- **Update can leave the old server running.** `CymatixSupervisor.adopt()` and
  the port-busy path in `start()` accept any process whose command line matches
  Cymatix. Neither compares versions. `/health` already reports `version`.
- **Installs share state.** pip and desktop installs both use `~/.cymatix`,
  the keyring entry and the plugin folder.
- **Desktop auto-update probably cannot find an update [verify].** The app
  looks at GitHub Releases for this repo, where the latest release is always an
  engine release (`v0.14.1`) with no desktop files. No `desktop-v*` tag or
  release exists yet.
- **Chats can hold desktop files open [verify].** Chat hosts start
  `cymatix-engine mcp` from the app's folder. Quitting the app does not stop
  those processes, and Windows won't replace a running program.

## 3. Approaches

| | A. Look for what's there | B. Install log | C. Platform installers and docs |
|---|---|---|---|
| How | Shared commands check every known location | Every write is recorded, and removal replays it | NSIS cleanup plus a better recipe |
| Existing installs | work | invisible | partly |
| Project-level MCP files | need a record | exact | missed |
| Cost | one implementation, both products | touches every writer | least code |

**Picked: A**, by Max, with one piece of B: `cymatix mcp install` records the
path of each config file it writes. That covers project-level files, which
cannot be found by looking.

## 4. Shape

A new package, `cymatix_context/lifecycle/`:

| Module | Job |
|---|---|
| `footprint.py` | Lists what is present. Read-only. Returns items with kind, path, size, owner, and `remove` / `keep` / `manual` |
| `processes.py` | Finds and stops Cymatix processes |
| `uninstall.py` | Turns a footprint into a plan, then runs it |
| `install_kind.py` | Detects pip, pipx, uv tool, editable or desktop |
| `update.py` | Checks, upgrades, verifies |

Listing is separate from removing, so `--dry-run`, the prompt and the final
check all use the same list. Path constants stay with the module that writes
them; `footprint.py` imports them and does not copy them.

This must work from a plain `pip install cymatix-context`. `psutil`,
`platformdirs` and `keyring` are optional extras, so each has a fallback:

- no `platformdirs`: compute the same folders with the standard library;
- no `psutil`: ask `/health` on the configured ports, which reports the pid;
- no `keyring`: list the sign-in token as "could not check".

"Could not check" is always shown and never treated as "nothing there". It
makes the exit code 1 only when there is evidence of the item, such as a
plugin folder for the token. Otherwise every plain install would report a
failure.

## 5. PR 1: uninstall

### Commands

```
cymatix uninstall [--dry-run] [--yes] [--delete-data] [--workspace PATH]... [--json]
cymatix mcp remove [--host HOST | --all] [--lane LANE] [--scope ...] [--workspace PATH] [--dry-run]
```

```
> cymatix uninstall
Stop
  server       pid 4120, port 11437
  launcher     pid 3988
Remove
  MCP entry    cymatix-context in ~/.claude.json
  MCP entry    cymatix-context in ~/.codex/config.toml
  shortcut     Desktop/Cymatix.lnk
  plugins      2 plugins, 14 MB
  account      sign-in token in the OS keyring
  telemetry    data and logs, 310 MB
  state        ~/.cymatix (launcher, lanes, shared)
Keep
  store        genomes/main/genome.db, 1.2 GB
  vault        ~/.cymatix/vault, 40 MB
  config       cymatix.toml
Do yourself
  package      pip uninstall cymatix-context
Continue? [y/N]
```

### Order

1. Build and show the plan. Ask. `--yes` skips the question. Without a
   terminal and without `--yes`, stop and change nothing.
2. Disable the login service, so nothing restarts what we stop.
3. Stop the launcher, then the servers, then telemetry and MCP processes.
4. Remove MCP entries.
5. Remove shortcuts, plugins, keyring entries, telemetry files and state.
6. List again. Anything still present is reported with its reason, and the exit
   code is 1.

Each step continues past a failure in the one before it, except that nothing
under a running process's folder is deleted if stopping it failed. Running the
command twice is safe.

The command does not remove its own package. A program can't reliably delete
itself on Windows, so it prints the right command for the detected install
kind.

### User data

- **Always kept by default:** stores and their sidecars, packet traces, vault
  exports, `cymatix.toml`, any `cymatix.db`-style file we don't recognise.
- `~/.cymatix` is cleaned **by known name, never as a whole folder**. Unknown
  contents are kept and reported. The folder goes only if it ends up empty.
- `--delete-data` adds the stores named by the loaded config, its lanes and the
  launcher's saved selection, plus the default vault. Every path is listed with
  its size.
- Deleting data needs its own confirmation: type `delete`. For scripts, pass
  `--delete-data --yes` together.
- Within a store's folder, only the store file and its known companions are
  removed. Tracked source folders are never touched. Links are not followed.
- We never search the disk for stores. The output says that stores created from
  other working folders are not listed.

### MCP entries

- Only entries named `cymatix-context` or `cymatix-context-<lane>`, in the
  host's server table, are removed. Other mentions of the name stay, such as
  project paths or usage counts.
- An entry with that name whose command does not start Cymatix is kept and
  reported.
- Same safety rules as install: back up, replace atomically, and leave
  unreadable files alone.
- **TOML is edited as text.** The current writer re-serialises Codex's whole
  file, which drops the user's comments. Removal cuts only our tables,
  including nested ones such as `.env` and `.tools.*`. It then parses the
  result, checks that only our keys are gone, and otherwise refuses and prints
  the lines to delete.
- The backup removal just made is kept, and its path is printed. Older
  `.bak-<timestamp>` files made by `mcp install` are listed as kept. They can
  hold the user's other settings.
- `mcp install` records each file it writes in `~/.cymatix/mcp_targets.json`.
  Older project-level files need `--workspace PATH`.

### More than one install

Processes and MCP entries belong to an install when their program sits inside
it. A desktop entry runs `cymatix-engine`; a pip entry runs Python.

- An entry that runs bare `python` can't be traced to one environment. It
  counts as belonging to pip installs in general.
- Removing one install leaves the other's processes and entries alone.
- If another install is found, shared state is kept and the output says why:
  `~/.cymatix`, the keyring entry, plugins and telemetry data.
- We can detect the desktop app, and any install with a running process. We
  can't detect an idle second virtual environment, and the output says so.

### Services and leftovers

- Linux and macOS: run the stop and disable command, then remove the file. This
  changes today's "print the command" behaviour, but only inside `uninstall`,
  where the user has confirmed the plan. `uninstall-service` is unchanged.
- Windows NSSM needs admin rights, so it goes under "Do yourself".
- A shortcut is removed only if its target points at this install.
- Telemetry binaries under `tools/native-otel` are downloads that git ignores,
  so they are removed, also in a source checkout. Nothing else in a checkout is.
- Docker telemetry: print `docker compose down -v`, don't run it.
- Pre-rename `helix` leftovers are reported, not removed.

### Docs

Replace the uninstall section of `docs/SETUP.md`, including the wrong claim
about `~/.cymatix`. Add a wiki section, and update `CLAUDE.md`.

## 6. PR 2: update

```
cymatix update [--check] [--version X.Y.Z] [--yes] [--dry-run]
```

`--check` only reports. Running `cymatix update` is itself consent to contact
PyPI. It offers final releases only; a pre-release needs `--version`.

### Install kinds

| Kind | How it is detected | Action |
|---|---|---|
| pip | default | `python -m pip install --upgrade "cymatix-context[extras]"` |
| pipx | `pipx_metadata.json` in the environment | `pipx upgrade cymatix-context` |
| uv tool | `uv-receipt.toml` in the environment | `uv tool upgrade cymatix-context` |
| editable | `direct_url.json` | print the `git pull` and reinstall steps, exit without changes |
| desktop | frozen executable | say that the app updates itself |

- pip doesn't remember extras. We work out which are installed by checking
  whether all of an extra's requirements are present, then show them in the
  plan.
- `--version` pins with the tool's own syntax. If a tool can't pin on upgrade,
  use its install command with force.

### Order

1. Check versions. Stop if already current.
2. Show the plan: old and new version, processes to stop, release notes link.
3. Record what was running, then stop it.
4. Hand over to a small standalone helper script, run by the base Python
   outside the environment. The environment's own files are then not in use,
   which matters on Windows. The helper uses only the standard library.
5. The helper waits for the command to exit, upgrades, and writes a log to
   `~/.cymatix/launcher/update.log`.
6. It restarts what was running before, then checks that `/health` reports the
   new version.
7. It prints the result, and which chat hosts to restart.

**If the upgrade fails:** reinstall the previous version, restart, and report
the failure with the log path. **If the upgrade worked but the server doesn't
come up:** say so and print the command to go back. Don't roll back
automatically, because the new version may already have opened the store.

Stores have no format version today, so we can't promise that an older version
can read a store that a newer one has written. The output says this when the
user asks for an older version with `--version`.

### Old servers

The launcher compares the `/health` version with its own `__version__` when it
adopts a server.

- **Same version, or version unknown:** adopt as today. Log the unknown case.
- **Different, and the saved state shows this install's launcher started it:**
  restart it.
- **Different, started elsewhere:** adopt it, don't kill it, and show
  "Running 0.14.1, installed 0.14.2. Restart to update" in the dashboard and
  tray.
- **Lanes with their own `engine_path` or `python_executable`:** never flagged.
  They run other versions on purpose.

`__version__` is used, not the package metadata, which goes stale in source
checkouts.

## 7. PR 3: desktop app

**Uninstall**
- Windows: the uninstaller runs
  `cymatix-engine cli uninstall --yes` before files are deleted. It also runs
  during an update, so it must be **skipped when the installer's update flag is
  set**. Missing that check would erase a user's setup on every update.
- Windows: the uninstaller asks, unticked, "Also delete my knowledge stores".
  Ticking it adds `--delete-data`. A silent uninstall always keeps them.
- macOS and Linux have no uninstall hook. Add a tray item, "Remove Cymatix from
  this computer…", which shows the same plan, runs it and quits.
- The browser cache in the user-data folder is removed. Config and stores stay.
- Remove the login item.

**Update**
- Give the desktop app its own update feed, so engine releases can't hide it.
  Proposed: a fixed `desktop-latest` release in this repo, read as a plain URL.
- Download in the background, then ask: "Restart to update". Don't install on
  an ordinary quit.
- Before installing, stop the launcher, its lanes and `cymatix-engine mcp`
  processes from this app's folder. List the chats that will need a restart.
- An update check failure is shown in Diagnostics, not only in the log.

**Release gate:** a real installed build, updated from version N to N+1 and
then uninstalled, on Windows, macOS and Linux. Unit tests can't cover this. macOS
auto-update needs signing, so it waits for #477.

## 8. Testing

Test-first throughout. No test may touch the real home folder, keyring,
services or processes: roots are passed in, and a guard fails any test that
resolves a real one.

Cases that must exist:

- a store, vault or unknown file in `~/.cymatix` survives a default uninstall;
- `--delete-data` removes only listed files, and not through a link;
- MCP removal for every host in the install table, checked against that table
  so a new host can't be forgotten;
- Codex comments, and everything else in each config, are unchanged;
- install, then remove, gives back equivalent content;
- a second install's entries, processes and shared state survive;
- without the optional packages, a clean plain install still exits 0, and an
  unchecked token with a plugin folder present exits 1;
- a second uninstall finds nothing;
- each install kind is detected and gets the right command;
- a failed upgrade restores the previous version;
- each adoption case in section 6;
- the NSIS script skips cleanup during an update.

PRs 1 and 2 also get one real run in a throwaway Windows and Linux environment:
install, run, update or uninstall, then list what is left.

## 9. Order and overlap

1. PR 1, then PR 2, then PR 3. PR 2 reuses process handling from PR 1. PR 3
   needs both.
2. All target `beta`.
3. Open PR #636 adds more hosts, plus skill and plugin installers, to the same
   file as `mcp remove`. Whichever lands second must cover the other's targets.
   The table-driven test in section 8 catches missing hosts, but not skills or
   plugins.

## 10. Calls made here, open to correction

- Uninstall prints the final `pip uninstall` line; it does not run it.
- With two installs, shared state stays until the last one goes.
- Update stops MCP processes started by chat hosts, after listing them.
- A server that this install did not start is flagged, never killed, on
  adoption.
- A bad start after a successful upgrade is not rolled back automatically.
- Desktop updates ask before restarting; they don't install on quit.
- The desktop update feed is a fixed release in this repo.

Left to the builder: module internals, exact wording, JSON field names, and how
the helper script reports progress.
