"""Compare the packet traces two engines write for the same requests.

    python scripts/parity/trace_check.py --rust BINARY

Both engines get the same secret, so equal texts have equal hashes, and
answer the same requests at both levels. Every record has to follow
``docs/specs/packet-trace-v0.schema.json`` and, apart from times, random ids
and what names the engine, be the same. Then Rust adds to a chain that Python
began, and Python's own check has to accept the result.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, List

if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import jsonschema

from cymatix_context.telemetry.trace import KEY_FILE, PACKETS_FILE, verify_chain
from scripts.parity.build_fixture import ENV, OUT, REPO
from scripts.parity.client import request, start_python_server, start_rust_server
from scripts.parity.goldens import Difference, _first_difference
from scripts.parity.write_check import _bring_up_to_date, load_sequence

SCHEMA = json.loads((REPO / "docs" / "specs" / "packet-trace-v0.schema.json").read_text(encoding="utf-8"))
ACTIONS: List[dict] = [
    {"tool_name": "Edit", "session_id": "chat-1", "args": {"path": "straße/ü.py", "n": [1, 2.5, None, True], "a": {"z": 1, "b": "🚀"}}},
    {"tool_name": "Read", "session_id": "nobody", "args": ["a", "é"]},
    {"tool_name": "Bash", "packet_id": "01M4XXXXXXXXXXXXXXXXXXXXXX"},
]


def run(engine: str, level: str, folder: Path, work: Path, binary: Path) -> List[dict]:
    work.mkdir(parents=True)
    store = work / "store.db"
    shutil.copy2(OUT / "store.db", store)
    _bring_up_to_date(store)
    config = work / "cymatix.toml"
    config.write_text((REPO / "cymatix.toml").read_text(encoding="utf-8")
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rust", type=Path, required=True, metavar="BINARY")
    binary = parser.parse_args().rust.resolve()
    failed = 0
    with tempfile.TemporaryDirectory(prefix="cymatix-trace-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        jobs = [(e, level) for level in ("metadata", "full") for e in ("python", "rust")]
        folders = {job: root / "-".join(job) for job in jobs}
        for folder in folders.values():
            folder.mkdir()
            (folder / KEY_FILE).write_bytes(bytes(range(32)))
        with ThreadPoolExecutor(4) as pool:
            found = dict(zip(jobs, pool.map(
                lambda job: run(*job, folders[job], root / f"run-{'-'.join(job)}", binary), jobs)))
        for level in ("metadata", "full"):
            differences = compare(found["python", level], found["rust", level])
            failed += len(differences)
            print(f"{level}: {len(found['python', level])} records, {len(differences)} differences")
            for d in differences[:10]:
                print(d)
        run("rust", "metadata", folders["python", "metadata"], root / "run-on", binary)
        for name, folder in {**{"-".join(j): f for j, f in folders.items()}}.items():
            intact = verify_chain(folder / PACKETS_FILE)
            failed += not intact
            print(f"chain {name}: {len(records(folder))} records, {'intact' if intact else 'BROKEN'}")
    return 1 if failed else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
