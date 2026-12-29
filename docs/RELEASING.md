# Releasing Cymatix Context

This is the runbook for the beta-branch flow adopted on 2026-09-01, after
v0.9.1 shipped from `master`. It covers the branch model, what CI runs where,
the receipt gate, pre-releases, the final release, and the post-release
sync, with the exact commands for each step. `scripts/release.py` does the
file edits (the version in `rust/Cargo.toml` and its lock file and in the plugin
manifests, CHANGELOG roll, tag message); it never runs
`git commit`, `git tag` or `git push` itself, so every step that touches the
remote is one you type. From v0.16.0 a pushed tag builds and signs the program for
five systems and makes a draft release. You look at it and publish it.

The first release this way needs the key of [section 9](#9-the-release-key) and
the checks of [section 8](#8-branch-protection).

## 1. Branch model

| Branch | Holds | Who merges into it | Notes |
|---|---|---|---|
| `master` | Released code and release tags only | The owner, by PR from `release/**` or `hotfix/**` | `master` always equals the latest tag plus nothing. `git describe --tags master` names the current release. |
| `beta` | Integration: everything headed for the next release | Feature and fix PRs (the default PR base) | Fast-forwarded to each release afterwards. Installable from PyPI as a pre-release when a `vX.Y.Z-bN` tag is cut from it. |
| `release/vX.Y.Z` | The release cut: one commit on top of `beta` with the version bump and CHANGELOG roll | Nobody else; it exists to open the PR to `master` | Cut from `beta` once the witness passes. Deleted after the tag. |
| `hotfix/*` | A fix for the released version that cannot wait for the next release | The owner, by PR to `master` | Cut from `master`. After it merges and ships as X.Y.Z+1, merge `master` back into `beta` so the fix is not lost. |

Rules that fall out of the table:

- Feature work never targets `master`. A PR against `master` whose head is not
  `release/**` or `hotfix/**` is wrong and gets retargeted to `beta`.
- `release/**` and `hotfix/**` branches are the only ones that ever change
  the version string.
- `beta` is never force-pushed. Integration merges land as merge commits or
  fast-forwards, so `beta` contains every commit that `master` does.
- A hotfix gets its own patch release (`vX.Y.(Z+1)`) through the same
  final-release steps below, with `hotfix/*` standing in for `release/*`.

## 2. What CI runs where

`.github/workflows/ci.yml` runs `lint` (Python scripts) and `test` on three
systems (`test (ubuntu-latest)`, `test (windows-latest)`, `test (macos-15)`) on:

- every push to `master`, `beta` and `release/**`;
- every pull request. A draft leaves macOS out until it is marked ready, or gets
  the label `full-ci` before a push. In a stack of drafts, give the label to the
  top one. `test (macos-15)` is required, so nothing merges without it.

The same file carries the job `release-source`, which enforces the
source-branch rule from section 1: it has a job-level
`if: github.event_name == 'pull_request' && github.base_ref == 'master'`, so it
runs on pull requests targeting `master` and is skipped on everything else —
pushes to `beta` and `release/**`, and pull requests targeting `beta`, are
unaffected by it. It passes when the head branch matches `release/*` or
`hotfix/*` and fails otherwise, telling the author to retarget to `beta`. It is
a required check on `master` (section 8).

`.github/workflows/cla.yml` (job `contributor-signup`) runs on every pull
request against any base branch; it has no branch filter on purpose, so PRs
to `beta`, `release/**` and `master` are all gated by the one-time contributor
sign-up described in `CONTRIBUTING.md`.

`.github/workflows/rust-release.yml` runs when a tag `v*` is pushed. It builds
the program for five systems, packs archives, wheels and bundles for Claude
Desktop, waits for your approval, signs the list of them and makes a draft
release. A tag that does not fit the version in `rust/Cargo.toml` stops it. A
manual run on `master` or `release/**` does the same for a trial (delete its draft
afterwards), and a pull request that touches the release files only builds. A draft of one
does not, without the label `full-ci`.

`.github/workflows/publish.yml` runs when a release is published. It checks the
signature and sends the wheels to PyPI as they are. It builds nothing. It fires
for pre-releases too.

`.github/workflows/desktop.yml` builds the desktop app, on a tag `desktop-v*`.

A `hotfix/*` branch is exercised by its PR to `master` (the `pull_request`
trigger), which is why it is not listed under `push`.

## 3. The receipt gate

Releases are receipt-gated, not calendar-gated. Two gates apply, at two
different points:

1. **Any shipped-default change needs its paired receipt and its
   `docs/benchmarks/BASELINES.md` row before it merges to `beta`.** A knob and
   its default flip are separate PRs: the knob lands default-inert with a test
   pinning byte-identical legacy behaviour, and the flip PR carries the
   receipt path in its CHANGELOG entry (see the
   `entity_autolink_hub_cutoff` flip in the 0.9.2 CHANGELOG section for the
   shape). No receipt, no flip.
2. **A release needs a merged-stack witness ladder on the 947k bed.** After
   the last PR lands on `beta` and before `release/vX.Y.Z` is cut, the
   integrated head is re-measured as a whole, because the per-PR receipts were
   taken against different bases. The 0.9.1 gate receipt is
   `benchmarks/dogfood/receipts/sweep_v091_gate_2026-08-30.json` (three-arm
   sweep, ALL PASS, ledger row `2026-08-30-v091-gate-sweep`). The 0.9.2
   witness is recorded at
   `benchmarks/dogfood/receipts/sweep_v092_witness_947k_2026-09-08.json`
   (BASELINES row `2026-09-08-v092-merged-stack-witness`), measured after
   PRs #446–#449. The earlier September 4 witness remains historical evidence
   for its own pinned stack. The 0.10.0 witness is
   `benchmarks/dogfood/receipts/sweep_v0100_witness_947k_2026-09-29.json`
   (BASELINES row `2026-09-29-v0100-merged-stack-witness`). It is paired
   against the committed 0.9.2 witness ladder, not the older frozen reference.
   The 0.11.1 witness (BASELINES row `2026-10-07-v0111-merged-stack-witness`)
   is paired against the 0.10.0 ladder.
   The final witness receipt is
   committed to `beta` before the release branch is cut, so the release cut
   carries it. Since #484 untracked the receipt trees (0.11.1 onward), the
   receipt files go to the private receipts archive (`untracked/`, same relative path)
   and the BASELINES row is what gets committed to `beta`.

   From v0.16.0 the witness is made with `scripts/parity/board.py`: start
   `cymatix serve` with `CYMATIX_STAGE_DUMP=1` on a copy of the bed, `run` the
   questions, and `compare` with the run of the last release. For v0.16.0 itself
   that is `compare --recorded`, with the 13,095 answers of the Python engine
   (`tests/parity/ANSWER_KEY.md`). A bed is built with `scripts/build_bed.py`.

A pre-release does not need the witness; that is what makes it a
pre-release. It does need every per-PR receipt already in place, because it
ships the same defaults.

## 4. Pre-releases (`vX.Y.Z-bN`)

A pre-release is a snapshot of `beta`. Its version is `X.Y.Z-bN`, where `X.Y.Z` is
the final version it previews and `N` counts up from 1. PyPI writes the same as
`X.Y.ZbN`. It is tagged on `beta`. Users opt in with
`pip install --pre cymatix-context` or, with the install script, by naming the
version; everybody else stays on the last final release, and so does
`cymatix update`.

```bash
git fetch origin
git checkout beta && git pull --ff-only origin beta
python scripts/release.py check                 # versions agree, Unreleased has content, tree clean

python scripts/release.py pre --n 1             # dry run: prints the diff and the next commands
python scripts/release.py pre --n 1 --write     # 0.16.0 -> 0.16.1-b1, note under Unreleased
python -m pytest tests/test_release_files.py tests/test_release_script.py -q

git add rust/Cargo.toml rust/Cargo.lock CHANGELOG.md .claude-plugin/plugin.json .codex-plugin/plugin.json gemini-extension.json
git commit -m "release: v0.16.1-b1 pre-release"
git push origin HEAD:refs/heads/beta

python scripts/release.py tag-message --version 0.16.1-b1 > tagmsg.txt
git tag -a v0.16.1-b1 -F tagmsg.txt
git push origin v0.16.1-b1
```

Then go on with [Sign and publish](#sign-and-publish).

Notes:

- `tagmsg.txt` is a scratch file; it is not committed. The release takes its text
  from the CHANGELOG by itself.
- `pre` picks the previewed version for you: on a tree at a released
  `X.Y.Z` it moves to `X.Y.(Z+1)`; on a tree already at `X.Y.Z-bM` it stays
  on `X.Y.Z`. Pass `--version 0.10.0` to preview a different final. It
  refuses a base equal to the released version, because `0.16.0-b1` would sort
  before the already-published `0.16.0`.
- The tag message and release notes come from the current `## Unreleased`
  section, which is what the pre-release contains.
- After the tag, `beta` stays at `X.Y.Z-bN`. Later integration PRs merge on
  top; the next `pre --n 2` replaces the suffix. The final release replaces
  it with `X.Y.Z`.

### Sign and publish

1. Watch the run of `rust-release`. When everything is built, GitHub asks you to
   approve the environment `release`. Only then does it see the private key.
2. It makes a draft release with archives, wheels, bundles, `manifest.json` and
   `manifest.sig`. Look at the draft: five archives, five wheels, five bundles, the
   text, and "pre-release" where it is one. Install one of them on your computer.
3. Publish the draft. This is the step that others see, and it cannot be taken
   back: a version on PyPI is never used twice.
4. Watch `Publish to PyPI`, then try
   `pip install --pre cymatix-context==X.Y.ZbN` (or without `--pre`) in a new
   environment.

## 5. The final release (`vX.Y.Z`)

Preconditions: the witness receipt is on `beta` with its BASELINES
row, every shipped-default change in `## Unreleased` cites its receipt, the
wiki and `CLAUDE.md` describe the new defaults, and CI is green on `beta`.

```bash
git fetch origin
git checkout beta && git pull --ff-only origin beta
python scripts/release.py check

git checkout -b release/v0.16.0
python scripts/release.py final --version 0.16.0            # dry run
python scripts/release.py final --version 0.16.0 --write    # bump + roll "## Unreleased" into "## 0.16.0 (YYYY-MM-DD)"
python -m pytest tests/test_release_files.py tests/test_release_script.py -q

python scripts/release.py tag-message --version 0.16.0 > tagmsg.txt
python scripts/release.py tag-message --version 0.16.0 --body-only > notes.md
git add rust/Cargo.toml rust/Cargo.lock CHANGELOG.md .claude-plugin/plugin.json .codex-plugin/plugin.json gemini-extension.json
git commit -m "release: v0.16.0"
git push origin HEAD:refs/heads/release/v0.16.0
gh pr create --base master --head release/v0.16.0 --title "release: v0.16.0" --body-file notes.md
```

`tagmsg.txt` begins with the line `v0.16.0`, for `git tag -F`; `notes.md` is the
same without it, because a pull request shows its own title. Neither is committed.

Wait for CI on the pull request and merge it with a merge commit, so the release
commit itself stays on the `master` line and `git log master` reads as one
merge per release. Then tag the merge commit:

```bash
git fetch origin
git checkout master && git pull --ff-only origin master
git tag -a v0.16.0 -F tagmsg.txt            # annotated tag on the merge commit
git push origin v0.16.0
```

Go on with [Sign and publish](#sign-and-publish).

**The first release without Python (v0.16.0).** On the day the removal merges into
`beta`, the last Python tree gets the tag `tombstone/python-engine`:
`git tag -a tombstone/python-engine 84668113 -m "Last tree with the Python engine"`
and `git push origin tombstone/python-engine`. Links in the documents point at it.
That commit is the merge of #713: the next one took away the Python extension, and
the one the answers were recorded from (`49b6ef7c`) lacks the recording commands.
The pull request for the website goes in with the release, not before: its install
commands need the published files.

`final` leaves a fresh empty `## Unreleased` heading above the new section,
so the first post-release PR to `beta` has somewhere to write its entry.

## 6. Post-release

```bash
# 1. Bring beta up to the release (fast-forward when nothing landed on beta
#    during the release window; otherwise a merge commit, never a rebase).
git checkout beta && git pull --ff-only origin beta
git merge --ff-only master || git merge --no-ff master -m "merge master (v0.16.0) back into beta"
git push origin beta
git push origin --delete release/v0.16.0

# 2. Wiki: GitHub wiki and the site render from the same wiki/ directory.
python scripts/sync_github_wiki.py --dry-run
python scripts/sync_github_wiki.py
python scripts/build_wiki_site.py --site-dir F:/Projects/cymatix-website
#    then commit public/wiki/ on a branch of the cymatix-website repo and open
#    a PR there; merging to its master deploys (see that repo's AGENTS.md).

# 3. Ledger: add a comment on the 0.9.x ledger issue (#377) naming the tag,
#    the gate receipt, and which deferred items moved.
gh issue comment 377 --body-file release-ledger-note.md
```

For a hotfix the same steps apply with `hotfix/<name>` in place of
`release/vX.Y.Z`; the back-merge into `beta` in step 1 is what carries the
fix forward, so it is not optional.

## 7. Checklist

Pre-release:

- [ ] `python scripts/release.py check` passes on `beta`
- [ ] Every shipped-default change in `## Unreleased` cites its receipt and BASELINES row
- [ ] `pre --n N --write`, `tests/test_release_files.py` and `tests/test_release_script.py` green, commit pushed to `beta`
- [ ] Annotated tag `vX.Y.Z-bN` pushed, signing approved, draft looked at and published
- [ ] "Publish to PyPI" run green, `pip install --pre cymatix-context==X.Y.ZbN` resolves

Final release:

- [ ] Witness receipt archived, its BASELINES row committed to `beta`
- [ ] `THIRD-PARTY-LICENSES.txt` fits `rust/Cargo.lock` (`python scripts/third_party_licenses.py`; a test checks it)
- [ ] Wiki, `CLAUDE.md`, `README.md` and `docs/config-reference.md` describe the shipped defaults (`python scripts/wiki_drift.py --base <last tag>` lists every changed default and the lines naming it; replace "after <last version>" with the new version; see the `wiki-sync` skill)
- [ ] CI green on `beta`
- [ ] `release/vX.Y.Z` cut, `final --version X.Y.Z --write`, `tests/test_release_files.py` and `tests/test_release_script.py` green
- [ ] PR to `master` green and merged with a merge commit
- [ ] Annotated tag `vX.Y.Z` on the merge commit, signing approved, draft looked at and published
- [ ] From the second Rust release on: an installed older version finds it: `cymatix update --check`
- [ ] "Publish to PyPI" run green, `pip install cymatix-context==X.Y.Z` resolves
- [ ] `master` merged or fast-forwarded back into `beta`, release branch deleted
- [ ] `sync_github_wiki.py` and `build_wiki_site.py` run, site deployed
- [ ] Ledger issue #377 updated

## 8. Branch protection

The rules are classic branch protection, set through the API. The JSON below is
what they have to be **from the day the removal of Python merges**: before, `beta`
and `master` ask for `test-linux`, `test-symbol-graph`, `test-full-suite`,
`test-macos-mps` and `test-windows`, which no longer exist, so no pull request
could merge. Read the live state with
`gh api repos/mbachaud/Cymatix-Context/branches/<branch>/protection`.

In force on both branches: `enforce_admins` false, `strict` false, force
pushes blocked, deletion blocked.

- `beta` requires `contributor-signup`, `test (ubuntu-latest)`,
  `test (windows-latest)` and `test (macos-15)`.
- `master` requires those four plus `release-source`, and a pull request with
  0 required approving reviews.

### `beta`

Required checks: the three test jobs plus `contributor-signup`; no
force-push, no deletion. `enforce_admins` is false so the owner can still push
a locally merged integration head directly (required status checks apply to
direct pushes as well, and a local merge commit has no check runs, so with
`enforce_admins: true` every integration would have to go through a PR).

```bash
cat > beta-protection.json <<'JSON'
{
  "required_status_checks": {
    "strict": false,
    "contexts": [
      "contributor-signup",
      "test (ubuntu-latest)",
      "test (windows-latest)",
      "test (macos-15)"
    ]
  },
  "enforce_admins": false,
  "required_pull_request_reviews": null,
  "restrictions": null,
  "allow_force_pushes": false,
  "allow_deletions": false,
  "required_linear_history": false
}
JSON
gh api -X PUT repos/mbachaud/Cymatix-Context/branches/beta/protection --input beta-protection.json
```

### `master`

Same checks as `beta`, plus the `release-source` check and a required pull
request (0 approving reviews), so only `release/**` or `hotfix/**` heads can
merge.

GitHub cannot restrict a protected branch by the PR's source branch. Neither
classic branch protection nor repository rulesets have a head-branch
condition: rulesets filter on the target ref, the repository, and actors,
and they add "require pull request", "require status checks", "block force
pushes", "restrict deletions" and bypass lists, but not "only from these
branches". The guard is therefore a status check that fails when the head is
not `release/**` or `hotfix/**`.

That check is the `release-source` job in `.github/workflows/ci.yml`, and it
is one of `master`'s required contexts. Its job-level
`if: github.event_name == 'pull_request' && github.base_ref == 'master'` keeps
it off every other event, so it never runs on a `beta` push or a PR whose base
is `beta`. On a PR to `master` it passes for a `release/*` or `hotfix/*` head
and otherwise fails with "PRs to master must come from release/** or
hotfix/**; retarget this PR to beta".

Classic protection:

```bash
cat > master-protection.json <<'JSON'
{
  "required_status_checks": {
    "strict": false,
    "contexts": [
      "contributor-signup",
      "release-source",
      "test (ubuntu-latest)",
      "test (windows-latest)",
      "test (macos-15)"
    ]
  },
  "enforce_admins": false,
  "required_pull_request_reviews": {
    "required_approving_review_count": 0
  },
  "restrictions": null,
  "allow_force_pushes": false,
  "allow_deletions": false,
  "required_linear_history": false
}
JSON
gh api -X PUT repos/mbachaud/Cymatix-Context/branches/master/protection --input master-protection.json
```

Rulesets alternative — **not applied**; kept as the equivalent if the
repository ever moves off classic protection (one ruleset for `master`; the
source-branch guard is still the `release-source` status check, because
rulesets cannot express it either). The bypass actor is the repository admin
role so the owner keeps an escape hatch:

```bash
cat > master-ruleset.json <<'JSON'
{
  "name": "master: releases and hotfixes only",
  "target": "branch",
  "enforcement": "active",
  "conditions": { "ref_name": { "include": ["refs/heads/master"], "exclude": [] } },
  "bypass_actors": [ { "actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always" } ],
  "rules": [
    { "type": "deletion" },
    { "type": "non_fast_forward" },
    { "type": "pull_request", "parameters": {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": false,
        "require_code_owner_review": false,
        "require_last_push_approval": false,
        "required_review_thread_resolution": false } },
    { "type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": false,
        "required_status_checks": [
          { "context": "contributor-signup" },
          { "context": "release-source" },
          { "context": "test (ubuntu-latest)" },
          { "context": "test (windows-latest)" },
          { "context": "test (macos-15)" } ] } }
  ]
}
JSON
gh api -X POST repos/mbachaud/Cymatix-Context/rulesets --input master-ruleset.json
```

If the ruleset is used, remove the classic protection on `master` first so
the two do not stack (`gh api -X DELETE repos/mbachaud/Cymatix-Context/branches/master/protection`),
or keep both and accept that the stricter rule wins.

### Default branch

`beta` has been the repository's default branch since 2026-09-01. New pull
requests land on the integration branch without the contributor having to
change the base, `git clone` and the repository landing page show `beta`, and
GitHub's "compare" and "new branch" defaults point at it.

```bash
gh repo edit mbachaud/Cymatix-Context --default-branch beta
```

What it costs, and how the docs handle it:

- The landing-page README is `beta`'s. The README on `master` stays the
  released doc, and every wiki and docs link that should describe a shipped
  version points at `blob/master/...` explicitly, so those links keep
  describing the release regardless of the default branch. Links to files
  that only exist on the integration branch — this runbook among them — point
  at `blob/beta/...` instead, because `blob/master/` would 404 until the next
  release carries the file across. `beta`'s README may describe defaults that
  are not on PyPI yet; the wiki header line ("This wiki documents 0.9.x") is
  where that is disclosed.
- `beta` cannot be installed with pip from GitHub any more. Build it with
  `cargo install --git https://github.com/mbachaud/Cymatix-Context cymatix`, or
  take a pre-release.
- Issue templates, `CODEOWNERS` and workflow files are read from the default
  branch for some GitHub features (issue forms, in particular). Keep them in
  sync by merging `master` back into `beta` after each release, which the
  post-release steps already do.
- Existing clones are unaffected; `origin/HEAD` only changes on a fresh
  clone or `git remote set-head origin -a`.

The `release-source` check is what catches a contributor who still opens a
pull request against `master`.

## 9. The release key

`cymatix update` and the install scripts only take a release that is signed. The
key is made once, on your computer, before the first release.

```bash
python scripts/rust_release.py keypair          # prints the public and the private half
```

It was made on 2026-12-28 and tried with a run of `rust-release` the same day. A new
one is only for the case that it is lost or known to somebody else: installed
programs do not take a release signed with another key.

1. Repository settings, Environments: a new environment `release`. Required
   reviewer: you. Deployment branches and tags: `master`, `release/**`, `v*`.
2. In that environment, the secret `CYMATIX_RELEASE_SIGNING_KEY`: the private half.
   Not in the secrets of the repository, where every workflow could read it.
3. In the variables of the repository, `CYMATIX_RELEASE_PUBLIC_KEY`: the public
   half. It is built into each program. Without it a release build stops, so look
   with `gh variable list` that it has a value.
4. Keep the private half somewhere else too, such as a password manager. If it is
   lost, installed programs cannot update: people have to install again, by hand.

Try it before the release: a manual run of `rust-release` on `release/v0.16.0`,
approve, look at the draft, delete it.

Signing for Windows (SmartScreen) and macOS (Gatekeeper) is something else and
needs certificates. The desktop app is prepared for it
([#477](https://github.com/mbachaud/Cymatix-Context/issues/477)). A standalone
`cymatix.exe` downloaded in a browser gets a warning until then; pip and the install
scripts are not affected.
