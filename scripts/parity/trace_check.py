"""Compare the packet traces two engines write for the same requests.

    python scripts/parity/trace_check.py record
    python scripts/parity/trace_check.py check --rust BINARY

``record`` keeps what Python writes; ``check`` compares Rust with that. Both
engines get the same secret, so equal texts have equal hashes, and answer the
same requests at both levels. Every record has to follow
``docs/specs/packet-trace-v0.schema.json`` and, apart from times, random ids
and what names the engine, be the same. Then Rust adds to a chain that Python
began, and the chain has to be intact.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, List

if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import jsonschema

from scripts.parity import recorded
from scripts.parity.build_fixture import ENV, REPO
from scripts.parity.client import python_ranking, request, start_python_server, start_rust_server
from scripts.parity.goldens import Difference, _first_difference
from scripts.parity.write_check import load_sequence

KEY_FILE, PACKETS_FILE = ".trace_key", "packets.jsonl"
LEVELS = ("metadata", "full")
SCHEMA = json.loads((REPO / "docs" / "specs" / "packet-trace-v0.schema.json").read_text(encoding="utf-8"))
ACTIONS: List[dict] = [
    {"tool_name": "Edit", "session_id": "chat-1", "args": {"path": "straße/ü.py", "n": [1, 2.5, None, True], "a": {"z": 1, "b": "🚀"}}},
    {"tool_name": "Read", "session_id": "nobody", "args": ["a", "é"]},
    {"tool_name": "Bash", "packet_id": "01M4XXXXXXXXXXXXXXXXXXXXXX"},
]


def run(engine: str, level: str, folder: Path, work: Path, binary: Path = Path()) -> List[dict]:
    work.mkdir(parents=True)
    store = work / "store.db"
    recorded.start_store("store.db", store)
    config = work / "cymatix.toml"
    config.write_text(python_ranking((REPO / "cymatix.toml").read_text(encoding="utf-8"))
                      + f"\n[trace]\nlevel = '{level}'\npath = '{folder.as_posix()}'\nhash_chain = true\n",
                      encoding="utf-8")
    env = {k: v for k, v in ENV.items() if k != "CYMATIX_DISABLE_LEARN"}
    start = start_python_server if engine == "python" else (
        lambda *a, **kw: start_rust_server(binary, *a, read_only=False, **kw))
    asked = [r for r in load_sequence() if r["path"] in ("/context", "/context/packet")][:45]
    # Python must have counted the store before the first record.
    before = len(records(folder))
    with start(store, config, env, log=work / "engine.log") as server:
        for line in asked:
            request(server.url + line["path"], line["body"])
        for action in ACTIONS:
            assert request(server.url + "/trace/action", action)["status"] == 200
        expected = before + sum(1 for r in asked if str(r["body"].get("query") or "").strip()) + len(ACTIONS)
        # Records are written behind the answers, so both views may lag.
        _wait_for(lambda: len(records(folder)), expected, str(folder))
        _wait_for(lambda: len(request(server.url + "/trace/recent?limit=500")["body"]), expected, "/trace/recent")
    return records(folder)[before:]


def _wait_for(count: Callable[[], int], expected: int, where: str) -> None:
    deadline = time.monotonic() + 20
    while (found := count()) < expected:
        if time.monotonic() > deadline:
            raise RuntimeError(f"{found} of {expected} records in {where}")
        time.sleep(0.05)


def records(folder: Path) -> List[dict]:
    path = folder / PACKETS_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def is_intact(path: Path) -> bool:
    """Whether every line names the hash of the line before it."""
    lines = [line for line in path.read_text(encoding="utf-8").split("\n") if line]
    return bool(lines) and all(json.loads(line).get("prev_hash") == hashlib.sha256(before.encode("utf-8")).hexdigest()
                               for before, line in zip(lines, lines[1:]))


def comparable(record: dict, first_ids: dict) -> dict:
    out = {k: v for k, v in record.items() if k not in ("pipeline_request_id", "prev_hash", "replay", "timing_ms")}
    # Random ids become the place they first appeared in.
    if out["packet_id"]:
        out["packet_id"] = first_ids.setdefault(out["packet_id"], len(first_ids))
    if out["event"] == "action":
        out["ts"] = None
    return out


def compare(python: List[dict], rust: List[dict]) -> List[Difference]:
    out: List[Difference] = []
    ids: Any = ({}, {})
    if len(python) != len(rust):
        out.append(Difference("-", "trace", "records", len(python), len(rust)))
    for n, (a, b) in enumerate(zip(python, rust), 1):
        for record in (a, b):
            if record["event"] == "packet":
                # Python has not counted the store when the first ones are made.
                replay = {k: v for k, v in record["replay"].items() if v is not None}
                jsonschema.validate({**record, "replay": replay}, SCHEMA)
        found = _first_difference(comparable(a, ids[0]), comparable(b, ids[1]))
        if found:
            out.append(Difference(f"record {n}", "trace", *found))
    counted = [r["replay"] for r in python if r["event"] == "packet" and r["replay"]["doc_count"] is not None]
    if counted:
        same = {k: counted[-1][k] for k in ("index_fingerprint", "doc_count")}
        for n, record in enumerate(rust, 1):
            if record["event"] == "packet" and any(record["replay"][k] != v for k, v in same.items()):
                out.append(Difference(f"record {n}", "trace", "replay", same, record["replay"]))
                break
    return out


def _folder(path: Path, began: str = "") -> Path:
    path.mkdir()
    (path / KEY_FILE).write_bytes(bytes(range(32)))
    if began:
        (path / PACKETS_FILE).write_text(began, encoding="utf-8", newline="\n")
    return path


def _run_all(engine: str, root: Path, binary: Path = Path()) -> List[List[dict]]:
    with ThreadPoolExecutor(len(LEVELS)) as pool:
        return list(pool.map(lambda level: run(engine, level, root / level, root / f"run-{level}", binary),
                             [_folder(root / level).name for level in LEVELS]))


def record(root: Path) -> None:
    kept = dict(zip(LEVELS, _run_all("python", root)))
    for level in LEVELS:
        if not is_intact(root / level / PACKETS_FILE):
            raise RuntimeError(f"Python's chain is broken at level {level}; nothing recorded")
    began = (root / "metadata" / PACKETS_FILE).read_text(encoding="utf-8")
    recorded.save_json("trace", {"records": kept, "metadata_file": began})


def check(root: Path, binary: Path) -> int:
    failed, kept = 0, recorded.load_json("trace")
    for level, found in zip(LEVELS, _run_all("rust", root, binary)):
        differences = compare(kept["records"][level], found)
        failed += len(differences)
        print(f"{level}: {len(kept['records'][level])} records, {len(differences)} differences")
        for d in differences[:10]:
            print(d)
    _folder(root / "continued", kept["metadata_file"])
    added = run("rust", "metadata", root / "continued", root / "run-on", binary)
    failed += not added
    for name in (*LEVELS, "continued"):
        intact = is_intact(root / name / PACKETS_FILE)
        failed += not intact
        print(f"chain {name}: {len(records(root / name))} records, {'intact' if intact else 'BROKEN'}")
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("record", help="run Python and keep what it writes")
    actions.add_parser("check").add_argument("--rust", type=Path, required=True, metavar="BINARY")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="cymatix-trace-", ignore_cleanup_errors=True) as tmp:
        if args.action == "record":
            record(Path(tmp))
            return 0
        return 1 if check(Path(tmp), args.rust.resolve()) else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
