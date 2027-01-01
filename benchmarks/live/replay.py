"""Replays a log of requests against a running server and records what came back.

    python benchmarks/live/replay.py run --url http://127.0.0.1:11500 --log LOG.jsonl --out RUN.jsonl
    python benchmarks/live/replay.py compare RUN_A.jsonl RUN_B.jsonl

A log is one JSON object per line, in the order things happen:

    {"id": "q7", "caller": "agent-3", "path": "/context", "body": {"query": "..."}}
    {"id": "w2", "caller": "agent-3", "path": "/ingest", "body": {"content": "..."}}
    {"id": "p2", "caller": "agent-3", "path": "/context", "body": {...}, "wants": "w2"}

``has`` is a text: whether what was delivered holds it is recorded.

``caller`` is who sends it; without ``--swarm`` the callers take turns in log order, with it
every caller has a thread and only each caller's own order is kept. ``wants`` names an earlier
write of the same caller: the request is repeated until it delivers a document of that write,
and the time since the write was answered is recorded.

The server writes to its store, so give it a copy. ``swarm.py`` beside this file builds such
logs from a question file and runs them with rising numbers of callers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from scripts.parity.client import request  # noqa: E402

Event = Dict[str, Any]
Result = Dict[str, Any]

#: How long a request with ``wants`` is repeated, and how often.
FINDABLE_TIMEOUT_S = 120.0
FINDABLE_EVERY_S = 0.25


def load(path: Path) -> List[Event]:
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    seen = set()
    for event in events:
        if event["id"] in seen:
            raise SystemExit(f"{path}: the id {event['id']!r} is there twice")
        seen.add(event["id"])
    return events


def delivered(path: str, body: Any) -> Tuple[str, List[str], Optional[float]]:
    """The text, the documents in their order and the server's own time, as far as the
    answer of this path has them."""
    if path == "/context" and isinstance(body, list) and body:
        agent = body[0].get("agent") or {}
        return (body[0].get("content") or "",
                [c["gene_id"] for c in agent.get("citations") or []], agent.get("latency_ms"))
    if path == "/context/packet" and isinstance(body, dict):
        items = [i["gene_id"] for part in ("verified", "stale_risk") for i in body.get(part) or []]
        return "", items, body.get("latency_ms")
    return "", [], None


def written(body: Any) -> List[str]:
    """The ids an ingest answered with."""
    if not isinstance(body, dict):
        return []
    ids = body.get("gene_ids") or body.get("document_ids") or []
    one = body.get("gene_id") or body.get("document_id")
    return [*ids, *([one] if one else [])]


def send(url: str, event: Event, timeout: float) -> Tuple[Dict[str, Any], float]:
    started = time.perf_counter()
    try:
        answer = request(url + event["path"], event.get("body"), timeout, event.get("method"))
    except OSError as error:  # refused, reset, timed out: an answer too, and counted
        answer = {"status": 0, "body": str(error)}
    return answer, (time.perf_counter() - started) * 1000.0


class Run:
    """One replay. ``results`` are in the order the answers came."""

    def __init__(self, url: str, timeout: float = 120.0, findable_timeout: float = FINDABLE_TIMEOUT_S):
        self.url, self.timeout, self.findable_timeout = url, timeout, findable_timeout
        self.results: List[Result] = []
        self._lock = threading.Lock()
        #: id of a write -> (its documents, when its answer came)
        self._writes: Dict[str, Tuple[List[str], float]] = {}
        self._start = time.perf_counter()

    def one(self, event: Event) -> Result:
        sent_at = time.perf_counter() - self._start
        answer, ms = send(self.url, event, self.timeout)
        text, documents, server_ms = delivered(event["path"], answer["body"])
        result: Result = {
            "id": event["id"], "caller": event.get("caller", ""), "path": event["path"],
            "status": answer["status"], "sent_at_s": round(sent_at, 4), "ms": round(ms, 3),
            "server_ms": server_ms, "documents": documents,
            "text": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else "",
        }
        if event["path"] == "/ingest":
            ids = written(answer["body"])
            result["written"] = ids
            with self._lock:
                self._writes[event["id"]] = (ids, time.perf_counter())
        if "has" in event:
            result["has"] = event["has"] in text
        if "wants" in event:
            result.update(self._wait_for(event, documents))
        with self._lock:
            self.results.append(result)
        return result

    def _wait_for(self, event: Event, documents: List[str]) -> Dict[str, Any]:
        with self._lock:
            wanted, answered = self._writes.get(event["wants"], ([], time.perf_counter()))
        tries = 1
        while not set(wanted) & set(documents):
            if not wanted or time.perf_counter() - answered > self.findable_timeout:
                return {"found": False, "tries": tries, "findable_ms": None}
            time.sleep(FINDABLE_EVERY_S)
            answer, _ = send(self.url, event, self.timeout)
            documents = delivered(event["path"], answer["body"])[1]
            tries += 1
        return {"found": True, "tries": tries, "findable_ms": round((time.perf_counter() - answered) * 1000.0, 1)}

    def in_order(self, events: Iterable[Event]) -> None:
        for event in events:
            self.one(event)

    def swarm(self, events: Iterable[Event]) -> None:
        """Every caller in a thread of its own; all start together."""
        mine: Dict[str, List[Event]] = defaultdict(list)
        for event in events:
            mine[event.get("caller", "")].append(event)
        gate = threading.Barrier(len(mine))

        def work(own: List[Event]) -> None:
            gate.wait()
            self.in_order(own)

        threads = [threading.Thread(target=work, args=(own,), daemon=True) for own in mine.values()]
        self._start = time.perf_counter()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    @property
    def seconds(self) -> float:
        return time.perf_counter() - self._start


def percentile(values: List[float], share: float) -> Optional[float]:
    """Nearest rank, so every number reported is one that was measured."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * share // 100))  # ceiling
    return round(ordered[int(rank) - 1], 3)


def times(values: List[float]) -> Dict[str, Any]:
    return {"n": len(values), "p50": percentile(values, 50), "p95": percentile(values, 95),
            "p99": percentile(values, 99), "max": percentile(values, 100)}


def summary(results: List[Result], seconds: Optional[float] = None) -> Dict[str, Any]:
    """Times by path as the caller saw them (``ms``) and as the server counted them
    (``server_ms``, Cymatix alone), failed requests, and how soon writes were found."""
    by_path: Dict[str, List[Result]] = defaultdict(list)
    for result in results:
        by_path[result["path"]].append(result)
    found: Dict[str, Any] = {"requests": len(results), "failed": sum(r["status"] != 200 for r in results), "paths": {}}
    if seconds:
        found["seconds"] = round(seconds, 2)
        found["requests_per_second"] = round(len(results) / seconds, 2)
    for path, rows in sorted(by_path.items()):
        good = [r for r in rows if r["status"] == 200]
        found["paths"][path] = {
            "failed": len(rows) - len(good),
            "ms": times([r["ms"] for r in good]),
            "server_ms": times([r["server_ms"] for r in good if r.get("server_ms") is not None]),
        }
    probes = [r for r in results if "found" in r]
    if probes:
        waits = [r["findable_ms"] for r in probes if r["found"]]
        found["writes_looked_for"] = {
            "n": len(probes), "never_found": sum(not r["found"] for r in probes),
            "found_at_first_try": sum(r["found"] and r["tries"] == 1 for r in probes),
            "findable_ms": times(waits),
        }
    return found


def compare(first: List[Result], second: List[Result], paths: Tuple[str, ...] = ("/context", "/context/packet"),
            ) -> Dict[str, Any]:
    """Requests of both runs whose answers differ. Requests that look for a write are left
    out: the documents they deliver have the ids of that run."""
    def asked(results: List[Result]) -> Dict[str, Result]:
        return {r["id"]: r for r in results if r["path"] in paths and "found" not in r}

    a, b = asked(first), asked(second)
    both = sorted(set(a) & set(b))
    differing = {
        "status": [i for i in both if a[i]["status"] != b[i]["status"]],
        "documents": [i for i in both if set(a[i]["documents"]) != set(b[i]["documents"])],
        "order": [i for i in both if a[i]["documents"] != b[i]["documents"]],
        "first_document": [i for i in both if a[i]["documents"][:1] != b[i]["documents"][:1]],
        "text": [i for i in both if a[i]["text"] != b[i]["text"]],
    }
    return {"compared": len(both), "only_in_one": len(set(a) ^ set(b)),
            **{name: len(ids) for name, ids in differing.items()},
            "ids": {name: ids[:20] for name, ids in differing.items() if ids}}


def read_results(path: Path) -> List[Result]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_results(path: Path, results: List[Result]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in results), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="send a log to a server")
    run.add_argument("--url", required=True)
    run.add_argument("--log", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--swarm", action="store_true", help="every caller at once, each in its own order")
    run.add_argument("--timeout", type=float, default=120.0)
    both = commands.add_parser("compare", help="count the answers that differ between two runs")
    both.add_argument("first", type=Path)
    both.add_argument("second", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        replay = Run(args.url.rstrip("/"), args.timeout)
        (replay.swarm if args.swarm else replay.in_order)(load(args.log))
        write_results(args.out, replay.results)
        print(json.dumps(summary(replay.results, replay.seconds), indent=1))
    else:
        found = compare(read_results(args.first), read_results(args.second))
        print(json.dumps(found, indent=1))
        if found["documents"] or found["order"] or found["text"] or found["status"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
