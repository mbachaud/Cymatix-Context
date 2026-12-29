"""scripts/model_backfill: a long run that can be stopped, killed and carried on.

The model is a stand-in: a small web server that answers as Ollama does. It
notes every piece it was asked for, so a piece written twice shows.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "scripts" / "model_backfill"
sys.path.insert(0, str(TOOL))
import backfill  # noqa: E402

FAKE = r'''
import json, os, re, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
asked, bad, crash = sys.argv[1], sys.argv[2], sys.argv[3]
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, code, body):
        b = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        self.send(200, {"/api/tags": {"models": [{"name": "m", "digest": os.environ.get("FAKE_DIGEST", "0123456789abcdef")}]},
                        "/api/version": {"version": "0.0-fake"}, "/api/ps": {"models": []}}[self.path])
    def do_POST(self):
        text = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"][0]["content"].split("<<<")[1]
        name = re.search(r"piece \d+", text)
        with open(asked, "a") as f: f.write((name.group() if name else "probe") + "\n")
        if os.path.exists(crash): os._exit(3)
        if name and name.group() in bad.split(","): return self.send(500, {"error": "no"})
        time.sleep(float(os.environ.get("FAKE_DELAY", "0")))
        lines = ["ABOUT: a", "NAMES: b"] + [f"Q{i}: q{i}?" for i in range(1, 6)]
        self.send(200, {"message": {"content": "\n".join(lines)}, "prompt_eval_count": 1, "eval_count": 2, "done_reason": "stop"})
ThreadingHTTPServer(("127.0.0.1", int(os.environ["OLLAMA_HOST"].split(":")[1])), H).serve_forever()
'''


def text(i):
    return f"piece {i} " + "with enough words to be worth writing about"


@pytest.fixture
def job(tmp_path):
    store = tmp_path / "store.db"
    c = sqlite3.connect(store)
    c.execute("create table genes(gene_id text primary key, content text, source_id text)")
    rows = [(f"g{i}", text(i), f"C:\\x\\corpus\\f{i}.txt") for i in range(30)]
    rows += [("short", "tiny", "C:\\x\\corpus\\s.txt"), ("twin", text(3), "C:\\x\\corpus\\f3.txt")]
    c.executemany("insert into genes values (?,?,?)", rows)
    c.commit()
    c.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "fake.py").write_text(FAKE)
    folder = tmp_path / "job"
    folder.mkdir()

    def write(bad="", **more):
        (folder / "job.json").write_text(json.dumps({
            "name": "Test", "store": str(store), "model": "m", "port": port, "gpu_free_mb": 0,
            "server": [sys.executable, str(tmp_path / "fake.py"), str(tmp_path / "asked"), bad, str(tmp_path / "crash")], **more}))
    write()
    return type("J", (), {"folder": folder, "store": store, "tmp": tmp_path, "port": port, "write": staticmethod(write),
                          "asked": staticmethod(lambda: [a for a in (tmp_path / "asked").read_text().split("\n") if a and a != "probe"])})


def start(job, **env):
    return subprocess.Popen([sys.executable, str(TOOL / "backfill.py"), "run", str(job.folder)], env={**os.environ, **env},
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def until(what, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        got = what()
        if got:
            return got
        time.sleep(.05)
    raise AssertionError("waited too long")


def snap(job):
    return backfill.snapshot(job.folder)


def port_open(job):
    with socket.socket() as s:
        s.settimeout(.5)
        return s.connect_ex(("127.0.0.1", job.port)) == 0


def test_prompt_is_the_tested_one():
    """The text saved so far was written with this prompt. A change here starts every job over."""
    assert backfill.prompts.SHA == "fbfe6f0a1a628fe5"


def test_does_nothing_before_start(job):
    assert start(job).wait(30) == 0
    assert snap(job)["state"] == "new"
    assert not (job.tmp / "asked").exists()


def test_whole_run(job):
    backfill.resume(job.folder)
    assert start(job).wait(60) == 0
    s = snap(job)
    assert (s["state"], s["done"], s["todo"], s["short"], s["same"], s["failed"]) == ("finished", 30, 0, 1, 1, 0)
    assert sorted(job.asked()) == sorted(f"piece {i}" for i in range(30))
    rows = [json.loads(l) for l in backfill.export(job.folder)]
    r = next(r for r in rows if r["id"] == "g7")
    assert r["key"] == backfill.key("f7.txt", text(7)).hex()
    assert r["model"] == "0123456789ab" and r["reply"].startswith("ABOUT: a")
    assert not port_open(job)


def test_pause_frees_the_server_and_resume_carries_on(job):
    backfill.resume(job.folder)
    p = start(job, FAKE_DELAY="0.1")
    until(lambda: snap(job)["done"] >= 5)
    assert snap(job)["state"] == "writing"
    backfill.pause(job.folder)
    assert p.wait(20) == 0
    s = snap(job)
    assert s["state"] == "paused" and 5 <= s["done"] < 30
    assert not port_open(job)
    assert start(job).wait(30) == 0 and snap(job)["done"] == s["done"]      # the ten-minute check leaves a paused job alone
    backfill.resume(job.folder)
    assert start(job).wait(60) == 0
    assert snap(job)["done"] == 30 and len(job.asked()) == 30               # nothing written twice


def test_killed_run_carries_on(job):
    backfill.resume(job.folder)
    p = start(job, FAKE_DELAY="0.1")
    until(lambda: snap(job)["done"] >= 5)
    p.kill()
    p.wait()
    if sys.platform == "win32":
        until(lambda: not port_open(job))                                   # the model server goes with it
        until(lambda: snap(job)["state"] == "stopped", backfill.SILENT + 10)
    else:
        subprocess.run(["pkill", "-f", str(job.tmp / "fake.py")])
    assert start(job).wait(60) == 0
    assert snap(job)["done"] == 30
    assert len(job.asked()) <= 31                                           # at most the piece in flight again


def test_second_runner_leaves_at_once(job):
    backfill.resume(job.folder)
    p = start(job, FAKE_DELAY="0.2")
    until(lambda: snap(job)["done"] >= 1)
    assert start(job).wait(20) == 0
    assert p.poll() is None
    backfill.pause(job.folder)
    p.wait(20)


def test_timed_pause_ends_by_itself(job):
    backfill.pause(job.folder, hours=1)
    assert start(job).wait(30) == 0
    assert snap(job)["state"] == "paused" and snap(job)["resume_at"] > time.time() + 3000
    backfill.pause(job.folder, hours=1e-9)
    assert start(job).wait(60) == 0
    assert snap(job)["done"] == 30


def test_bad_pieces_are_set_aside(job):
    job.write(bad="piece 4,piece 5,piece 6,piece 7")
    backfill.resume(job.folder)
    assert start(job).wait(60) == 0
    s = snap(job)
    assert (s["state"], s["done"], s["failed"]) == ("finished", 26, 4)
    assert job.asked().count("piece 4") == 3


def test_dead_server_uses_up_no_pieces(job):
    (job.tmp / "crash").write_text("")
    backfill.resume(job.folder)
    assert start(job).wait(90) == 0
    s = snap(job)
    assert s["state"] == "stuck" and s["note"] and s["failed"] == 0 and s["todo"] == 30
    (job.tmp / "crash").unlink()
    assert start(job).wait(60) == 0                                         # what the ten-minute check does
    assert snap(job)["state"] == "finished" and snap(job)["done"] == 30


def test_another_model_under_the_same_name_stops_it(job):
    backfill.resume(job.folder)
    p = start(job, FAKE_DELAY="0.1")
    until(lambda: snap(job)["done"] >= 2)
    backfill.pause(job.folder)
    p.wait(20)
    n = snap(job)["done"]
    backfill.resume(job.folder)
    assert start(job, FAKE_DIGEST="ffffffffffffffff").wait(60) == 0
    s = snap(job)
    assert s["state"] == "stuck" and "model" in s["note"] and s["done"] == n


def test_a_port_in_use_gets_no_pieces(job):
    with socket.socket() as s:                                              # holds the port and never answers
        s.bind(("127.0.0.1", job.port))
        s.listen()
        backfill.resume(job.folder)
        assert start(job).wait(30) == 0
    assert snap(job)["state"] == "stuck" and str(job.port) in snap(job)["note"]
    assert not (job.tmp / "asked").exists()


def test_missing_store_is_said(job):
    job.write(store=str(job.tmp / "gone.db"))
    backfill.resume(job.folder)
    assert start(job).wait(30) == 0
    assert snap(job)["state"] == "stuck" and "gone.db" in snap(job)["note"]
    assert not (job.tmp / "gone.db").exists()


def test_saved_lines_are_taken_over(job):
    k = backfill.key("f7.txt", text(7)).hex()
    old = job.tmp / "old.jsonl"
    row = {"key": k, "id": "g7", "model": "0123456789ab", "prompt": backfill.prompts.SHA, "reply": "ABOUT: old", "in": 1, "out": 1, "s": 1.5}
    old.write_text(json.dumps(row) + "\n" + json.dumps({**row, "prompt": "another", "key": "00" * 32}) + "\n")
    assert backfill.take_over(job.folder, old) == 1
    backfill.resume(job.folder)
    assert start(job).wait(60) == 0
    assert "piece 7" not in job.asked() and snap(job)["done"] == 30


def test_store_is_only_read(job):
    before = job.store.read_bytes()
    backfill.resume(job.folder)
    assert start(job).wait(60) == 0
    assert job.store.read_bytes() == before
