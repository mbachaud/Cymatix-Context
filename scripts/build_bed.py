"""Build a bed: ingest a corpus with ``cymatix`` and note in the store how it was made.

    python scripts/build_bed.py --program BINARY --corpus DIR --out BED/NAME.db [--ext .txt] [--workers 1]

A bed is a knowledge store that benchmarks are run on. This is ``cymatix ingest
--recursive`` with the shipped settings (or ``--config``), and with no other
``CYMATIX_*`` variable of this shell. Afterwards the store has a ``build`` row
in ``bed_provenance`` (commit, settings, number of documents, hash of their
ids; ``cymatix diag bed`` shows it), and ``manifest.json`` lies beside it.

The commit is that of this checkout, so build the program from it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
#: Settings that decide what is written.
KNOBS = {"ingestion": ("tagger_impl", "entity_graph", "entity_autolink_hub_cutoff", "locale_demotion_enabled"),
         "cymatics": ("harmonic_links",), "retrieval": ("tantivy_schema",)}


def git(*args: str) -> str | None:
    done = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, creationflags=NO_WINDOW)
    return done.stdout.strip() if done.returncode == 0 else None


def tagger_version() -> int:
    source = (REPO / "rust/cymatix-core/src/tagger/mod.rs").read_text(encoding="utf-8")
    return int(re.search(r"^pub const TAGGER_VERSION: i64 = (\d+);", source, re.M)[1])


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--program", type=Path, required=True, help="the cymatix program")
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="the store to make; it must not exist")
    parser.add_argument("--config", type=Path, default=REPO / "cymatix.toml")
    parser.add_argument("--ext", action="append", default=[], help="only files with this ending; can be repeated")
    parser.add_argument("--workers", type=int, default=0, help="0 fits it to this computer; the result is the same")
    parser.add_argument("--corpus-id", help="name of the corpus [default: its folder]")
    args = parser.parse_args(argv)
    if args.out.exists():
        parser.error(f"{args.out} exists; a bed is always built anew")
    args.out.parent.mkdir(parents=True, exist_ok=True)

    env = {k: v for k, v in os.environ.items() if not k.startswith("CYMATIX_")}
    env |= {"CYMATIX_CONFIG": str(args.config.resolve()), "CYMATIX_GENOME_PATH": str(args.out.resolve())}

    def ask(*command: str) -> str:
        done = subprocess.run([str(args.program.resolve()), *command], env=env, capture_output=True, text=True,
                              encoding="utf-8", creationflags=NO_WINDOW)
        if done.returncode:
            raise SystemExit(f"cymatix {command[0]} failed:\n{done.stdout}{done.stderr}")
        return done.stdout

    settings = json.loads(ask("config", "show"))
    kept = {f"{section}.{key}": settings[section][key] for section, keys in KNOBS.items() for key in keys}
    kept["tagger_version"] = tagger_version()
    started = now()
    report = json.loads(ask("ingest", str(args.corpus.resolve()), "--recursive", "--json", "--workers", str(args.workers),
                            *(part for ext in args.ext for part in ("--ext", ext))))
    bed = json.loads(ask("diag", "bed", "--db", str(args.out.resolve()), "--identity", "--json"))
    corpus = args.corpus_id or args.corpus.resolve().name
    row = {"at_utc": now(), "event": "build", "provenance_version": 1, "cymatix_version": ask("--version").split()[-1],
           "git_sha": git("rev-parse", "HEAD"), "git_dirty": int(bool(git("status", "--porcelain"))),
           "ingest_c": args.workers, "config_json": json.dumps(kept, sort_keys=True), "gene_count": bed["live_gene_count"],
           "fts_count": bed["live_fts_count"], "identity_sha256": bed["live_identity_sha256"], "corpus_id": corpus,
           "notes": "scripts/build_bed.py"}
    with closing(sqlite3.connect(args.out)) as conn, conn:
        conn.execute(f"INSERT INTO bed_provenance ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
    manifest = args.out.with_name("manifest.json")
    targets = json.loads(manifest.read_text(encoding="utf-8"))["targets"] if manifest.exists() else {}
    targets[args.out.stem] = {**row, "config_json": kept, "tagger_version": kept["tagger_version"],
                              "corpus": str(args.corpus.resolve()), "files": report["files_processed"],
                              "errors": report["errors"], "started_at": started, "finished_at": row["at_utc"]}
    manifest.write_text(json.dumps({"targets": targets}, indent=1), encoding="utf-8")
    print(f"{args.out}: {row['gene_count']} documents from {report['files_processed']} files, {len(report['errors'])} errors")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
