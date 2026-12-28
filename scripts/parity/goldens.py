"""Record the Python engine's answers, or check an engine against them.

    python scripts/parity/goldens.py record
    python scripts/parity/goldens.py record-indexes
    python scripts/parity/goldens.py check                      # this Python tree
    python scripts/parity/goldens.py check --rust rust/target/release/cymatix
    python scripts/parity/goldens.py check --url http://127.0.0.1:11437 --store store --variant fts

Variants: ``fts`` has no sidecars and searches with SQLite; ``tantivy`` builds
the BM25 and tag sidecars first (``record-indexes`` keeps those Python built,
and every run uses them). The others are ``fts`` under
``tests/parity/config-<variant>.toml``: ``tight`` reaches the budget tiers,
trimming and "know"; ``canonical`` and ``fulltext`` are the other text formats
and ask every fourth question. With ``--url`` the engine is already running on
a copy of that store, with that config and the environment in
``build_fixture.ENV``.

Same answer means: status, ids, order, counts and text identical, and scores
within a relative 1e-9. ``check`` exits 0 only if every question was answered.
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Tuple

if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.parity import recorded
from scripts.parity.build_fixture import ENV, OUT, REPO
from scripts.parity.client import Server, ask, python_answers, start_python_server, start_rust_server

STORES = ("store", "store-parties")
VARIANTS = ("fts", "tantivy", "tight", "canonical", "fulltext")
#: Ask only every n-th question.
EVERY = {"canonical": 4, "fulltext": 4}
REL_TOL = 1e-9
#: Different on every request, or gone in the Rust engine (the PLR head).
IGNORED = ("packet_id", "latency_ms", "plr_confidence")
_MISSING = "<missing>"


@dataclass
class Difference:
    id: str
    stage: str
    path: str
    expected: Any
    actual: Any

    def __str__(self) -> str:
        def short(v: Any) -> str:
            text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            return text if len(text) <= 160 else text[:157] + "..."
        return f"{self.id} [{self.stage}] {self.path}\n    expected {short(self.expected)}\n    actual   {short(self.actual)}"


def config_for(variant: str) -> Path:
    return REPO / "cymatix.toml" if variant in ("fts", "tantivy") else OUT / f"config-{variant}.toml"


def golden_path(variant: str) -> Path:
    return OUT / f"goldens-{variant}.jsonl.gz"


def load_queries(store: Optional[str] = None, variant: str = "fts") -> List[dict]:
    rows = [json.loads(line) for line in (OUT / "queries.jsonl").read_text(encoding="utf-8").splitlines()]
    return [q for q in rows[::EVERY.get(variant, 1)] if store is None or q["store"] == store]


# ── comparing ─────────────────────────────────────────────────────────


def normalise(answer: dict) -> dict:
    """Without per-request values, ``stage_dump`` unpacked, a one-item list opened."""
    def strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k not in IGNORED}
        return [strip(v) for v in value] if isinstance(value, list) else value

    body = strip(answer["body"])
    if isinstance(body, list) and len(body) == 1:
        body = body[0]
    dump = body.pop("stage_dump", None) if isinstance(body, dict) else None
    return {"id": answer["id"], "status": answer["status"],
            "stages": (dump or {}).get("stages", {}), "body": body}


def _first_difference(expected: Any, actual: Any, path: str = "") -> Optional[Tuple[str, Any, Any]]:
    number = (int, float)
    if isinstance(expected, bool) or isinstance(actual, bool):
        return None if expected is actual else (path, expected, actual)
    if isinstance(expected, number) and isinstance(actual, number):
        if isinstance(expected, int) and isinstance(actual, int):
            same = expected == actual
        else:
            same = math.isclose(expected, actual, rel_tol=REL_TOL, abs_tol=1e-15)
        return None if same else (path, expected, actual)
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in [*expected, *(k for k in actual if k not in expected)]:
            if key not in expected or key not in actual:
                return f"{path}.{key}", expected.get(key, _MISSING), actual.get(key, _MISSING)
            found = _first_difference(expected[key], actual[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(expected, list) and isinstance(actual, list):
        for i, (e, a) in enumerate(zip(expected, actual)):
            found = _first_difference(e, a, f"{path}[{i}]")
            if found:
                return found
        if len(expected) != len(actual):
            return f"{path}.length", len(expected), len(actual)
        return None
    return None if type(expected) is type(actual) and expected == actual else (path, expected, actual)


def compare(expected: Iterable[dict], actual: Iterable[dict]) -> List[Difference]:
    """The first difference of every question that differs, in question order.

    Stages are compared in the order the pipeline runs them, before the
    answer, so the stage named is where the two engines parted.
    """
    want = {a["id"]: normalise(a) for a in expected}
    got = {a["id"]: normalise(a) for a in actual}
    if not want:
        return [Difference("-", "-", "expected answers", "at least one", 0)]
    out: List[Difference] = []
    for qid, e in want.items():
        a = got.get(qid)
        if a is None:
            out.append(Difference(qid, "-", "answer", "an answer", _MISSING))
            continue
        if e["status"] != a["status"]:
            out.append(Difference(qid, "-", "status", e["status"], a["status"]))
            continue
        if e["status"] >= 500:  # both crashed: that is not an agreement
            out.append(Difference(qid, "-", "status", "an answer", e["status"]))
            continue
        for stage in [*e["stages"], *(s for s in a["stages"] if s not in e["stages"])]:
            found = _first_difference(e["stages"].get(stage, _MISSING), a["stages"].get(stage, _MISSING))
            if found:
                out.append(Difference(qid, stage, *found))
                break
        else:
            found = _first_difference(e["body"], a["body"])
            if found:
                out.append(Difference(qid, "answer", *found))
    out += [Difference(qid, "-", "question", _MISSING, "an answer") for qid in got if qid not in want]
    return out


# ── running ───────────────────────────────────────────────────────────


def prepare(store: str, variant: str, workdir: Path) -> Path:
    """A private copy of ``store``, with sidecars for ``tantivy``."""
    if variant == "tantivy":
        return recorded.load_files(f"start/tantivy-{store}", workdir / f"{store}-{variant}") / f"{store}.db"
    copy = workdir / f"{store}-{variant}.db"
    shutil.copy2(OUT / f"{store}.db", copy)
    return copy


def record_indexes(workdir: Path) -> None:
    from cymatix_context.storage.sidecars import build_all_sidecars
    from scripts.parity.write_check import settle

    for store in STORES:
        copy = workdir / store / f"{store}.db"
        copy.parent.mkdir()
        shutil.copy2(OUT / f"{store}.db", copy)
        report = build_all_sidecars(str(copy), num_threads=1)
        if report["skipped"] or report["errors"] or not (report["tagidx"] and report["tantivy"]):
            raise RuntimeError(f"sidecars were not built: {report}")
        settle(copy)
        recorded.save_files(f"start/tantivy-{store}", {p.name: p for p in copy.parent.iterdir() if not p.name.endswith(("-wal", "-shm"))})


def answers_from_url(url: str, store: str, variant: str) -> List[dict]:
    return [ask(url, q) for q in load_queries(store, variant)]


def answers_from_python(variant: str, workdir: Path, extra_env: Optional[dict] = None) -> List[dict]:
    return _answers_from(start_python_server, variant, workdir, extra_env)


def answers_from_rust(binary: Path, variant: str, workdir: Path) -> List[dict]:
    return _answers_from(partial(start_rust_server, binary), variant, workdir)


def _answers_from(start: Callable[..., Server], variant: str, workdir: Path,
                  extra_env: Optional[dict] = None) -> List[dict]:
    """Every question, one server per store, in ``queries.jsonl`` order."""
    config = workdir / f"{variant}.toml"
    config.write_text(python_answers(config_for(variant).read_text(encoding="utf-8")), encoding="utf-8")

    def run(store: str) -> List[dict]:
        copy = prepare(store, variant, workdir)
        with start(copy, config, {**ENV, **(extra_env or {})},
                   log=workdir / f"{store}-{variant}.log") as server:
            return answers_from_url(server.url, store, variant)

    with ThreadPoolExecutor(len(STORES)) as pool:
        found = {a["id"]: a for answers in pool.map(run, STORES) for a in answers}
    return [found[q["id"]] for q in load_queries(variant=variant)]


def load_goldens(variant: str, store: Optional[str] = None) -> List[dict]:
    with gzip.open(golden_path(variant), "rt", encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh]
    ids = {q["id"] for q in load_queries(store, variant)}
    return [r for r in rows if r["id"] in ids]


def save_goldens(variant: str, answers: List[dict]) -> None:
    crashed = [a["id"] for a in answers if a["status"] >= 500]
    if crashed:
        raise RuntimeError(f"the engine failed on {', '.join(crashed)}; nothing recorded")
    lines = "".join(json.dumps(_stored(a), ensure_ascii=False, separators=(",", ":")) + "\n" for a in answers)
    # mtime=0 and no name: recording the same answers gives the same bytes.
    with open(golden_path(variant), "wb") as raw, gzip.GzipFile("", "wb", 9, raw, mtime=0) as fh:
        fh.write(lines.encode("utf-8"))


def _stored(answer: dict) -> dict:
    n = normalise(answer)
    body = n["body"]
    if n["stages"]:
        body = {**body, "stage_dump": {"version": 1, "stages": n["stages"]}}
    return {"id": n["id"], "status": n["status"], "body": body}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("record", "record-indexes", "check"))
    parser.add_argument("--variant", choices=VARIANTS, action="append", help="default: all")
    parser.add_argument("--url", help="check an engine that is already running")
    parser.add_argument("--rust", type=Path, metavar="BINARY", help="check this cymatix instead of the Python tree")
    parser.add_argument("--store", choices=STORES, help="the store the engine at --url has open")
    parser.add_argument("--show", type=int, default=20, help="differences to print")
    args = parser.parse_args(argv)
    if bool(args.url) != bool(args.store) or (args.url and (args.action != "check" or len(args.variant or ()) != 1)):
        parser.error("--url needs check, --store and exactly one --variant")
    if args.rust and (args.url or args.action != "check"):
        parser.error("--rust is for check, without --url")

    if args.action == "record-indexes":
        with tempfile.TemporaryDirectory(prefix="cymatix-parity-", ignore_cleanup_errors=True) as tmp:
            record_indexes(Path(tmp))
        return 0
    failed = 0
    with tempfile.TemporaryDirectory(prefix="cymatix-parity-", ignore_cleanup_errors=True) as tmp:
        for variant in args.variant or VARIANTS:
            if args.url:
                answers = answers_from_url(args.url, args.store, variant)
            elif args.rust:
                answers = answers_from_rust(args.rust.resolve(), variant, Path(tmp))
            else:
                answers = answers_from_python(variant, Path(tmp))
            if args.action == "record":
                save_goldens(variant, answers)
                print(f"{variant}: recorded {len(answers)} answers, {golden_path(variant).stat().st_size:,} bytes")
                continue
            differences = compare(load_goldens(variant, args.store), answers)
            failed += len(differences)
            print(f"{variant}: {len(answers)} answers, {len(differences)} differences")
            for d in differences[:args.show]:
                print(d)
    return 1 if failed else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
