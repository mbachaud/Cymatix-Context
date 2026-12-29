"""Keep the answers of one finished board run as the key later programs are compared with.

    python scripts/parity/record_board.py --runs DIR [--confirmed-by DIR] --out KEY_DIR

DIR is what ``board.py run`` wrote for the Python engine. KEY_DIR gets a copy
of the answers and ``KEY.json`` with the hashes of the answers, of every store
and of what lies beside it. ``board.py compare --recorded KEY_DIR`` reads it.
``tests/parity/ANSWER_KEY.md`` says which key counts.

Python tidies its store while it answers. ``--confirmed-by`` names a later
read-only run: where the file is no longer the one Python began with, that run
must have read it as it is now and given the same answers.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

KEY_FILE = "KEY.json"


def sha256_file(path: Path) -> str:
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else _digest(fh)


def _digest(fh) -> str:
    digest = hashlib.sha256()
    while block := fh.read(1 << 20):
        digest.update(block)
    return digest.hexdigest()


def store_hashes(store: Path) -> Dict[str, str]:
    """The store and what an answer is read from beside it: its log and its indexes."""
    if not store.is_file():
        return {}
    found = [store]
    for path in store.parent.glob(store.name + "?*"):
        # Only how many read it at the moment.
        if path.name.endswith("-shm"):
            continue
        found += [p for p in path.rglob("*") if p.is_file()] if path.is_dir() else [path]
    # An empty log and none are the same.
    found = [p for p in found if p.stat().st_size or not p.name.endswith("-wal")]
    return {p.relative_to(store.parent).as_posix()[len(store.name):] or "store": sha256_file(p) for p in sorted(found)}


def main(argv: Optional[List[str]] = None) -> int:
    from scripts.parity.board import _read_meta, _read_rows, bed_identity, compare_bed

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--confirmed-by", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="a folder that does not exist yet")
    args = parser.parse_args(argv)
    if args.out.exists():
        raise SystemExit(f"{args.out} exists")
    answers = sorted(args.runs.glob("*.jsonl"))
    if not answers:
        raise SystemExit(f"no answers in {args.runs}")

    def one(path: Path) -> dict:
        meta_path = path.with_name(path.stem + ".meta.json")
        meta, rows = json.loads(meta_path.read_text(encoding="utf-8")), _read_rows(path)
        failed = sum(row["status"] != 200 for row in rows)
        if failed or len({row["needle"] for row in rows}) != meta["questions"]:
            raise SystemExit(f"{path.stem}: {len(rows)} of {meta['questions']} questions, {failed} failed")
        store = Path(meta["store_path"])
        now, later = bed_identity(store), args.confirmed_by and args.confirmed_by / path.name
        is_confirmed = later and _read_meta(later).get("store") == now and compare_bed(path, later)["exact"]
        if not now or now != meta["store"] and not is_confirmed:
            raise SystemExit(f"{path.stem}: {store} changed since it was asked")
        return {"questions": meta["questions"], "engine": meta["engine"], "store_name": store.name, "store_bytes": store.stat().st_size,
                "store": store_hashes(store), "answers_sha256": sha256_file(path), "meta_sha256": sha256_file(meta_path)}

    with ThreadPoolExecutor(4) as pool:
        beds = dict(zip((p.stem for p in answers), pool.map(one, answers)))
    args.out.mkdir(parents=True)
    for path in answers:
        for name in (path.name, path.stem + ".meta.json"):
            shutil.copy2(args.runs / name, args.out / name)
    (args.out / KEY_FILE).write_text(json.dumps({"beds": beds}, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{sum(b['questions'] for b in beds.values())} questions, {len(beds)} stores; {KEY_FILE} {sha256_file(args.out / KEY_FILE)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
