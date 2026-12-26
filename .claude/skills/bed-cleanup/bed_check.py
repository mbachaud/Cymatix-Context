"""Read-only checks for benchmark beds. This tool never deletes anything.

    python bed_check.py inventory ROOT [ROOT ...] [--min-mb 200]
    python bed_check.py compare DUPLICATE MAIN [--hash]
    python bed_check.py stale --ref origin/master BED [BED ...]

compare exits 0 only when MAIN holds the same documents from the same build as DUPLICATE.
Matching documents alone are not enough: beds built with different taggers or settings can
share every gene_id. stale prints CURRENT, REVIEW, OUTDATED or UNKNOWN for each bed.
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

GB = 1024 ** 3
# Code that decides what is written into a bed. Extend this when ingest code moves.
INGEST_PATHS = ["rust/cymatix-core/src/tagger", "rust/cymatix-core/src/chunk.rs", "rust/cymatix-core/src/chunk_code.rs",
                "rust/cymatix-core/src/ingest.rs", "rust/cymatix-core/src/upsert.rs", "rust/cymatix-core/src/schema.json",
                # Until Python went:
                "cymatix_context/tagger.py", "cymatix_context/tagger_rules.py", "cymatix_context/codons.py",
                "cymatix_context/encoding/fragments.py", "cymatix_context/encoding/tree_chunker.py",
                "cymatix_context/storage/ddl.py", "scripts/build_fixture_matrix.py", "scripts/build_erb_blob_v09x.py"]


def wal_bytes(bed):
    wal = Path(f"{bed}-wal")
    return wal.stat().st_size if wal.exists() else 0


def connect(bed, read_wal=False):
    """immutable leaves the file untouched but ignores the WAL; read_wal includes it."""
    mode = "mode=ro" if read_wal and wal_bytes(bed) else "immutable=1"
    return sqlite3.connect(f"{Path(bed).resolve().as_uri()}?{mode}", uri=True, timeout=30)


def identity(bed, read_wal=False):
    """(count, digest) over the gene_id set; same digest as storage/provenance.identity_sha256."""
    h, n = hashlib.sha256(), 0
    conn = connect(bed, read_wal)
    try:
        for (gid,) in conn.execute("SELECT gene_id FROM genes ORDER BY gene_id"):
            h.update(str(gid).encode("utf-8") + b"\x00")
            n += 1
    finally:
        conn.close()
    return n, h.hexdigest()


def manifest_entry(bed):
    path = Path(bed).parent / "manifest.json"
    if not path.exists():
        return {}
    targets = json.loads(path.read_text(encoding="utf-8")).get("targets", {})
    return targets.get(Path(bed).stem) or (next(iter(targets.values())) if len(targets) == 1 else {})


def build_row(bed):
    conn = connect(bed)
    conn.row_factory = sqlite3.Row
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bed_provenance'").fetchone():
            return {}
        row = conn.execute("SELECT * FROM bed_provenance WHERE event='build' ORDER BY id LIMIT 1").fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def lineage(bed):
    row = build_row(bed)
    if row:
        return "build row", tuple(str(row.get(k)) for k in ("at_utc", "git_sha", "ingest_c", "config_json", "notes"))
    finished = manifest_entry(bed).get("finished_at")
    return ("manifest", (finished,)) if finished else (None, ())


# Written by opening, serving or indexing a bed; not bed content.
BOOKKEEPING = {"health_log", "session_delivery_log", "cwola_log", "tagidx_state", "tag_clean_gen",
               "genome_calibration", "bfm_completed_files", "bed_provenance"}


def content_sizes(bed, read_wal=False):
    """{table: highest rowid} for content tables. Fast on huge beds; catches rows added after the build."""
    conn = connect(bed, read_wal)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                 if r[0] not in BOOKKEEPING and not r[0].startswith("sqlite_") and "_fts" not in r[0]]
        out = {}
        for n in names:
            try:
                out[n] = conn.execute(f'SELECT max(rowid) FROM "{n}"').fetchone()[0] or 0
            except sqlite3.OperationalError:  # WITHOUT ROWID table
                out[n] = conn.execute(f'SELECT count(*) FROM "{n}"').fetchone()[0]
        return out
    finally:
        conn.close()


def table_differences(dup, main):
    a, b = content_sizes(dup, True), content_sizes(main)
    return {t: (a.get(t, 0), b.get(t, 0)) for t in sorted(a.keys() | b.keys()) if a.get(t, 0) != b.get(t, 0)}


def file_sha(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def compare(dup, main, full_hash=False):
    dup, main = Path(dup), Path(main)
    for p in (dup, main):
        if not p.is_file():
            return False, f"file not found: {p}"
    if os.path.samefile(dup, main):
        return False, "both paths are the same file"
    with ThreadPoolExecutor(2) as ex:
        a, b = ex.submit(identity, dup, True), ex.submit(identity, main)
        (dn, dd), (mn, md) = a.result(), b.result()
    if not dn or not mn:
        return False, f"no documents to compare ({dn} vs {mn})"
    if dd != md:
        return False, f"document sets differ ({dn:,} vs {mn:,})"
    if full_hash:
        if wal_bytes(dup):
            return False, "duplicate has unwritten WAL data, so a file hash does not cover it"
        with ThreadPoolExecutor(2) as ex:
            same = len(set(ex.map(file_sha, (dup, main)))) == 1
        return same, f"{dn:,} documents, files are {'byte-identical' if same else 'NOT byte-identical'}"
    dl, ml = lineage(dup), lineage(main)
    if dl[0] is None or ml[0] is None:
        return False, "build unknown for at least one bed; use --hash or compare the runs by hand"
    if dl != ml:
        return False, f"same documents but a different build: {dl} vs {ml}"
    diff = table_differences(dup, main)
    if diff:
        return False, f"same build, but edited afterwards; tables differ (duplicate, main): {diff}"
    return True, f"{dn:,} documents and all content tables match, same build ({dl[0]})"


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                       timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.stdout.strip() if r.returncode == 0 else None


def tagger_version(repo, ref):
    for path in ("rust/cymatix-core/src/tagger/mod.rs", "cymatix_context/tagger.py"):
        m = re.search(r"^(?:pub const )?TAGGER_VERSION(?::\s*i64)?\s*=\s*(\d+)", git(repo, "show", f"{ref}:{path}") or "", re.M)
        if m:
            return int(m.group(1))
    return None


def staleness(bed, repo, ref):
    row, entry = build_row(bed), manifest_entry(bed)
    built_with, now = entry.get("tagger_version"), tagger_version(repo, ref)
    if built_with is not None and now is not None and built_with != now:
        return "OUTDATED", f"tagger_version {built_with}, {ref} has {now}"
    sha, how = row.get("git_sha"), "build commit"
    if not sha and entry.get("started_at"):
        sha, how = git(repo, "rev-list", "-1", f"--before={entry['started_at']}", ref), "GUESSED from build date"
    if not sha or git(repo, "cat-file", "-e", f"{sha}^{{commit}}") is None:
        return "UNKNOWN", "no usable build commit"
    if built_with is None:
        built_with = tagger_version(repo, sha)
        if built_with is not None and now is not None and built_with != now:
            return "OUTDATED", f"tagger_version {built_with} at {how}, {ref} has {now}"
    note = f"{how} {sha[:8]}" + (", built from a dirty tree" if row.get("git_dirty") else "")
    changed = git(repo, "diff", "--stat", sha, ref, "--", *INGEST_PATHS)
    if changed is None:
        return "UNKNOWN", "git diff failed"
    if not changed:
        return "CURRENT", note
    commits = git(repo, "log", "--oneline", "--no-merges", f"{sha}..{ref}", "--", *INGEST_PATHS) or ""
    return "REVIEW", f"{note}\n{changed}\n{commits}"


def inventory(roots, min_mb):
    rows = []
    for root in roots:
        for d, subs, names in os.walk(root):
            subs[:] = [s for s in subs if s not in ("site-packages", "node_modules", ".git")
                       and not s.endswith(".tantivy")]
            for n in names:
                p = os.path.join(d, n).replace("\\", "/")
                if n.endswith(".db") and os.path.getsize(p) >= min_mb * 1024 ** 2:
                    try:
                        kind, key = lineage(p)
                    except (sqlite3.Error, ValueError) as e:
                        kind, key = f"unreadable: {e}", ()
                    group = hashlib.sha256(repr(key).encode()).hexdigest()[:8] if key else "-"
                    rows.append((group, os.path.getsize(p), kind, p))
    print("Rows sharing a build id are copies of one build; confirm each with compare.\n")
    print(f"{'build id':<10}{'GB':>8}  {'lineage':<10} path")
    for group, size, kind, p in sorted(rows, key=lambda r: (r[0], -r[1])):
        print(f"{group:<10}{size / GB:>8.2f}  {kind or 'none':<10} {p}")
    print(f"\n{len(rows)} beds, {sum(r[1] for r in rows) / GB:.1f} GB")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("inventory")
    p.add_argument("roots", nargs="+")
    p.add_argument("--min-mb", type=int, default=200)
    p = sub.add_parser("compare")
    p.add_argument("duplicate")
    p.add_argument("main")
    p.add_argument("--hash", action="store_true")
    p = sub.add_parser("stale")
    p.add_argument("beds", nargs="+")
    p.add_argument("--ref", default="origin/master")
    p.add_argument("--repo", default=str(Path(__file__).resolve().parents[3]))
    a = ap.parse_args()
    if a.cmd == "inventory":
        inventory(a.roots, a.min_mb)
        return 0
    if a.cmd == "compare":
        ok, why = compare(a.duplicate, a.main, a.hash)
        print(f"{'SAFE' if ok else 'KEEP'}  {a.duplicate}\n      main: {a.main}\n      {why}")
        return 0 if ok else 1
    for bed in a.beds:
        verdict, detail = staleness(bed, a.repo, a.ref)
        print(f"{verdict}  {bed}\n    " + detail.replace("\n", "\n    "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
