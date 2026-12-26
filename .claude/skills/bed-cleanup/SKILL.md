---
name: bed-cleanup
description: Use after a cymatix-context version release ships, when F: is low on space, when benchmark run folders or duplicate beds under F:/tmp need removing, or when ingest, tagger, chunking or bed-builder changes raise the question of which existing beds are outdated.
---

# bed-cleanup

Bench runs copy whole beds into `F:/tmp/<run>/` and leave them there. This skill removes those copies once a release is done, and only when a main copy is proven to exist.

**A main copy** holds the same documents, from the same build, with the same content tables, and lives outside the folder being cleaned. A matching file name, size or document count does not prove one.

Tool (read-only, deletes nothing): `.claude/skills/bed-cleanup/bed_check.py`. Run it with `.venv/Scripts/python.exe`.

## Clean up after a release

1. **Release is finished.** The tag is published and its receipts are pushed to `cymatix-receipts/untracked/tmp-runs/<run>/`. If not, stop here.
2. **Find what is in use.** List processes whose command line names a run folder. Search `F:/tmp/*/*.py` and `*.ps1` for scripts that read another run's beds. Leave any run that is active, or that feeds an active one.
3. **Inventory.** Beds with the same build id come from one build:

   ```powershell
   .venv/Scripts/python.exe .claude/skills/bed-cleanup/bed_check.py inventory F:/tmp
   ```

4. **Name the main copy** for each group: the path in `docs/benchmarks/BASELINES.md` or a skill, otherwise the original build, otherwise the copy under `H:/archives/`.
5. **Compare each duplicate with its main copy.** `SAFE` (exit 0) may go. `KEEP` (exit 1) stays, whatever the reason:

   ```powershell
   .venv/Scripts/python.exe .claude/skills/bed-cleanup/bed_check.py compare <duplicate.db> <main.db>
   ```

   Beds with no recorded build need `--hash`, which passes only byte-identical files. Run pairs in parallel. A multi-million-document bed on H: takes about 10 minutes.
6. **Archive receipts** before removing a whole run folder: `F:/Projects/cymatix-receipts-staging/archive_tmp_runs.py`, then `verify_tmp_runs.py`.
7. **Ask the owner**, using the report below. Deletion is permanent.
8. **Delete bed files only:** the `.db` first (this fails if it is open), then `-wal`, `-shm` and the `.tantivy` folder. Keep manifests, logs, scripts and receipts.
9. **Record it.** Update `F:/tmp/BEDS_PENDING_REMOVAL.md` and report free space before and after.

### Report

| Duplicate | GB | Main copy | Result | Action |
|---|---:|---|---|---|
| full path | size | full path | `SAFE` or `KEEP` plus the tool's reason | delete, keep or ask |

Then list the runs left alone and why, and end with one question naming what would be deleted.

## Archive a bed to H:

Use this for a bed that is the only copy but is no longer needed on F:. Copy the whole folder, read every file back from H:, and compare SHA-256 with the source. Then delete the bed files from F: and leave a `MOVED_TO_H.txt` with the new path.

## Check for outdated beds

Do this when asked, or when a release touched ingest code. If this prints nothing, skip it:

```powershell
git diff --stat <previous-tag> <new-tag> -- cymatix_context/tagger.py cymatix_context/tagger_rules.py cymatix_context/codons.py cymatix_context/encoding cymatix_context/storage/ddl.py scripts/build_fixture_matrix.py
.venv/Scripts/python.exe .claude/skills/bed-cleanup/bed_check.py stale --ref <new-tag> <bed.db> [<bed.db> ...]
```

| Verdict | Meaning | Next step |
|---|---|---|
| `CURRENT` | No ingest code changed since the build | Keep |
| `REVIEW` | Ingest code changed; commits are listed | Read each commit. Did it change the documents, chunks, tags or links a default build writes? Opt-in features, index-only changes and speed work do not count |
| `OUTDATED` | `TAGGER_VERSION` differs | Results are not comparable with beds built today |
| `UNKNOWN` | No build commit recorded | Look up the bed's `BASELINES.md` row, and say so if that has none |

If `REVIEW` is still unclear, build a small slice with old and new code and compare the two, instead of rebuilding a full bed.

Outdated does not mean deletable. An outdated bed still backs its published receipts:

- **Cited in `BASELINES.md`, only copy:** archive to H:.
- **On the release board:** propose a rebuild at a new path with a new `BASELINES.md` row. Run the `preflight` skill first if it is installed, and never overwrite the old bed.
- **Has a proven main copy:** clean it up as above.

## Common mistakes

| Mistake | What to do |
|---|---|
| Same document count, so it is a copy | Rules-tagger and spaCy beds share every document but have different tags. Use `compare` |
| Same build id, so it is a copy | `harmonic_ab_*/swebench_c580_links` was edited after its build. Use `compare` |
| Main copy is in another run that is also being cleaned | Choose a main copy that stays, then compare against that one |
| Archive tool copies databases into the receipts repo | It only skips folders named `beds`. Exclude `*.db*` and `*.tantivy` for other layouts |
| Archive tool stops on a possible secret | Leave that file out of git and tell the owner. Do not disable the check |
| Deleting while a latency test runs | Wait. Disk work skews its timings |
