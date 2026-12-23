"""Ask a running engine the release questions, and compare two such runs.

    python scripts/parity/board.py run --url URL --bed NAME --questions FILE --gold FILE --out DIR/NAME.jsonl
    python scripts/parity/board.py import-receipt --receipt FILE --out DIR/NAME.jsonl
    python scripts/parity/board.py compare --a DIR --b DIR --out REPORT.json

Works on any engine that serves ``/context`` and ``/admin/config-dump`` and was
started with ``CYMATIX_STAGE_DUMP=1`` (the final ranking comes from the stage
dump). Start it on a *copy* of the bed: the Python engine writes to its store.

``run`` appends one JSON line per question and carries on where it stopped, but
only for the same engine build, bed and questions. ``import-receipt`` turns a
release receipt from ``ablation_ladder.py`` into the same shape; such receipts
have no text hash, so ``compare`` then says it did not compare the text.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.parity.client import request

FIELDS = ("status", "final_rank_of_first_gold", "delivered_gene_ids", "delivered_chars",
          "delivered_gold", "text_sha256")
STAGES = ["ranked"]
EDGE_BYTES = 64 * 1024 * 1024
RETRIES = 3
RETRY_WAIT_S = 2.0


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bed_identity(path: Path) -> Optional[Dict[str, Any]]:
    """Size and a hash of both ends: enough to tell beds apart without reading 13 GB."""
    if not path.is_file():
        return None
    size = path.stat().st_size
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        digest.update(fh.read(EDGE_BYTES))
        if size > EDGE_BYTES:
            fh.seek(max(EDGE_BYTES, size - EDGE_BYTES))
            digest.update(fh.read(EDGE_BYTES))
    return {"path": str(path), "bytes": size, "sha256_edges": digest.hexdigest()}


def _read_rows(path: Path) -> List[dict]:
    """Finished rows; a last line cut off by a crash is dropped."""
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                break
    return rows


def _row(needle: dict, gold: set, answer: dict, wall_ms: float) -> dict:
    body = answer["body"][0] if isinstance(answer["body"], list) and answer["body"] else answer["body"]
    ok = answer["status"] == 200 and isinstance(body, dict)
    if ok and "stage_dump" not in body:
        raise SystemExit("the engine returned no stage dump: start it with CYMATIX_STAGE_DUMP=1")
    ranked = body["stage_dump"]["stages"].get("ranked", []) if ok else []
    delivered = (body.get("delivery") or {}).get("delivered_gene_ids", []) if ok else []
    text = body.get("content", "") if ok else ""
    return {
        "needle": needle["name"], "status": answer["status"],
        "final_rank_of_first_gold": next((i for i, g in enumerate(ranked, 1) if g in gold), None),
        "delivered_gene_ids": delivered, "delivered_chars": len(text),
        "delivered_gold": int(any(g in gold for g in delivered)),
        "text_sha256": _sha256(text.encode("utf-8", "surrogatepass")), "wall_ms": round(wall_ms, 3),
    }


def _ask(url: str, body: dict, timeout: float) -> Tuple[dict, int]:
    """The answer and how many times the connection had to be made again.

    Only a lost connection is retried, never an answer: the request is
    read-only, and an engine that is really gone still ends the run.
    """
    for attempt in range(RETRIES + 1):
        try:
            return request(url, body, timeout=timeout), attempt
        except (OSError, http.client.HTTPException) as exc:
            if attempt == RETRIES or isinstance(exc, TimeoutError):
                raise exc if isinstance(exc, OSError) else ConnectionError(repr(exc)) from exc
            print(f"connection lost ({exc!r}); trying again", flush=True)
            time.sleep(RETRY_WAIT_S)
    raise AssertionError("unreachable")


def cmd_run(args: argparse.Namespace) -> int:
    questions_raw, gold_raw = args.questions.read_bytes(), args.gold.read_bytes()
    needles = json.loads(questions_raw)["needles"][: args.limit or None]
    gold = {k: set(v) for k, v in json.loads(gold_raw).items()}
    if not needles:
        raise SystemExit("no questions in " + str(args.questions))
    if len({n["name"] for n in needles}) != len(needles):
        raise SystemExit("two questions share a name in " + str(args.questions))

    dump = request(args.url + "/admin/config-dump", timeout=300)
    if dump["status"] != 200:
        raise SystemExit(f"/admin/config-dump answered {dump['status']}")
    dump = dump["body"]
    # What makes two partial runs the same run.
    identity = {
        "bed": args.bed, "engine": dump["engine"], "config_sha256": _sha256(
            json.dumps(dump["config"], sort_keys=True, default=str).encode("utf-8")),
        "store_path": dump["genome"]["path"], "total_genes": dump["genome"].get("total_genes"),
        "questions_sha256": _sha256(questions_raw), "gold_sha256": _sha256(gold_raw), "questions": len(needles),
    }
    meta_path = args.out.with_name(args.out.stem + ".meta.json")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if meta_path.exists():
        before = json.loads(meta_path.read_text(encoding="utf-8"))
        changed = [k for k, v in identity.items() if before.get(k) != json.loads(json.dumps(v))]
        if changed:
            raise SystemExit(f"{args.out} belongs to another run (different: {', '.join(changed)})")
    elif args.out.exists():
        raise SystemExit(f"{args.out} exists without its meta file; not adding to it")
    else:
        meta = {**identity, "store": bed_identity(Path(dump["genome"]["path"])), "config_dump": dump,
                "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        meta_path.write_text(json.dumps(meta, indent=1, default=str), encoding="utf-8")

    rows = _read_rows(args.out)
    done = {r["needle"] for r in rows}
    args.out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    failed = sum(r["status"] != 200 for r in rows)
    last_print = time.monotonic()
    with open(args.out, "a", encoding="utf-8") as fh:
        for i, needle in enumerate(needles, 1):
            if needle["name"] in done:
                continue
            t0 = time.perf_counter()
            answer, retries = _ask(args.url + "/context", {
                "query": needle["query"], "clean": True, "read_only": True,
                "ignore_delivered": True, "stage_dump": STAGES}, args.timeout)
            row = _row(needle, gold.get(needle["name"], set()), answer, (time.perf_counter() - t0) * 1000)
            if retries:
                row["retries"] = retries
            failed += row["status"] != 200
            fh.write(json.dumps(row) + "\n")
            fh.flush()
            if time.monotonic() - last_print > 30:
                last_print = time.monotonic()
                print(f"{args.bed}: {i}/{len(needles)}", flush=True)
    print(f"{args.bed}: {len(needles)} questions, {failed} failed", flush=True)
    return 1 if failed else 0


def cmd_import(args: argparse.Namespace) -> int:
    per_query = json.loads(args.receipt.read_text(encoding="utf-8"))["arms"][0]["per_query"]
    if not per_query:
        raise SystemExit("the receipt has no questions")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    keep = ("needle", *(f for f in FIELDS if f in per_query[0]))
    args.out.write_text("".join(json.dumps({k: q[k] for k in keep}) + "\n" for q in per_query), encoding="utf-8")
    return 0


def compare_bed(a_path: Path, b_path: Path) -> dict:
    a = {r["needle"]: r for r in _read_rows(a_path)}
    b = {r["needle"]: r for r in _read_rows(b_path)}
    shared = [n for n in a if n in b]
    fields = [f for f in FIELDS if all(f in side[n] for side in (a, b) for n in shared)]
    different: Counter = Counter()
    examples = []
    for n in shared:
        diff = [f for f in fields if a[n][f] != b[n][f]]
        different.update(diff)
        if diff and len(examples) < 20:
            examples.append({"needle": n, "fields": diff})
    # A run that stopped early is short on that side: its meta file knows the full count.
    want = [json.loads(m.read_text(encoding="utf-8"))["questions"]
            for m in (p.with_name(p.stem + ".meta.json") for p in (a_path, b_path)) if m.exists()]
    complete = bool(shared) and len(a) == len(b) == len(shared) and all(w == len(shared) for w in want)
    return {
        "questions": len(shared), "only_in_a": len(a) - len(shared), "only_in_b": len(b) - len(shared),
        "complete": complete, "different": dict(different), "questions_different": sum(
            any(a[n][f] != b[n][f] for f in fields) for n in shared),
        "not_compared": [f for f in FIELDS if f not in fields],
        "delivered_gold": [sum(r["delivered_gold"] for r in side.values()) for side in (a, b)],
        "examples": examples, "exact": complete and not different,
    }


def cmd_compare(args: argparse.Namespace) -> int:
    beds = sorted({p.stem for d in (args.a, args.b) for p in d.glob("*.jsonl")})
    report = {"a": str(args.a), "b": str(args.b), "beds": {
        bed: compare_bed(args.a / f"{bed}.jsonl", args.b / f"{bed}.jsonl") for bed in beds}}
    report["questions"] = sum(r["questions"] for r in report["beds"].values())
    report["exact"] = bool(beds) and all(r["exact"] for r in report["beds"].values())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"{'bed':20} {'questions':>9} {'different':>9}  detail")
    for bed, r in report["beds"].items():
        detail = " ".join(f"{k}={v}" for k, v in r["different"].items())
        if not r["complete"]:
            detail += f" INCOMPLETE (only a: {r['only_in_a']}, only b: {r['only_in_b']})"
        if r["not_compared"]:
            detail += f" not compared: {', '.join(r['not_compared'])}"
        print(f"{bed:20} {r['questions']:>9} {r['questions_different']:>9}  {detail}")
    print("EXACT" if report["exact"] else "NOT EXACT", f"on {report['questions']} questions")
    return 0 if report["exact"] else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="ask an engine every question")
    run.add_argument("--url", required=True)
    run.add_argument("--bed", required=True)
    run.add_argument("--questions", type=Path, required=True)
    run.add_argument("--gold", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--limit", type=int, default=0, help="first N questions only (0 = all)")
    run.add_argument("--timeout", type=float, default=300.0, help="seconds per question")
    imp = sub.add_parser("import-receipt", help="convert a release receipt")
    imp.add_argument("--receipt", type=Path, required=True)
    imp.add_argument("--out", type=Path, required=True)
    cmp_ = sub.add_parser("compare", help="compare two folders of runs")
    cmp_.add_argument("--a", type=Path, required=True)
    cmp_.add_argument("--b", type=Path, required=True)
    cmp_.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    return {"run": cmd_run, "import-receipt": cmd_import, "compare": cmd_compare}[args.action](args)


if __name__ == "__main__":
    sys.exit(main())
