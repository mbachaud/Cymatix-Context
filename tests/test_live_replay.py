"""The replay harness keeps each caller's order, waits for writes to be found and counts
the answers that differ between two runs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from benchmarks.live import replay, swarm

REPO = Path(__file__).resolve().parents[1]
BINARY = os.environ.get("CYMATIX_RS")


class Stub(ThreadingHTTPServer):
    """Delivers the documents whose word is in the question. A written document is found
    from the ``late``-th question for it on."""

    daemon_threads = True

    def __init__(self, late: int = 1):
        super().__init__(("127.0.0.1", 0), Handler)
        self.late, self.words, self.asked, self.order = late, {"alpha": "g1", "beta": "g2"}, {}, []
        self.lock = threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        stub = self.server
        with stub.lock:
            if self.path == "/ingest":
                word = body["content"].split()[0]
                stub.words[word] = "new-" + word
                answer = {"gene_ids": ["new-" + word]}
            else:
                query = body["query"]
                stub.order.append(query)
                stub.asked[query] = stub.asked.get(query, 0) + 1
                found = [doc for word, doc in stub.words.items() if word in query.split()
                         and (not doc.startswith("new-") or stub.asked[query] >= stub.late)]
                answer = [{"content": " ".join(found), "agent": {"citations": [{"gene_id": d} for d in found],
                                                               "latency_ms": 1.5}}]
        raw = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def ask(name, query, caller="a", **more):
    return {"id": name, "caller": caller, "path": "/context", "body": {"query": query}, **more}


def test_a_write_is_looked_for_until_it_is_found(monkeypatch):
    monkeypatch.setattr(replay, "FINDABLE_EVERY_S", 0.01)
    stub = Stub(late=3)
    run = replay.Run(stub.url)
    run.in_order([ask("q1", "alpha"),
                  {"id": "w1", "caller": "a", "path": "/ingest", "body": {"content": "gamma memo"}},
                  ask("p1", "gamma", wants="w1")])
    q1, w1, p1 = run.results
    assert (q1["documents"], q1["server_ms"], q1["status"]) == (["g1"], 1.5, 200)
    assert w1["written"] == ["new-gamma"]
    assert p1["found"] and p1["tries"] == 3 and p1["findable_ms"] > 0
    found = replay.summary(run.results)
    assert found["writes_looked_for"] == {"n": 1, "never_found": 0, "found_at_first_try": 0,
                                          "findable_ms": replay.times([p1["findable_ms"]])}
    assert found["paths"]["/context"]["ms"]["n"] == 2 and found["failed"] == 0


def test_a_write_that_never_shows_is_given_up(monkeypatch):
    monkeypatch.setattr(replay, "FINDABLE_EVERY_S", 0.01)
    stub = Stub(late=10**6)
    run = replay.Run(stub.url, findable_timeout=0.05)
    run.in_order([{"id": "w1", "path": "/ingest", "body": {"content": "gamma memo"}}, ask("p1", "gamma", wants="w1")])
    assert run.results[1]["found"] is False
    assert replay.summary(run.results)["writes_looked_for"]["never_found"] == 1


def test_a_swarm_keeps_each_callers_order():
    stub = Stub()
    log = [ask(f"q{i}", f"alpha {caller}{i}", caller) for i in range(20) for caller in "abcd"]
    run = replay.Run(stub.url)
    run.swarm(log)
    assert len(run.results) == 80
    for caller in "abcd":
        assert [q for q in stub.order if q.split()[1][0] == caller] == [f"alpha {caller}{i}" for i in range(20)]


def test_a_server_that_is_gone_counts_as_failed():
    stub = Stub()
    url = stub.url
    stub.shutdown()
    stub.server_close()
    run = replay.Run(url, timeout=2)
    run.in_order([ask("q1", "alpha")])
    assert run.results[0]["status"] == 0 and replay.summary(run.results)["failed"] == 1


def test_compare_counts_what_differs_and_leaves_out_looked_for_writes():
    def row(name, documents, text="t", **more):
        return {"id": name, "path": "/context", "status": 200, "documents": documents, "text": text, **more}

    first = [row("q1", ["a", "b"]), row("q2", ["a", "b"]), row("q3", ["a"]), row("p1", ["x"], found=True)]
    second = [row("q1", ["a", "b"]), row("q2", ["b", "a"]), row("q3", ["c"], "u"), row("p1", ["y"], found=True)]
    found = replay.compare(first, second)
    assert {k: found[k] for k in ("compared", "documents", "order", "first_document", "text")} == {
        "compared": 3, "documents": 1, "order": 2, "first_document": 2, "text": 1}
    assert found["ids"]["documents"] == ["q3"]


def test_percentiles_are_measured_values():
    assert replay.percentile([], 50) is None
    assert replay.percentile([5.0], 99) == 5.0
    values = [float(n) for n in range(1, 101)]
    assert [replay.percentile(values, p) for p in (50, 95, 99, 100)] == [50.0, 95.0, 99.0, 100.0]


def test_every_number_of_callers_gets_the_same_requests():
    questions = [f"question {i}" for i in range(25)]
    one, many = swarm.build_log(questions, 1, 5), swarm.build_log(questions, 8, 5)
    strip = lambda log: sorted((e["id"], json.dumps(e["body"], sort_keys=True)) for e in log)  # noqa: E731
    assert strip(one) == strip(many)
    assert len({e["caller"] for e in many}) == 8 and len({e["caller"] for e in one}) == 1
    by_id = {e["id"]: e for e in many}
    assert by_id["w3"]["caller"] == by_id["p3"]["caller"] and by_id["p3"]["wants"] == "w3"
    assert swarm.marker(3) in by_id["w3"]["body"]["content"] and swarm.marker(3) in by_id["p3"]["body"]["query"]
    assert len({swarm.marker(n) for n in range(2000)}) == 2000
    assert not [e for e in swarm.build_log(questions, 4, 0) if e["path"] == "/ingest"]


def test_question_files_of_three_shapes(tmp_path):
    for number, rows in enumerate((["a", "b"], [{"query": "a"}, {"query": "b"}], {"needles": [{"query": "a"}, {"query": "b"}]})):
        path = tmp_path / f"{number}.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        assert swarm.questions_of(path) == ["a", "b"]
    assert len(swarm.questions_of(REPO / "benchmarks/dogfood/swebench/needles_resolved_swebench_full.json")) > 100


def test_ids_may_not_repeat(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps(ask("q1", "alpha")) + "\n" + json.dumps(ask("q1", "beta")) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        replay.load(log)


@pytest.mark.skipif(not BINARY, reason="CYMATIX_RS names no program")
def test_the_swarm_on_the_test_store(tmp_path):
    questions = tmp_path / "questions.json"
    lines = (REPO / "tests/parity/queries.jsonl").read_text(encoding="utf-8").splitlines()
    texts = [json.loads(line) for line in lines]
    texts = [q["body"]["query"] for q in texts if q["store"] == "store" and q["endpoint"] == "/context"
             and isinstance(q["body"].get("query"), str) and q["body"]["query"].strip()]
    questions.write_text(json.dumps(sorted(set(texts))[:30]), encoding="utf-8")
    out = tmp_path / "receipt.json"
    subprocess.run([sys.executable, str(REPO / "benchmarks/live/swarm.py"), "--rust", BINARY,
                    "--store", str(REPO / "tests/parity/store.db"), "--questions", str(questions),
                    "--callers", "1,8", "--write-every", "5", "--findable-timeout", "20", "--out", str(out)],
                   check=True, capture_output=True, timeout=300)
    found = json.loads(out.read_text(encoding="utf-8"))
    quiet = found["asking_only"]["8"]
    assert quiet["failed"] == 0 and quiet["paths"]["/context"]["server_ms"]["n"] == 30
    assert {k: quiet["against_one_caller"][k] for k in ("documents", "order", "text")} == {
        "documents": 0, "order": 0, "text": 0}
    again = found["same_log_again"]
    assert again["compared"] == 30 and not (again["documents"] or again["order"] or again["text"])
    assert found["asking_only_server"] == {"writable": False, "memos_before": 0, "quiet_s": 0.0}
    for name in ("1", "8"):
        looked = found["asking_and_writing"][name]["writes_looked_for"]
        assert looked == {**looked, "n": 6, "never_found": 0}


@pytest.mark.skipif(not BINARY, reason="CYMATIX_RS names no program")
def test_memos_before_the_asking_only_part(tmp_path):
    questions = tmp_path / "questions.json"
    questions.write_text(json.dumps(["cache eviction policy", "sqlite index vacuum page"]), encoding="utf-8")
    out = tmp_path / "receipt.json"
    subprocess.run([sys.executable, str(REPO / "benchmarks/live/swarm.py"), "--rust", BINARY,
                    "--store", str(REPO / "tests/parity/store.db"), "--questions", str(questions),
                    "--callers", "1", "--write-every", "0", "--writable", "--memos-before", "3",
                    "--work", str(tmp_path / "work"), "--out", str(out)], check=True, capture_output=True, timeout=300)
    found = json.loads(out.read_text(encoding="utf-8"))
    assert found["asking_only_server"] == {"writable": True, "memos_before": 3, "quiet_s": 0.0}
    assert found["asking_only"]["1"]["failed"] == 0 and found["asking_and_writing"] == {}
    import sqlite3
    with sqlite3.connect(tmp_path / "work" / "asking-only" / "store.db") as db:
        stored = db.execute("SELECT count(*) FROM genes WHERE content LIKE 'Depot memo %'").fetchone()[0]
    assert stored == 3
