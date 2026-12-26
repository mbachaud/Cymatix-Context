---
name: wiki-sync
description: Use when a change in cymatix-context alters a shipped default, adds, renames or removes a config key, env var, CLI flag or HTTP endpoint, before opening a PR that does any of those, when preparing a release, or when test_wiki_config_defaults_sync fails — so wiki/, README.md and CLAUDE.md describe what a fresh install actually runs.
---

# wiki-sync — keep the user-facing docs current with the code

`wiki/` is the user-facing reference and **the source you edit by hand**;
the GitHub wiki and cymatixcontext.com are rendered from it at release. It
drifts when a PR flips a default and updates only
`config.py`, `cymatix.toml` and the generated `docs/config-reference.md`.
The fix belongs in the same PR as the change, not after the release.

## Steps

1. **List what changed.** `python scripts/wiki_drift.py` (base `origin/beta`;
   for a release use `--base vX.Y.Z`, the last tag). It prints every config key
   whose shipped default changed, was added or was removed, and every doc line
   naming it. `NO WIKI PAGE names this key` means the key is missing from the
   `[section]` row of `wiki/Configuration.md` "Every section".
   For a changed CLI flag, env var or endpoint (not config), search for it
   yourself: `rg -n "<flag-or-path>" wiki README.md CLAUDE.md docs/clients`.
2. **Read the code, not the PR text.** For each item, find where it is read
   (`git grep -n "<key>" rust`) and state its real scope: which
   entry points read it (CLI only? server? MCP?), conditions (file counts,
   extras installed), env override and what an invalid value does. PR
   descriptions and commit subjects are routinely wrong about scope.
3. **Edit every page the finder listed**, plus prose that describes the
   behaviour without naming the key (search the feature words too, e.g.
   `spaCy`, `opt-in`, `off by default`). Use the recipe below.
4. **Regenerate, never hand-edit, generated docs:**
   `cymatix config reference > docs/config-reference.md` with a program you
   just built (change the field's comment in `rust/cymatix-core/src/config.rs`
   to change its text). A Rust test fails while the page is out of date.
5. **CLAUDE.md** `[section]` row: keys and shipped defaults only, reasoning
   lives in the wiki. **CHANGELOG.md** Unreleased entry for any user-visible
   change.
6. **Verify:**
   ```powershell
   python -m pytest tests/test_wiki_config_defaults_sync.py tests/test_config_reference_sync.py tests/test_build_wiki_site.py -q -p no:cacheprovider
   python scripts/wiki_drift.py
   ```
   Every changed key now has a `wiki/` hit and the tests pass.

## Recipe: what an edited line contains

- **The shipped value as a TOML literal** in `wiki/Configuration.md`'s
  "Every section" table: `` `key = value` ``. The ratchet test parses these
  and compares them with `cymatix.toml`, else the built-in default.
- **The version, relative to a release.** Read `version` in `rust/Cargo.toml`
  (call it X). Unreleased changes say "after X" and, where the old behaviour
  still matters, "X and earlier". Release notes in the table use
  `*(0.9.1; was 60)*`.
- **How to get the old behaviour back:** the TOML value and the env var.
- **Bed identity** when the change alters what ingest writes (tagger, chunker,
  tags, indexes that retrieval reads): say stores built before and after are
  not comparable without a rebuild, and whether a retrieval receipt exists.

## Leave as they are

| Content | Why |
|---|---|
| Per-release sections of `wiki/Roadmap-and-Releases.md`, CHANGELOG sections of shipped versions | Record what that version shipped |
| Dated docs (`docs/benchmarks/20*.md`, `docs/archive/`, `docs/research/`, `docs/reviews/`) | Point-in-time records |
| Benchmark config TOMLs under `benchmarks/` | Frozen arms; receipts cite their hashes |
| `public/wiki/` in cymatix-website, the GitHub wiki | Generated from `wiki/` at release (`scripts/sync_github_wiki.py`, `scripts/build_wiki_site.py`, see `docs/RELEASING.md`); publishing is the owner's step |

A historical passage that now reads as current (for example "`[trace]` ships
off" in a 0.11.3 measurement) gets a short "(it is on by default after X)"
note, not a rewrite.

## Release-time pass

At a release cut, run `python scripts/wiki_drift.py --base <last tag>` and
replace "after X" with the version being released on every line it lists
(`rg -n "after X" wiki README.md CLAUDE.md`).

## Common mistakes

- Updating `Configuration.md` and missing the pages that describe the
  behaviour in prose (Getting-Started, Troubleshooting, Observability,
  Pipeline, HTTP-API): the finder lists them; read each hit.
- Changing a section heading without updating links to its anchor
  (`rg -n "#<old-anchor>" wiki`).
- Writing "default" without a version, which is wrong for everyone on the
  previous release while `beta` is GitHub's default branch.
