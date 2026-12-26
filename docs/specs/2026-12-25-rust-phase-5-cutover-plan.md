# Rust phase 5: the cutover. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Status:** approved by Max on 2026-12-25, with the recommended decisions. Tasks 1 to 3 are under way. Task 4 waits for the end of the trial, and the release needs a yes of its own.

**Goal:** Cymatix is one Rust program called `cymatix`, released as v0.16.0. The Python package is gone from the repository.

**Architecture:** The order keeps a way back for as long as possible. First Python's answers are recorded, then the program gets its final name, and only then is Python deleted. The release comes last and needs its own yes.

**Tech Stack:** no new libraries. Python stays only as a tool: benchmark scripts, test drivers and the wiki generator, none of which import the package.

**Spec:** [2026-12-23-rust-rewrite-design.md](2026-12-23-rust-rewrite-design.md), sections 5, 6, 8 and 9. What phase 4 left is listed in [2026-12-24-rust-phase-4-machine-plan.md](2026-12-24-rust-phase-4-machine-plan.md), "After this phase".

## Where we start

- On 13,095 questions in 24 stores Rust gives Python's answers, text included (`BASELINES.md`, row `2026-12-25-rust-machine`).
- It installs, updates and uninstalls without Python on Linux, and the desktop app does on Windows and Linux. On macOS only its start was tested.
- To delete: about 83,000 lines of Python in 259 files of the package, and most of the 113,000 lines of its tests.
- 126 scripts under `benchmarks/` and `scripts/` import the package. The five CI checks that test it are required for `beta`.

## Decisions for Max

1. **The version is v0.16.0** (recommended). Old commands, imports and plugins end with it, which is too much for 0.15.1.
2. **When.** Tasks 1 to 3 can start on your yes. Task 4 deletes Python and waits for the end of the trial on 2026-12-31 and for GitHub's compute, as CI is rebuilt there. The release is a separate yes.
3. **What Python can do and Rust cannot goes too** (recommended): OKF import, the Obsidian vault export, `[mem_sync]`, sharded stores, the Bench page, the System One judge, and retrieval switches that ship off. All stay available in v0.15.0. Whatever somebody misses is built in Rust then. If you use one of them yourself, name it now.
4. **Chats connected by the Python version stop working after `pip install -U`,** because their entry starts Python code that is no longer there. Recommended: the release notes say to run `cymatix mcp install` once, and `cymatix status` names such entries. The alternative is a few lines of Python in the package that start the program. That would keep Python in it for a handful of users.
5. **Answers do not change in v0.16.0** (recommended). The two oddities copied from Python are fixed in v0.16.1, each with its own comparison: saved chats are stored where no search finds them, and `/context/refresh-plan` ignores two settings.
6. **The desktop app is not part of v0.16.0** (recommended). It follows on its own once Cymatix Pro runs on the new plugins.

## What only Max can do

| Before | What | Why |
|---|---|---|
| Task 6 | Create the release key and the GitHub environment `release` (I prepare the exact steps) | A program built without the key can never update itself. This has to come before the first release |
| Task 4 | Agree to new required checks for `beta` | The present ones test Python |
| Task 8 | Say yes to the release, and to PyPI | Neither can be taken back |
| Later | Signing certificates (#477) | Until then Windows and macOS warn about the download |

## Global constraints

- An existing store opens without conversion, and v0.15.0 can still open it afterwards.
- Every task is a PR into `beta`. A failed check stops the merge.
- `v0.15.x` fixes, if one is needed, are made from `master`, which keeps Python until the release.
- The name `cymatix-rs` was never released. It needs no alias, but uninstall has to know it.
- Nothing is deleted that is not in the tag `tombstone/python-engine`.
- On Max's computer no real uninstall, and nothing touches port 11437 before task 9.

## Review focus

- Somebody has the Python version and the new program on the `PATH` at the same time, and `cymatix` starts the wrong one.
- `pip install -U` while the Python server runs and holds its files, on Windows.
- `cymatix uninstall` on a computer that had Python Cymatix, `cymatix-rs` from source, and the new program.
- A `cymatix.toml` that has only keys of removed features: it loads, and each key is named once.
- A store written by v0.13 or v0.14, with vectors of removed encoders in it.

---

### Task 1: Record the answer key

**Files:** create `scripts/parity/record_board.py`, `scripts/parity/recorded.py`, `tests/parity/ANSWER_KEY.md`; change `scripts/parity/board.py` and the checks.

- [x] **Step 1:** Fix the last Python tree: the head of `beta` when this task starts. Note its commit in `ANSWER_KEY.md`.
- [x] **Step 2:** Store Python's answers to the 13,095 questions (first right document, ids in order, delivered characters, hash of the text), the hashes of the stores and the settings, in the private receipts archive. The hashes of those files go into `ANSWER_KEY.md`.
- [x] **Step 3: Failing test**, then `board.py compare --recorded FOLDER`: it compares a running program with recorded answers and needs no Python engine. A changed store or a missing question is an error, not a pass.
- [x] **Step 4:** Do the same for what `write_check`, `trace_check`, `cli_check`, `launcher_check` and `ingest_check` compare today: Python's side becomes a recorded file under `tests/parity/`.
- [x] **Done when** every check passes against recorded answers, on a computer where `import cymatix_context` fails.

### Task 2: The final name and port

**Files:** `rust/cymatix/Cargo.toml`, `rust/cymatix/src/{lib.rs,lifecycle/*,launcher/supervisor.rs,chats/*,commands/*}`, `scripts/{install.sh,install.ps1,rust_release.py}`, `desktop/src/engine.js`, `desktop/scripts/build-engine.js`, `desktop/installer.nsh`.

- [x] **Step 1: Failing tests:** the program is called `cymatix`; `serve` takes port 11437, or that of the settings; `/health` names the engine `cymatix`; uninstall finds a `cymatix-rs` in every place it is found today; the launcher takes over a server of either name; a Python `cymatix` earlier on the `PATH` is named by `cymatix status`, with its path.
- [x] **Step 2:** Rename. The installed file is `cymatix[.exe]`, in the folder the install script uses today.
- [x] **Step 3:** `cymatix status` lists chat entries that start the Python version and says which command renews them (decision 4).
- [x] **Done when** the install, update and uninstall tests pass under the new name on Windows and Linux.

### Task 3: One Cargo workspace

**Files:** move `native/src/*` to `rust/cymatix-core/src/kernels/`; delete the Python binding and `native/pyproject.toml`; `native/rerank-daemon` moves to `rust/rerank-daemon`.

- [ ] **Step 1:** Move the kernels with their tests, without changing a line of what they compute. The Python package keeps working until task 4 without its extension, slower.
- [ ] **Step 2:** Compare the board against the recorded answers, and the time per question on the 947k store with that before the move.
- [ ] **Done when** the answers are the same and the median and 95th percentile are within what two runs of the same program differ by.

### Task 4: Delete Python

This is the step without an easy way back. It starts after the trial's evaluation and Max's yes to the date.

**Files:** delete `cymatix_context/`, `pyproject.toml` as a package, the tests of the package, the `.bat` files, `training/`, `deploy/{launchd,systemd,windows}` where they start Python; rewrite `.github/workflows/ci.yml`.

- [ ] **Step 1:** Tag the last commit of `beta` before task 3 as `tombstone/python-engine` and push the tag. It still has
  the extension Python was measured with; task 3 takes that away.
- [ ] **Step 2:** Go through the tests that ask a running program (`test_mcp_parity.py`, `test_parity_*.py`, `test_rust_*.py`). They stay, for the one engine there is, without importing the package.
- [ ] **Step 3:** Go through the tests that are deleted by subject. For each behaviour Rust keeps, name the Rust test that covers it, or write it first. The list goes into the PR.
- [ ] **Step 4:** Delete. CI becomes: Rust tests on three systems, the tests against the program, install and uninstall, documents. The required checks of `beta` are changed in the same hour, by Max or with a yes.
- [ ] **Done when** no file outside `archive/` and dated documents names `cymatix_context`, except where uninstall and `status` look for old installs.

### Task 5: The bench without the package

**Files:** `benchmarks/`, `scripts/`, `docs/benchmarks/INDEX.md`, `docs/benchmarks/BASELINES.md`, `benchmarks/README.md`.

- [ ] **Step 1:** Sort the 126 scripts: those the release board, the 947k witness and the public benchmarks need are ported to HTTP; the rest moves to `archive/`, with the tag as the way to run it.
- [ ] **Step 2:** Beds are built with `cymatix ingest`. Build one small corpus with the old builder and the new way, and write down every difference in rows. The published beds stay valid and are not rebuilt.
- [ ] **Step 3:** A row in `BASELINES.md` says from which commit on there is one engine, and which numbers compare across it.
- [ ] **Step 4:** Draft a note to Joe about how beds are built from now on. Max sends it.
- [ ] **Done when** the release board and the witness run from a clean checkout without the package.

### Task 6: Packages

**Files:** `.github/workflows/{rust-release.yml,publish.yml}`, `scripts/{rust_release.py,release.py}`, `.claude-plugin/`, `.codex-plugin/`, `gemini-extension.json`, `deploy/{codex,antigravity-plugin}`, `skills/`.

- [ ] **Step 1: Failing tests:** one version number in Cargo, the wheels, the plugin manifests and the changelog; each wheel holds the program and its licence and nothing else; a program built for a release refuses to be built without the public key.
- [ ] **Step 2:** One workflow builds five archives and five wheels, signs the manifest in the environment `release`, and makes a draft. Publishing the draft uploads the wheels to PyPI. There is no source package: PyPI would build it on systems without a wheel, and that needs Rust.
- [ ] **Step 3:** The manifests for Claude Code, Codex, Gemini CLI and Antigravity start `cymatix mcp serve`.
- [ ] **Step 4:** Test on each system: a fresh `pip install` of the wheel; `pip install -U` over v0.15.0, also while its server runs; the same store before and after.
- [ ] **Done when** the workflow makes a complete, signed draft of a trial version, which is then deleted.

### Task 7: Documents

**Files:** `README.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `wiki/`, `docs/clients/`, `docs/RELEASING.md`, `cymatix.toml`, `scripts/{gen_config_reference.py,wiki_drift.py}`; in `cymatix-website` the install page and `public/install.{sh,ps1}`.

- [ ] **Step 1:** `cymatix.toml` and the reference of the settings come from the Rust program (`cymatix config reference`). Removed keys are listed once, in one place.
- [ ] **Step 2:** Install in the README is: script, `pip install`, or download. No virtual environments and no extras.
- [ ] **Step 3:** "Coming from Python" in the wiki: what to run once, what is gone, how to stay on v0.15.0.
- [ ] **Step 4:** `rust/ACCEPTED_DIFFERENCES.md` becomes a dated record. What a user has to know from it goes into the wiki.
- [ ] **Step 5:** The website's change is a PR of its own there, merged on the day of the release.
- [ ] **Done when** somebody can follow the README on a clean computer from the first line to an answered question. Try it on maxadmin.

### Task 8: Release

- [ ] **Step 1:** v0.16.0rc1, as a pre-release on GitHub only.
- [ ] **Step 2:** On its files, as downloaded: the board of 13,095 questions against the recorded answers, the 947k witness, speed there not slower than v0.15.0 with its native kernels, and install, update and uninstall on all three systems.
- [ ] **Step 3:** Update from the pre-release to the release, on a computer that only has the program.
- [ ] **Step 4:** Report to Max with the numbers. **After the yes:** v0.16.0 on GitHub and PyPI, then the website and the GitHub wiki.
- [ ] **Done when** a fresh install from the public addresses answers a question on Windows, macOS and Linux.

### Task 9: Max's computers

- [ ] **Step 1:** Back up the stores that are in use. List every chat entry, service and shortcut that starts Python Cymatix, and show the list.
- [ ] **Step 2:** After the yes: the new program serves port 11437 on the present store, the chats are connected anew, and the server at login is the new one. The trial's server on 11442 ends. Its store stays until Max says otherwise.
- [ ] **Step 3:** The same on maxadmin.
- [ ] **Done when** a week has passed without going back.

---

## Order

1 to 3 one after the other, then 4. After that 5, 6 and 7 are independent of each other. 8 needs all of them, 9 needs 8.

**The way back.** Until task 4: nothing to do, as Python is still there. Until task 8: drop the work on `beta` back to the tag. After the release: `pip install cymatix-context==0.15.0`; the store opens as it is.

**Stop rule.** If the recorded answers and the release build differ in task 8 and nobody can say why, there is no release.
