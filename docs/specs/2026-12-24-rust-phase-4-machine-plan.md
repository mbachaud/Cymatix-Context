# Rust phase 4: the machine. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Status:** approved by Max 2026-12-24, with the seven decisions below. Built by 2026-12-25; what was measured is the row `2026-12-25-rust-machine` in `docs/benchmarks/BASELINES.md`.

**Goal:** `cymatix-rs` does everything around the engine without Python: the command line, the launcher and its dashboard, plugins, install, update and uninstall. The desktop app runs on it.

**Architecture:** The commands and the launcher live in the `cymatix` crate; the server protections and the plugin gate in `cymatix-server`. The launcher keeps its web pages, its HTTP routes and its READY line, so the desktop app changes little more than the program it starts. A plugin becomes a separate program that both the launcher and the server talk to over local HTTP.

**Tech Stack:** what phases 1 to 3 use, plus `minijinja` (the existing templates), `sysinfo` (processes), `keyring`, `ed25519-dalek`, `toml_edit`, `ureq` (outgoing requests of commands), `opentelemetry-otlp`. Each one is pinned.

**Spec:** [2026-12-23-rust-rewrite-design.md](2026-12-23-rust-rewrite-design.md), sections 5, 7, 8 and 9, and [2026-12-22-clean-uninstall-update-design.md](2026-12-22-clean-uninstall-update-design.md), sections 5 and 7. Needs phase 3, merged except for its last task.

## What is there already

- `cymatix-rs` has three commands: `serve`, `ingest`, `mcp serve`.
- The Python launcher can already start another program as a lane. The desktop app talks to the launcher only over HTTP and one READY line.
- The server refuses to start with sign-in, a rate limit, allowed hosts or allowed origins set, or beside a plugin that controls access. This phase replaces those refusals with the real thing.
- The server lacks 21 of Python's endpoints. Five are needed here: `/admin/components`, `/admin/genome`, `/admin/reload`, `/admin/shutdown`, `/debug/pipeline/recent`. The other 16 belong to dropped or postponed features.
- About 21,000 lines of Python cover this phase. Some 3,600 of them are not ported: tray, Headroom, the Grafana controls, and the Bench page.

## Decisions for Max

Everything marked **(my call)** can be changed. These seven matter most.

1. **Nothing is released in this phase.** The program stays `cymatix-rs`, on its own port. Installing, updating and the desktop app are built and tested in CI. They reach users at the cutover, in phase 5.
2. **Updates need a signing key that only you hold.** `cymatix update` installs only archives signed with it, and refuses everything else. You create the key and store its private half as a GitHub secret; I add the public half. Until then the update path is tested with a throwaway key. The same step is still open for plugins.
3. **Cymatix Pro has to be rewritten for the new plugin design,** in its own repository. This phase delivers the design, a working example plugin and a guide. The desktop app does not switch before Pro's remote access runs on it.
4. **Old Python plugins do not run in Rust.** They are listed as "needs a new version". One that controls access stops the server from starting, as today.
5. **The dashboard loses the panels of dropped features:** compressor, Headroom, the Grafana controls, Bench and the tray. Everything else keeps its look.
6. **A server may listen beyond this computer only with sign-in on,** either `require_auth` or a plugin that signs people in. Python starts anyway and logs a warning.
7. **Telemetry:** Rust exports the metrics that our own Grafana dashboards show, under the same names, and no others. The dashboards decide the list, so nothing visible goes missing.

## Global Constraints

- **Port, don't improve.** Same flags, output, exit codes, routes and JSON fields as Python. A Python bug is fixed in Python first, then matched. Every other difference goes into `rust/ACCEPTED_DIFFERENCES.md`, and Max approves each one.
- **No test touches the real machine.** Home folder, keyring, services, shortcuts and processes come from a `Roots` value that tests supply. A guard fails any test that resolves a real one. Real install, update and uninstall runs happen in CI only, behind `CI=true`.
- Nothing touches ports 11437 and 11442, their stores, or `F:/Projects/cymatix-rust-trial`.
- A protection that is configured works, or the server does not start. No setting for a missing feature is ignored silently.
- Secrets never appear on a command line, in a log, in an error or in `config-dump`. They travel by environment variable or keyring.
- Files that belong to someone else, such as chat configs and `cymatix.toml`, are backed up, edited as text, replaced atomically, and left alone if they cannot be read.
- Child processes start without a console window on Windows. Every outgoing request has a time limit.
- `cargo clippy --locked --workspace --all-targets --no-deps -- -D warnings` and `cargo fmt -p cymatix-core -p cymatix-server -p cymatix -- --check` pass at every commit.
- One PR per task, from `origin/beta` to `beta`. No `Co-Authored-By: Claude` lines.

## Review Focus

- **The launcher is killed, not closed.** Expected: the servers it started do not keep running unseen. The next launcher adopts them or stops them. (Task 6)
- **Two launchers, or a launcher beside a server started by hand.** Expected: neither stops what it did not start. (Task 6)
- **A plugin that controls access hangs, crashes or answers nonsense.** Expected: every request except `/health` is refused, within the time limit. (Task 9)
- **The update is interrupted at any point: power, disk full, a locked file.** Expected: a program that starts, old or new, never none. (Task 11)
- **A chat still runs the old program during an update on Windows.** Expected: the update works; the chat keeps the old one until it restarts, and the output names it. (Task 11)
- **Another program asks the launcher from a web page.** Expected: refused, as today, by the token, the `Host` check and the action header. (Task 7)

## Files

| File | Holds | Ported from |
|---|---|---|
| `rust/cymatix-server/src/protect.rs` | sign-in, admin token, rate limit, hosts, origins, body limit | `server/security.py` |
| `rust/cymatix-server/src/recent.rs` | the ring of recent pipeline events | `server/`, `/debug/pipeline/recent` |
| `rust/cymatix-server/src/telemetry.rs` | metrics export | `telemetry/otel.py` |
| `rust/cymatix/src/commands/*.rs` | one file per command | `cli/cmd_*.py`, `cli/cymatix_status.py` |
| `rust/cymatix/src/chats/{hosts,entries,toml}.rs` | the table of chat programs; adding and removing entries | `cli/cmd_mcp.py`, `lifecycle/mcp_entries.py` |
| `rust/cymatix/src/roots.rs` | every machine location, in one value | `lifecycle/roots.py` |
| `rust/cymatix/src/launcher/{lanes,supervisor,state,web,panels}.rs` | servers, dashboard, routes | `lanes.py`, `launcher/*.py` |
| `rust/cymatix/assets/launcher/` | templates, styles, scripts, built into the program | `launcher/templates`, `launcher/static` |
| `rust/cymatix-plugins/` (new crate) | manifest, signature check, start and restart, the protocol | `plugins/{api,loader,services,signing}.py` |
| `rust/cymatix/src/plugin_page.rs` | sign-in, catalog, installing | `plugins/{account,catalog,install,manager}.py` |
| `rust/cymatix/src/lifecycle/{footprint,processes,uninstall,update}.rs` | what is on the machine, removing it, updating | `lifecycle/*.py` |
| `scripts/parity/cli_check.py`, `launcher_check.py` | run one command or request on both programs and compare | new |
| `docs/plugins.md`, `examples/plugin/` | the plugin guide and a working example | new |
| `scripts/install.ps1`, `scripts/install.sh`, `.github/workflows/rust-release.yml` | archives and installing | new |

The plugin host is a crate of its own because both the server and the launcher need it.

---

### Task 1: Server protections

**Files:** create `protect.rs`; modify `cymatix-server/src/lib.rs`, `cymatix-core/src/config.rs`; test `cymatix-server/tests/protect.rs`, `tests/test_parity_security.py`

**Interfaces:** Produces `Principal { subject, org }` in the request's extensions, `Protections` and the middleware `guard`. Task 9 adds plugins, what else they say about a caller, and `action_of` (Python's `classify_route`), which only plugins use.

- [x] **Step 1: Failing tests,** sent to both engines and compared, status and body: each kind of route with no token, a wrong one, the admin token (the only one the server knows); `rate_limit_rpm = 3` and a fourth request (429 with `Retry-After`); a foreign `Host`; an allowed and a foreign `Origin`, with preflight; a body one byte over `max_request_bytes`; `X-Forwarded-For` with and without `trust_proxy_headers`.
- [x] **Step 2: Run.** Expected: Rust refuses to start, "not supported by this version yet".
- [x] **Step 3: Implement** in the order Python applies them. Compare tokens in constant time.
- [x] **Step 4:** `--host 0.0.0.0` without sign-in stops the start and names `require_auth`. Until task 9, a plugin that controls access still does too.
- [x] **Step 5: Run.** Expected: 0 differences. Then commit `feat(rust): sign-in, rate limit, hosts and origins`.

### Task 2: What the dashboard asks the server for

**Files:** create `recent.rs`; modify `routes/admin.rs`, `routes/inspect.rs`; test `scripts/parity/write_check.py`, `tests/parity/sequence.jsonl`

**Interfaces:** Produces `GET /admin/components`, `/admin/genome`, `/debug/pipeline/recent?limit=N`; `POST /admin/reload`, `/admin/shutdown`. `Server::run` ends when `/admin/shutdown` was answered.

- [x] **Step 1:** Add these requests to the recorded sequence. Expected: 404 from Rust.
- [x] **Step 2: Implement.** `components` leaves out dropped features. `reload` reads the settings again and refuses any that need a restart, by name.
- [x] **Step 3:** Test that a shutdown answers first, finishes running requests, checkpoints and exits 0.
- [x] **Step 4: Run** `write_check.py`. Expected: 0 differences, apart from the left-out components. Commit `feat(rust): endpoints of the dashboard`.

### Task 3: Metrics export

**Files:** create `telemetry.rs`; test `tests/test_parity_telemetry.py`; the list comes from `deploy/otel/grafana/dashboards/`

**Interfaces:** Produces `Telemetry::start(&TelemetryConfig, env) -> Option<Telemetry>`, off by default, and `record(&self, event: &PipelineEvent)`.

- [x] **Step 1:** Collect every metric name used by those dashboards into `tests/parity/metrics.json`. A Python test fails when a dashboard uses a name that is not there.
- [x] **Step 2: Failing test:** the recorded sequence against a local OTLP receiver. Every listed name arrives from both engines with the same labels and counts. Times are only checked to be there.
- [x] **Step 3: Implement,** with `CYMATIX_OTEL_*` before the file. Sending happens on its own thread; a dead collector must not slow a request. Test that with a closed port.
- [x] **Step 4: Commit** `feat(rust): metrics export`.

### Task 4: The commands that read

**Files:** create `commands/{query,packet,document,diag,config,status,trace,compare}.rs`, `scripts/parity/cli_check.py`; test `tests/test_rust_cli.py`

**Interfaces:** Consumes `Engine` from phases 1 to 3. Produces `cli_check.py check --rust BIN`, which runs a list of command lines with both programs and compares output, errors and exit codes.

- [x] **Step 1: Failing check** on copies of both fixture stores, each with and without `--json`: `query`, `packet`, `refresh-targets`, `document get|preview`, `gene get|preview`, `diag corpus|bed`, `config show`, `status`, `trace export`, `compare`. For each also: no store, a missing id, an unknown flag.
- [x] **Step 2: Implement.** The commands open the store themselves, as Python does, and need no server.
- [x] **Step 3:** `neighbors` and `bench` are gone. They answer with one line that says so, and exit code 2. `--help` is compared by the set of commands and flags, not by its text.
- [x] **Step 4: Run.** Expected: 0 differences. Commit `feat(rust): the reading commands`.

### Task 5: Connecting chat programs

**Files:** create `roots.rs`, `chats/{hosts,entries,toml}.rs`, `commands/mcp.rs`; test `cymatix/tests/chats.rs`, `tests/test_rust_mcp_install.py`

**Interfaces:** Produces `Roots { home, state, launcher_state, plugin_dir, shortcut_dirs, desktop_app_dirs, program, cwd, … }` with `Roots::real()`; `HOSTS: &[Host]`; `install(&Roots, &InstallRequest) -> Result<Written, ChatError>`; `find_entries(&Roots, …) -> Vec<Entry>`; `remove_entry(&Entry) -> RemoveResult`.

- [x] **Step 1:** Python writes its tables of hosts, skills and plugins into `chats/hosts.json`. A Python test fails when they drift apart.
- [x] **Step 2: Failing tests,** for every host and scope in the table: install into an empty home, into a file with other entries and comments, twice in a row, into an unreadable file. Python and Rust must leave equal files, except for the program an entry starts.
- [x] **Step 3: Implement.** An entry starts `cymatix-rs mcp serve` by full path. Codex's TOML is edited in place, so comments survive; Python's `mcp install` drops them. That is an accepted difference to approve.
- [x] **Step 4:** `mcp remove`, `mcp lanes`, `--with-skill`, and the desktop app's `--server-command` and `--server-arg`. Installing over an entry that starts Python replaces it and says so.
- [x] **Step 5: Commit** `feat(rust): connect and disconnect chat programs`.

### Task 6: The launcher starts and stops servers

**Files:** create `launcher/{lanes,supervisor,state}.rs`; test `cymatix/tests/supervisor.rs`

**Interfaces:** Produces `resolve_lanes(&Config, …) -> Result<Vec<Lane>, LaneError>`; `Supervisor::{start, stop, restart, adopt, snapshot}`; `ensure_snapshot(&Lane, refresh: bool)`. State files keep Python's names and fields, so either launcher can adopt the other's servers.

- [x] **Step 1:** Lane rules as recorded vectors from Python: each case of `validate_lanes`, with its message.
- [x] **Step 2: Failing tests with real servers** on free ports: start, `/health`, stop, restart; a server that dies at once; a port taken by a stranger; a server from another launcher is adopted and survives closing this one; the launcher is killed.
- [x] **Step 3: Implement.** The primary lane runs this same program. A lane with `python_executable` or `engine_path` still starts Python until the cutover.
- [x] **Step 4:** Adoption compares versions as section 6 of the uninstall design says: same version, adopt; other version started by this launcher, restart; started elsewhere, adopt and say so.
- [x] **Step 5: Commit** `feat(rust): lanes and their servers`.

### Task 7: The dashboard

**Files:** create `launcher/{web,panels}.rs`, `cymatix/assets/launcher/`, `scripts/parity/launcher_check.py`; modify `desktop/src/sidecar.js` only if the contract needs it; test `cymatix/tests/launcher_web.rs`

**Interfaces:** Produces `cymatix-rs launcher [--headless] [--host] [--port] …`, printing `CYMATIX_LAUNCHER_READY {"port": …}`; every route of `launcher/app.py` except bench and observability; the token cookie, `CYMATIX_LAUNCHER_TOKEN` and `CYMATIX_DESKTOP_PARENT_PID`.

- [x] **Step 1: Failing check:** both launchers over the same running server. `/api/state`, `/api/state/panels`, `/api/lanes`, `/api/genomes` and `/api/plugins` agree, HTML included, apart from the panels of decision 5.
- [x] **Step 2: Implement,** reusing the templates through `minijinja` and building all files into the program.
- [x] **Step 3:** Store settings, creating and switching stores, freezing, sync rescan. Failing test first for each.
- [x] **Step 4:** Refusals: no token, a foreign `Host`, a missing `X-Cymatix-Action`, a non-loopback `--host`.
- [x] **Step 5:** Without `--headless`, open the browser. `--tray` and `--native` print that the desktop app replaced them.
- [x] **Step 6:** Login services for systemd and launchd: `install-service`, `uninstall-service`, compared with Python's files in a made-up home.
- [x] **Step 7:** Run the dashboard in a browser on all pages, in light and dark. Commit `feat(rust): the launcher`.

### Task 8: The plugin design, and plugins that add things

**Files:** create the crate `cymatix-plugins`, `docs/plugins.md`, `examples/plugin/`; test `cymatix-plugins/tests/`

**Interfaces:** Produces `discover(&PluginsConfig, &Roots) -> Vec<Found>`; `verify(dir: &Path, keys: &[Key]) -> Result<Manifest, Refused>`; `Host::{start, call, status, stop}`. Protocol version 1:

| Part | Rule |
|---|---|
| Manifest | today's `plugin.json`, plus `"protocol": 1`, `"programs": {"windows-x64": "bin/x.exe", …}` instead of `entry`, and `"provides"`, a list of the parts below |
| Start | environment `CYMATIX_PLUGIN_TOKEN`, `CYMATIX_URL`, `CYMATIX_PLUGIN_DATA`; the plugin prints `CYMATIX_PLUGIN_READY {"port": N}` within 10 s |
| Calls | `POST http://127.0.0.1:N/v1/<part>` with the token as bearer, JSON both ways, 5 s limit |
| Parts for everyone | `status`, `menu`, `action`, `panels` (data, not HTML), `command`, and pages passed through under `/plugins/<name>/` |
| Parts that control access | `authenticate`, `authorize`, `retrieval_scope`, `ingest_policy`, `audit` (task 9) |

- [x] **Step 1:** Write `docs/plugins.md` and the example first, and show them to Max: this is the public contract, and Cymatix Pro builds on it.
- [x] **Step 2: Failing tests** for the signature rules, with every refusal in `tests/test_plugins_directory.py`: an extra file, a changed file, a link, a path that climbs out, a wrong key, no signature.
- [x] **Step 3: Failing tests** for running: no READY line, a crash (restart after 1, 2, 4 … 60 s), a hang, a call with a wrong token, a 10 MB answer (refused), a clean stop.
- [x] **Step 4: Implement,** and show the plugin's menu, status and panels in the launcher. Text from a plugin is always escaped.
- [x] **Step 5: Commit** `feat(rust): plugins as programs of their own`.

### Task 9: Plugins that control access

**Files:** modify `cymatix-server/src/protect.rs`, `routes/*.rs`, `cymatix-core` queries that take a scope; test `cymatix-server/tests/guards.rs`

**Interfaces:** Consumes `Protections` and `Host`. Produces `Scope { org_id, party_id, participant_id, allowed_acl_tags, allow_unattributed, denied_source_kinds, deny_all }` with `intersect`, applied in every store query and every read by id; `POST /admin/documents/delete` for hard deletes.

- [x] **Step 1: Failing test, for every route:** the example plugin set to refuse, to hang, to crash and to answer nonsense. Expected: only `/health` answers.
- [x] **Step 2: Failing tests for scopes,** with vectors recorded from Python's `QueryScope`: each field alone, two scopes combined, a conflict (nothing is visible). Checked on `/context`, `/context/packet`, `/context/expand`, `/genes/{id}`, `/fingerprint`, traces, the chat proxy and MCP.
- [x] **Step 3: Implement.** A document the scope hides looks the same as one that does not exist. The server waits for these plugins before it opens its port.
- [x] **Step 4:** Audit events hold no query and no document text. If they cannot be delivered, requests are refused.
- [x] **Step 5: Security review** of tasks 1, 8 and 9 together, by a fresh reviewer. Fix what it finds, then remove `refuse_guards`. Commit `feat(rust): plugins can control access`.

### Task 10: The Plugins page

**Files:** create `plugin_page.rs`, `commands/plugins.rs`; test `cymatix/tests/plugin_page.rs`

**Interfaces:** Produces the routes under `/api/plugin-manager/` and `cymatix-rs plugins list`. The keyring keeps its names: service `cymatix`, key `account-token`.

- [x] **Step 1: Failing tests** against a made-up account server: signing in, waiting, cancelling, an expired code; the catalog; installing, updating, removing; a bundle that is too large, unsigned, or has a path that climbs out.
- [x] **Step 2: Implement.** Without a usable keyring the page says so and stores nothing.
- [x] **Step 3:** A catalog entry without a program for this platform is shown but cannot be installed.
- [x] **Step 4: Commit** `feat(rust): the Plugins page`.

### Task 11: Archives, install script and update

**Files:** create `.github/workflows/rust-release.yml`, `scripts/install.{ps1,sh}`, `lifecycle/update.rs`, `commands/update.rs`; test `cymatix/tests/update.rs`, `scripts/smoke_install.py`

**Interfaces:** Produces archives `cymatix-<version>-<platform>` for Windows x64, macOS arm64 and x64, Linux x64 and arm64; `manifest.json` with their hashes, and `manifest.sig` (Ed25519); `cymatix-rs update [--check] [--version] [--yes] [--dry-run]`.

- [x] **Step 1:** The workflow builds all five on a manual run and keeps them as artifacts. It publishes nothing. Linux builds against an old enough glibc to run on Debian 12 and Ubuntu 22.04, and CI starts them there.
- [x] **Step 2: Failing tests** against a local release server: up to date; a newer version; a wrong hash; a wrong signature; an older version offered as new; the connection cut half way; no space; the new program does not answer.
- [x] **Step 3: Implement.** Download beside the program, check, rename the old file to `.old`, move the new one in, restart what ran, ask `/health` for the version, and put the old file back if that fails. Windows allows renaming a running program, so chats keep working.
- [x] **Step 4:** `update` says what to do instead when pip, pipx, uv or the desktop app installed it.
- [x] **Step 5:** The install scripts check the hash, write to a folder of the user and never ask for admin rights. `smoke_install.py` installs, serves, updates to a second build and checks the version, in CI on all three systems.
- [x] **Step 6:** A wheel that contains only the program, built and installed in CI, not uploaded.
- [x] **Step 7: Commit** `feat(rust): install and update`.

### Task 12: Uninstall

**Files:** create `lifecycle/{footprint,processes,uninstall}.rs`, `commands/uninstall.rs`; modify `scripts/smoke_uninstall.py`; test `cymatix/tests/uninstall.rs`

**Interfaces:** Consumes `Roots`, `find_entries`, `HOSTS`. Produces `collect(&Roots, &Config) -> Footprint { items }` with `Item { kind, label, paths, size, action: Remove | Keep | Manual, reason }`; `execute(&Footprint, …) -> Report`.

- [x] **Step 1:** Translate every case of `tests/test_lifecycle_*.py` and `tests/test_cli_uninstall.py`. In a made-up home, Python and Rust list the same items with the same action.
- [x] **Step 2: More cases:** what the Python version left behind (its entries, services, shortcuts and running servers); a second install, Python or Rust, whose things stay; the `.old` file and the new install folder.
- [x] **Step 3: Implement.** Stores, traces, vault and settings stay unless `--delete-data` names them. Links are not followed. Unknown files in `~/.cymatix` stay.
- [x] **Step 4:** The program cannot delete itself on Windows while it runs. It prints the one command that does, as Python does for pip.
- [x] **Step 5:** `smoke_uninstall.py --rust BIN` runs in CI on all three systems, also after a Python install. Commit `feat(rust): uninstall`.

### Task 13: The desktop app runs on it

**Files:** modify `desktop/src/{sidecar,mcp,main,diagnostics}.js`, `desktop/electron-builder.yml`, `.github/workflows/desktop.yml`; remove `desktop/engine/`; test `desktop/test/*.test.js`, `scripts/smoke_desktop.py`

**Interfaces:** Consumes the `launcher` command and `mcp install --server-command`. Packaged: `resources/engine/cymatix-rs[.exe]`.

- [x] **Step 1: Failing unit tests** for the new command lines, packaged and in development.
- [x] **Step 2:** Swap the bundle. The app keeps its user data folder, settings and stores.
- [x] **Step 3:** From section 7 of the uninstall design: the Windows uninstaller asks about stores and is skipped during an update; a "Remove Cymatix from this computer" item on macOS and Linux; an update feed of its own, `desktop-latest`; downloading in the background, then asking.
- [x] **Step 4:** `smoke_desktop.py` in CI: install the packaged app, wait for the dashboard, ingest a file, ask a question, connect a chat in a made-up home, update to a second build, uninstall, list what is left. On Windows and Linux. macOS starts the app without installing it, until it is signed (#477).
- [x] **Step 5: Commit** `feat(desktop): the engine is one Rust program`. Merging it waits for decision 3.

### Task 14: Prove it, and write it down

- [x] **Step 1:** All checks of phases 1 to 3 again, on the final program: goldens, write, ingest, traces, MCP, and the board of 7,039 questions.
- [x] **Step 2:** On a clean Windows, macOS and Linux machine **without Python**: install, ingest, ask, connect a chat, open the dashboard, update, uninstall. In CI, with a screen recording of the desktop app kept as an artifact. *(Done: Linux in a sandbox, `scripts/smoke_without_python.py`; pictures of the window instead of a recording. The desktop app went the whole way on Windows and Linux. macOS installs no updates without a certificate, so there only the start was tested.)*
- [x] **Step 3:** Size of the program, start time and memory, beside the Python bundle's.
- [x] **Step 4:** `ACCEPTED_DIFFERENCES.md`, the wiki, `CHANGELOG.md` and a list of what phase 5 has to do.
- [x] **Step 5: Commit** `docs: Rust runs the machine`.

---

## Order

1 and 2 first. After that 3, 4 and 5 are independent of each other. 6 and 7 need 2. 8 needs 7, 9 needs 1 and 8, 10 needs 8. 11 can start any time; 12 needs 5; 13 needs 7, 11 and 12.

## What only Max can do

| When | What |
|---|---|
| Task 8, step 1 | Look at the plugin contract before Cymatix Pro is built on it |
| Before phase 5 | Create the release signing key; decide who rewrites Cymatix Pro's plugin, and when; signing certificates (#477) |

The seven-day trial does not have to end first. If it turns up a problem in the engine, that is fixed before the next task here.

## After this phase

Phase 5 deletes the Python package, renames the program to `cymatix`, moves it to port 11437, rewrites the wiki and releases it. It gets its own plan. What it has to deal with, as found in this phase:

- **The program:** the name `cymatix-rs` and its port 11442 in the program, the install scripts and the desktop app. An
  installed `cymatix-rs` has to update into `cymatix`, and `uninstall` has to know both.
- **The packages:** `pyproject.toml` and `publish.yml` build Python. They have to publish the five wheels that
  `scripts/rust_release.py` makes. The manifests for Claude Code, Codex, Gemini CLI and Antigravity start
  `python -m cymatix_context.mcp_server`.
- **The answer key:** the parity scripts run Python beside Rust. Afterwards they can only compare with what is recorded
  under `tests/parity/`, or with the tagged last Python tree.
- **The bench:** 125 files under `benchmarks/` and 82 under `scripts/` name `cymatix_context`. So does the generator of
  `docs/config-reference.md`, and `scripts/wiki_drift.py` reads its defaults.
- **CI:** five of the six checks that `beta` requires test the Python package. The rule for the branch changes with them.
- **The kernels:** `native/` becomes a part of `cymatix-core`, and its Python binding goes.
- **Not carried over:** see "Not there" in `rust/ACCEPTED_DIFFERENCES.md`. Each needs a yes, among them OKF import.
- **Max decides:** the two oddities copied from Python (end of the same file), the keys and the environment `release`
  that updates need (`desktop/README.md`, "Release"), and signing certificates (#477).
- **Cymatix Pro** has to run on the new plugins before the desktop app is released.
