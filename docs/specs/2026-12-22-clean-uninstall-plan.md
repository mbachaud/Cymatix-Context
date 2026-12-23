# Clean uninstall (PR 1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `cymatix uninstall` and `cymatix mcp remove` take Cymatix off a machine without losing user data or touching anything that isn't ours.

**Architecture:** A read-only footprint lists every item with an action (`stop`, `remove`, `keep`, `manual`). The uninstaller shows that list, carries it out, then builds it again to check the result. All locations come from one `Roots` object, so tests never reach the real machine.

**Tech Stack:** Python 3.11+, standard library, pytest. `psutil`, `platformdirs` and `keyring` are used when present.

**Spec:** [2026-12-22-clean-uninstall-update-design.md](2026-12-22-clean-uninstall-update-design.md), sections 4, 5 and 8. Updating (PR 2) and the desktop app (PR 3) get their own plans.

## Global Constraints

- Works from a plain `pip install cymatix-context`. Never import an optional extra at module level.
- Knowledge stores, sidecars, packet traces, vault exports and `cymatix.toml` are kept unless `--delete-data` is given.
- `~/.cymatix` is cleaned by known name, never as a whole folder. Links are not followed.
- "Could not check" is always shown and never treated as "nothing there".
- `cymatix uninstall` never removes its own package, and never runs Docker or NSSM.
- `uninstall-service` keeps its current behaviour.
- Path constants stay in the module that writes them. Import them; don't copy them.
- Every subprocess call has a timeout and `creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)`.
- **Never run a real `cymatix uninstall` on the development host.** It has live lanes and stores. Use `--dry-run`, or CI (Task 7).
- Test first. Commits carry no co-author trailer. The PR targets `beta`.
- Python for all commands: `F:/Projects/cymatix-context/.venv/Scripts/python.exe`, written `$PY` below, run from this worktree.

## Review Focus

1. **A non-default lane has vault exports** in `~/.cymatix/lanes/<lane>/vault`. They survive. (Task 4)
2. **The user put their own file in `~/.cymatix/launcher`**, such as a start script. It survives and is reported. (Task 4)
3. **A chat host rewrites its config between listing and removal.** Removal reads the file again, so the host's change is kept. (Task 2)
4. **The command runs from inside a Cymatix process tree.** It never stops itself or a parent. (Task 3)
5. **A chat host restarts its MCP process** before its entry is gone. A second stop pass catches it. (Task 6)

## Files

| File | Responsibility |
|---|---|
| `cymatix_context/lifecycle/__init__.py` | empty |
| `cymatix_context/lifecycle/roots.py` | every machine location, in one injectable object |
| `cymatix_context/lifecycle/install_kind.py` | which kind of install is running |
| `cymatix_context/lifecycle/mcp_entries.py` | find, remove and record MCP entries |
| `cymatix_context/lifecycle/processes.py` | find, attribute and stop processes |
| `cymatix_context/lifecycle/footprint.py` | list items and their actions |
| `cymatix_context/lifecycle/uninstall.py` | run the list, then check it |
| `cymatix_context/cli/cmd_uninstall.py` | flags, prompts, output |
| `cymatix_context/cli/cmd_mcp.py`, `dispatcher.py` | `mcp remove`, target recording, registration |
| `cymatix_context/store_settings.py`, `launcher/genome_registry.py` | shared list of a store's companion files |
| `tests/lifecycle_helpers.py`, `tests/test_lifecycle_*.py`, `tests/test_cli_uninstall.py` | tests |
| `scripts/smoke_uninstall.py`, `.github/workflows/ci.yml` | real run on throwaway machines |

---

### Task 1: Roots and install kind

**Files:** Create `lifecycle/__init__.py`, `roots.py`, `install_kind.py`, `tests/lifecycle_helpers.py`, `tests/test_lifecycle_roots.py`

**Interfaces — produces:**

```python
@dataclass(frozen=True)
class Roots:
    home: Path                 # ~
    state: Path                # ~/.cymatix
    launcher_state: Path       # $CYMATIX_LAUNCHER_STATE_DIR or state/launcher
    plugin_dir: Path           # default plugin folder
    observability: Path        # telemetry data and logs
    native_otel: Path          # tools/native-otel
    shortcut_dirs: tuple[Path, ...]   # Desktop, Start Menu; () off Windows
    desktop_app_dirs: tuple[Path, ...]  # default desktop-app install folders
    prefix: Path               # sys.prefix
    package_root: Path         # parent of the cymatix_context package
    cwd: Path
    platform: str              # as installer.current_platform()
    appdata: Optional[str]

def real_roots() -> Roots

class InstallKind(str, Enum): PIP, PIPX, UV_TOOL, EDITABLE, DESKTOP
def detect(*, prefix: Path, frozen: bool, direct_url: Optional[str]) -> InstallKind
def detect_current() -> InstallKind
def removal_command(kind: InstallKind, python: str) -> str

# tests/lifecycle_helpers.py
def make_roots(tmp_path: Path, **overrides) -> Roots   # everything under tmp_path
@pytest.fixture(autouse=True) no_real_machine          # imported by each lifecycle test module
```

`no_real_machine` patches `roots.real_roots`, `processes.iter_processes` and `processes.kill` (with `raising=False` until Task 3) to raise `AssertionError("test reached the real machine")`.

- [ ] **Step 1: Prove which code is under test.** Run `$PY -c "import cymatix_context; print(cymatix_context.__file__)"`. It must print a path inside this worktree, because the shared environment is an editable install of the main checkout.
- [ ] **Step 2: Write the failing tests**

```python
def test_detect(tmp_path):
    d = partial(detect, frozen=False, direct_url=None)
    assert d(prefix=tmp_path) is InstallKind.PIP
    assert detect(prefix=tmp_path, frozen=True, direct_url=None) is InstallKind.DESKTOP
    assert detect(prefix=tmp_path, frozen=False,
                  direct_url='{"dir_info": {"editable": true}}') is InstallKind.EDITABLE
    (tmp_path / "pipx_metadata.json").touch()
    assert d(prefix=tmp_path) is InstallKind.PIPX

def test_detect_uv_tool(tmp_path):
    (tmp_path / "uv-receipt.toml").touch()
    assert detect(prefix=tmp_path, frozen=False, direct_url=None) is InstallKind.UV_TOOL

def test_malformed_direct_url_is_pip(tmp_path):
    assert detect(prefix=tmp_path, frozen=False, direct_url="{nope") is InstallKind.PIP

def test_removal_commands():
    assert removal_command(InstallKind.PIP, "/v/python") == '"/v/python" -m pip uninstall cymatix-context'
    assert removal_command(InstallKind.PIPX, "x") == "pipx uninstall cymatix-context"
    assert removal_command(InstallKind.UV_TOOL, "x") == "uv tool uninstall cymatix-context"

def test_user_dirs_match_platformdirs():
    platformdirs = pytest.importorskip("platformdirs")
    assert user_data_dir_fallback("cymatix-context", doubled=False) == Path(
        platformdirs.user_data_dir("cymatix-context", appauthor=False))
    assert user_data_dir_fallback("cymatix", doubled=True) == Path(platformdirs.user_data_dir("cymatix"))
```

- [ ] **Step 3: Run** `$PY -m pytest tests/test_lifecycle_roots.py -v`. Expected: import errors.
- [ ] **Step 4: Implement.** Use `loader._default_plugin_dir()` and `observability_paths.state_dir()`. When `platformdirs` is missing, use `roots.user_data_dir_fallback(app: str, *, doubled: bool) -> Path`; `doubled` is the Windows-only repeated folder name. EDITABLE uses the pip removal command. DESKTOP returns `"Uninstall Cymatix from your system's app settings"`. Read Windows shortcut folders with `[Environment]::GetFolderPath`, since users redirect the Desktop.
- [ ] **Step 5: Run again.** Expected: all pass.
- [ ] **Step 6: Commit** `feat(lifecycle): locations and install kind`

### Task 2: Find, remove and record MCP entries

**Files:** Create `lifecycle/mcp_entries.py`, `tests/test_lifecycle_mcp_entries.py`. Modify `cli/cmd_mcp.py`, `tests/test_cli_mcp_install.py`.

**Interfaces**
- Consumes: `Roots`; from `cmd_mcp`: `_TARGETS`, `_CONTAINER_KEY`, `_HOST_FORMAT`, `target_path`, `_load_existing`, `_write_atomic`.
- Produces:

```python
@dataclass(frozen=True)
class McpEntry:
    host: str; path: Path; name: str
    owner: str            # "pip" | "desktop" | "other" | "unrecognized"

@dataclass(frozen=True)
class RemoveResult:
    ok: bool; message: str; backup: Optional[Path] = None

def entry_owner(entry: object, prefix: Path) -> str
def find_entries(roots, workspaces: Sequence[Path] = ()) -> tuple[list[McpEntry], list[str]]  # entries, problems
def remove_entry(entry: McpEntry) -> RemoveResult
def cut_toml_table(text: str, path: tuple[str, ...]) -> str      # raises ValueError if it can't
def record_target(state: Path, host: str, path: Path) -> None
def recorded_targets(state: Path) -> list[tuple[str, Path]]
def backups_of(path: Path) -> list[Path]
```

Rules:
- Names match `^cymatix-context(-[A-Za-z0-9_-]+)?$`, only directly in the host's server table.
- Owner, checked in this order:
  1. program is `cymatix-engine` → `desktop`
  2. absolute program path outside `prefix` that runs a `cymatix_context` module → `other`
  3. runs a `cymatix_context` module or a `cymatix*` script, or has a loopback `url` → `pip`
  4. otherwise → `unrecognized`
- Look at every user and workspace path in `_TARGETS`, plus Claude Desktop, `roots.cwd`, `workspaces` and `recorded_targets`. Skip duplicates.
- `cut_toml_table`: parse each header line with `tomllib` to get its key path. Cut from a header at or under `path` to the next header outside it. Comments directly above that next header stay. Then parse the result: it must equal the original minus that key (an absent container equals an empty one), or raise `ValueError`.
- `remove_entry` reads the file again. If the entry is already gone, that is `ok=True` with no write.

- [ ] **Step 1: Write the failing tests**

```python
HOST_SCOPES = [(h, s) for h, scopes in cmd_mcp._TARGETS.items()
               for s in (scopes or {"user": ""})]

@pytest.mark.parametrize("host,scope", HOST_SCOPES)
def test_install_then_remove_restores_every_host(tmp_path, host, scope):
    # Seed the file with another server and a top-level key, run `mcp install`,
    # then find_entries + remove_entry.
    assert parsed_after == parsed_before
    assert result.ok and result.backup.exists()

CODEX = '''# my notes
model = "x"

[mcp_servers.cymatix-context]
command = "python"
args = ["-m", "cymatix_context.mcp_server"]
[mcp_servers.cymatix-context.env]
A = "1"
[mcp_servers.cymatix-context.tools.cymatix_health]
approval = "auto"

# keep this comment
[mcp_servers.other]
command = "y"
[projects.'f:\\projects\\cymatix-context']
trust = true
'''
def test_toml_cut_keeps_comments_and_neighbours():
    out = cut_toml_table(CODEX, ("mcp_servers", "cymatix-context"))
    assert out == CODEX[:CODEX.index("[mcp_servers.cymatix-context]")] + CODEX[CODEX.index("# keep this"):]

def test_toml_inline_table_is_refused():
    with pytest.raises(ValueError):
        cut_toml_table('mcp_servers = { cymatix-context = { command = "python" } }\n',
                       ("mcp_servers", "cymatix-context"))

def test_lane_entry_is_separate():
    # Cutting cymatix-context leaves [mcp_servers.cymatix-context-bench].

@pytest.mark.parametrize("entry,owner", [
    ({"command": "python", "args": ["-m", "cymatix_context.mcp_server"]}, "pip"),
    ({"command": "cmd", "args": ["/c", "python", "-m", "cymatix_context.mcp_server"]}, "pip"),
    ({"command": "C:/Apps/Cymatix/cymatix-engine.exe", "args": ["mcp"]}, "desktop"),
    ({"url": "http://127.0.0.1:11441/mcp"}, "pip"),
    ({"url": "https://example.com/mcp"}, "unrecognized"),
    ({"command": "node", "args": ["mine.js"]}, "unrecognized"),
    ("not a table", "unrecognized"),
])
def test_entry_owner(tmp_path, entry, owner):
    assert entry_owner(entry, tmp_path) == owner

def test_absolute_python_outside_prefix_is_other(tmp_path): ...  # asserts == "other"
def test_host_change_after_listing_is_kept(tmp_path): ...        # add a key after find; key survives remove
def test_unreadable_config_is_untouched(tmp_path): ...           # bytes equal; path is in problems
def test_other_mentions_are_ignored(tmp_path): ...               # skillUsage["cymatix-context"] survives
def test_recorded_workspace_target_is_found(tmp_path): ...       # install in ws, find with no workspaces given
def test_install_dry_run_records_nothing(tmp_path): ...          # no mcp_targets.json
```

- [ ] **Step 2: Run** `$PY -m pytest tests/test_lifecycle_mcp_entries.py -v`. Expected: import errors.
- [ ] **Step 3: Implement.** After a successful write, `_cmd_install` calls `record_target(home / ".cymatix", host, path)`. It uses the `--home` override. If recording fails, warn on stderr and still exit 0. The file is `mcp_targets.json`, a list of `{"host", "path"}` without duplicates, written atomically.
- [ ] **Step 4: Add `cymatix mcp remove`, tests first**, in `tests/test_cli_mcp_install.py`:
  - needs exactly one of `--host` or `--all`, otherwise exit 2;
  - without `--lane`, removes every Cymatix entry in that host; with it, only `entry_name(lane)`, even if the lane is no longer configured;
  - without `--scope`, checks both scopes;
  - removes `pip`, `desktop` and `other` entries, because the user named them; keeps `unrecognized` and says so;
  - `--dry-run` prints `would remove <name> from <path>` and changes nothing;
  - nothing found prints `no Cymatix entries found` and exits 0; a refused file exits 1.
- [ ] **Step 5: Run** both test files. Expected: all pass, including every existing install test.
- [ ] **Step 6: Commit** `feat(mcp): add cymatix mcp remove`

### Task 3: Find and stop processes

**Files:** Create `lifecycle/processes.py`, `tests/test_lifecycle_processes.py`

**Interfaces — produces:**

```python
@dataclass(frozen=True)
class RawProc:
    pid: int; ppid: Optional[int]; exe: str; cmdline: tuple[str, ...]

@dataclass(frozen=True)
class CymatixProc:
    pid: int
    kind: str      # "launcher" | "server" | "mcp" | "telemetry"
    owner: str     # "this" | "other" | "unknown"

def iter_processes() -> Optional[list[RawProc]]      # None without psutil
def classify(p: RawProc, native_otel: Path) -> Optional[str]
def find(roots: Roots, ports: Sequence[int], *, procs=None, own_pid: Optional[int] = None,
         health=probe_health) -> list[CymatixProc]
def probe_health(port: int) -> Optional[int]         # pid; 2 s timeout, loopback only
def kill(pid: int) -> None
def stop(proc: CymatixProc, *, timeout: float = 10.0) -> Optional[str]   # None, or why it failed
```

A process is owned by this install if it, or any parent, has a program or path argument inside `roots.prefix` or `roots.package_root`. Checking parents matters twice: a Windows virtual environment re-launches the base Python, and a lane may run a different engine folder.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("cmd,kind", [
    (("python", "-m", "uvicorn", "cymatix_context._asgi:app"), "server"),
    (("C:/v/Scripts/cymatix-server.exe",), "server"),
    (("C:/v/Scripts/cymatix-launcher.exe",), "launcher"),
    (("cymatix-engine.exe", "launcher", "--headless"), "launcher"),
    (("cymatix-engine.exe", "mcp"), "mcp"),
    (("python", "-m", "cymatix_context.mcp_server"), "mcp"),
    (("code.exe", "F:/Projects/cymatix-context"), None),
    (("python", "-m", "pytest", "tests/test_cymatix_context.py"), None),
])
def test_classify(...)

def test_child_of_our_launcher_is_ours(): ...      # base-python exe, parent in prefix -> "this"
def test_other_environment_is_other(): ...
def test_never_lists_itself_or_parents(): ...      # own_pid and all of its ancestors absent
def test_without_psutil_uses_health(): ...         # procs None, health -> 42: [CymatixProc(42, "server", "unknown")]
def test_stop_reports_a_survivor(): ...            # fake pid still alive -> message names the pid
def test_stop_of_a_dead_pid_is_success(): ...
def test_reused_pid_is_not_killed(): ...           # command line changed since find -> no kill call
```

- [ ] **Step 2: Run** the file. Expected: import errors.
- [ ] **Step 3: Implement.** Windows: `taskkill /T /F /PID`. POSIX: SIGTERM, then SIGKILL after 3 seconds, to that pid and its children only. Before killing, check the pid still has the same command line; without `psutil`, check `/health` still reports it. Don't signal the process group; a server started from a shell may share one.
- [ ] **Step 4: Run again.** Expected: all pass.
- [ ] **Step 5: Commit** `feat(lifecycle): find and stop Cymatix processes`

### Task 4: Footprint of files and data

**Files:** Create `lifecycle/footprint.py`, `tests/test_lifecycle_footprint.py`. Modify `store_settings.py`, `launcher/genome_registry.py`.

**Interfaces**
- Consumes: Tasks 1 to 3.
- Produces:

```python
@dataclass(frozen=True)
class Item:
    kind: str          # process service mcp shortcut plugins account telemetry state store vault config install package leftover
    label: str         # text for the user
    action: str        # "stop" | "remove" | "keep" | "manual" | "unchecked"
    paths: tuple[Path, ...] = ()
    size: int = 0
    reason: str = ""
    ref: object = None  # McpEntry or CymatixProc
    blocking: bool = False  # an "unchecked" item we have evidence for: exit 1

@dataclass
class Footprint:
    items: list[Item]
    other_install: Optional[str]       # why shared state is kept, or None

def collect(roots: Roots, *, config: CymatixConfig, kind: InstallKind, delete_data: bool = False,
            workspaces: Sequence[Path] = (), procs=None, token_store=None,
            shortcut_target=read_shortcut_target) -> Footprint

# store_settings.py
def store_companions(db_path: Path) -> list[Path]   # existing sidecars, -wal, -shm, -journal
```

`measure_sidecar_bytes` switches to `store_companions`; its existing tests must stay green.

What is removable in shared state:

| Place | Removed by name |
|---|---|
| `~/.cymatix` | `mem_sync_state.json`, `mcp_targets.json` |
| `launcher_state` | `state.json`, `*-state.json`, `*.log`, `*.log.<n>`, the genome-selection file |
| `shared`, `lanes/<lane>/shared` | `inbox`, `outbox`, `signals` |
| plugin folder, and its staging folder | whole folder, default location only |
| `observability` | whole folder |
| `native_otel` | the five service folders in `observability_paths._BINARY_LAYOUT` |

Everything else there is `keep` with reason `not recognised`. `vault`, `lanes/<lane>/vault` and `bench` results are `keep`. Parent folders are removed only when empty.

- [ ] **Step 1: Write the failing tests**

```python
def test_default_keeps_all_user_data(tmp_path): ...
    # keep: store + companions, traces, vault, lanes/staging/vault, bench, cymatix.toml
def test_unknown_file_in_launcher_state_is_kept(tmp_path): ...    # start-mine.bat -> keep, "not recognised"
def test_known_state_is_removed_by_name(tmp_path): ...
def test_delete_data_lists_config_lanes_and_selection(tmp_path): ...
    # stores from [genome], [[lanes]] and the saved selection, traces, default and lane vaults -> remove
def test_delete_data_leaves_neighbours(tmp_path): ...             # notes.txt beside genome.db -> not in any remove item
def test_delete_data_skips_links_and_memory(tmp_path): ...        # linked store -> keep, reason "is a link"; ":memory:" -> no item
def test_sync_roots_are_never_listed(tmp_path): ...
def test_custom_plugin_dir_is_kept(tmp_path): ...                 # [plugins] dir set
def test_custom_vault_is_kept_even_with_delete_data(tmp_path): ...
def test_other_install_keeps_shared_state(tmp_path): ...
    # engine entry whose program exists: other_install set; state, plugins, account, telemetry data -> keep;
    # its entry and processes -> keep
def test_stale_desktop_data_is_not_an_install(tmp_path): ...      # only the user-data folder left -> other_install None
def test_shortcut_needs_our_target(tmp_path): ...                 # ours -> remove; elsewhere or unreadable -> keep
def test_token_without_keyring(tmp_path): ...
    # "unchecked" either way; blocking is False with no plugin folder, True with one
def test_service_items(tmp_path, platform): ...                   # linux/darwin file -> remove; NSSM present -> manual
def test_docker_and_helix_are_manual(tmp_path): ...               # "docker compose ... down -v"; ~/.helix -> manual
def test_config_backups_are_kept(tmp_path): ...
def test_package_line_is_last(tmp_path): ...                      # items[-1].kind == "package", action "manual"
```

- [ ] **Step 2: Run** the file. Expected: import errors.
- [ ] **Step 3: Implement.** Sizes never follow links. Entries of owner `desktop` are ours when `kind` is DESKTOP and `keep` otherwise; `pip` entries are the reverse; `other` and `unrecognized` are always `keep`. A server of owner `unknown` is `stop`, unless another install is present; then it is `keep`. Detect NSSM with `sc query CymatixLauncher`. Another install means: a desktop entry whose program exists, a process with owner `other`, or an engine in `desktop_app_dirs`. From a desktop install, `shutil.which("cymatix")` counts too.
- [ ] **Step 4: Run** the file plus `$PY -m pytest tests -k "genome_registry or sidecar or store_settings"`. Expected: all pass, with more than zero collected.
- [ ] **Step 5: Commit** `feat(lifecycle): list what Cymatix has on the machine`

### Task 5: Carry out the plan

**Files:** Create `lifecycle/uninstall.py`, `tests/test_lifecycle_uninstall.py`

**Interfaces**
- Consumes: `Footprint`, `Item`, `remove_entry`, `processes.stop`, `KeyringTokenStore`.
- Produces:

```python
@dataclass
class Report:
    done: list[str]; failed: list[str]; kept: list[Item]; manual: list[Item]; unchecked: list[Item]
    def exit_code(self) -> int

def execute(fp: Footprint, *, recollect: Callable[[], Footprint], stop=processes.stop,
            token_store=None, run=subprocess.run, on_step: Callable[[str], None] = print) -> Report
```

Order: service, launcher, server, telemetry, MCP process, MCP entries, **MCP processes again**, shortcuts, plugins, account, telemetry files, state, data, then `recollect()`.

- [ ] **Step 1: Write the failing tests**

```python
def test_order(tmp_path): ...                       # recorded calls match the order above
def test_failed_stop_protects_its_files(tmp_path): ...
    # server fails to stop -> state and store untouched; telemetry fails -> telemetry files untouched;
    # MCP entries are still removed; exit_code() == 1
def test_respawned_mcp_process_is_stopped(tmp_path): ...
def test_locked_file_is_reported_and_the_rest_goes(tmp_path): ...
def test_leftover_after_recollect_fails(tmp_path): ...            # path named in failed, exit 1
def test_unchecked_token(tmp_path): ...             # blocking=False -> 0; blocking=True -> 1
def test_token_and_email_are_both_deleted(tmp_path): ...
def test_removal_does_not_follow_links(tmp_path): ...             # link goes, its target's contents stay
def test_link_swapped_in_after_listing(tmp_path): ...             # refused, target intact
def test_second_run_is_clean(tmp_path): ...         # no stop/remove items, exit 0
def test_service_commands(platform, command): ...
    # linux:  systemctl --user disable --now cymatix-launcher.service, then daemon-reload
    # darwin: launchctl unload <plist>, before the file is deleted
```

- [ ] **Step 2: Run** the file. Expected: import errors.
- [ ] **Step 3: Implement.** Each item is its own step: catch `OSError`, record it, go on.
- [ ] **Step 4: Run again.** Expected: all pass.
- [ ] **Step 5: Commit** `feat(lifecycle): carry out and check an uninstall`

### Task 6: The `cymatix uninstall` command and docs

**Files:** Create `cli/cmd_uninstall.py`, `tests/test_cli_uninstall.py`. Modify `cli/dispatcher.py` (parser, `BUILTIN_COMMANDS`, `_resolve`), `docs/SETUP.md`, `wiki/CLI.md`, `wiki/Getting-Started.md`, `CLAUDE.md`, `CHANGELOG.md`, `deploy/windows/setup-cymatix.ps1` (its closing "To remove" line).

**Interfaces — produces:** `run(argv: list[str]) -> int`

| Situation | Result |
|---|---|
| `--dry-run` | prints the plan, changes nothing, exit 0 |
| no terminal, no `--yes` | prints the plan and `pass --yes to go ahead`, exit 2 |
| answer other than `y` or `yes` | `Nothing changed.`, exit 1 |
| `--delete-data` | also asks: `Type delete to permanently delete the data listed above:` |
| `--delete-data --yes` | no questions |
| `--json` without `--dry-run` or `--yes` | exit 2 |

The plan uses the layout in spec section 5. When stores are listed, or none are found, it adds: `Stores created from other folders are not listed.` It also says an idle second virtual environment can't be detected.

- [ ] **Step 1: Write the failing tests:** one per table row, plus:

```python
def test_plan_layout(capsys): ...            # headings in order: Stop, Remove, Keep, Do yourself
def test_wrong_delete_word_changes_nothing(): ...       # "yes" at the delete prompt -> nothing removed at all
def test_yes_alone_never_deletes_data(): ...
def test_ctrl_c_and_eof_at_the_prompt_change_nothing(): ...
def test_malformed_config_blocks_delete_data(): ...     # config_source()["status"] == "malformed" -> exit 1, message
def test_json_shape(): ...                   # {"items": [{"kind","label","action","paths","size","reason", "blocking"}], "other_install"}
def test_help_does_not_import_the_store(): ...          # subprocess; knowledge_store not in sys.modules
```

- [ ] **Step 2: Run** the file. Expected: failures.
- [ ] **Step 3: Implement**, then run `$PY -m pytest tests/test_cli_uninstall.py tests/test_cli_dispatcher.py tests/test_cli_plugins.py -v`. Expected: all pass.
- [ ] **Step 4: Update the docs.** Replace the uninstall section of `docs/SETUP.md`. State that `~/.cymatix/vault` holds user data and drop the `rm -rf ~/.cymatix` advice. Follow the `wiki-sync` skill for the wiki pages.
- [ ] **Step 5: Check** `$PY -m cymatix_context.cli uninstall --dry-run` on this host. Every item must be correct, and no store, vault or `start-cymatix-desktop.bat` may be under Remove. Read it with Max before going further.
- [ ] **Step 6: Commit** `feat(cli): add cymatix uninstall`

### Task 7: Real run on throwaway machines, full suite, PR

**Files:** Create `scripts/smoke_uninstall.py`. Modify `.github/workflows/ci.yml`.

- [ ] **Step 1: Write the smoke script.** It refuses to run unless `CI=true`. In a fresh virtual environment it:
  1. installs the package plain, then again with `[launcher]`;
  2. ingests one file, runs `mcp install` for Claude Code and Codex, and starts `cymatix-server`;
  3. runs `cymatix uninstall --yes`;
  4. asserts: server gone, entries gone, state gone, store still opens with its document, exit 0;
  5. runs it again and asserts exit 0 with nothing to do;
  6. runs `--delete-data --yes` and asserts the store is gone;
  7. runs the printed package command and prints any `cymatix` path left in the home folder.
- [ ] **Step 2: Add it** as a step to `test-linux` and `test-windows`.
- [ ] **Step 3: Run the full suite:** `$PY -m pytest tests/ -m "not live" -q > suite.log 2>&1; echo $?`. Expected: 0, with about 5,900 tests or more collected. Don't commit the log.
- [ ] **Step 4: Check** `$PY scripts/wiki_drift.py` and `git diff --stat origin/beta`. Only planned files may appear.
- [ ] **Step 5: Commit** `ci: exercise a real uninstall on Linux and Windows`
- [ ] **Step 6: Ask Max before pushing.** Then open the PR against `beta`, and fix what the smoke run finds.

---

## Calls made in this plan

- Benchmark results in `~/.cymatix/bench` are kept, and stay kept with `--delete-data`. The spec didn't say.
- A vault or plugin folder the user moved to a custom path is always kept.
- `cymatix mcp remove` without `--lane` removes every Cymatix entry in the host, not only the main one.
- A malformed `cymatix.toml` blocks `--delete-data`, because the defaults could name the wrong store.
- The real run happens in CI. The spec asked for throwaway machines, and CI runners are that.
- If PR #636 merges first, its new hosts are covered by the table-driven test. Its skill and plugin folders need one more item kind in Task 4.
