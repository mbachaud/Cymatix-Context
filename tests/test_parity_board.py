"""The board runner records what was delivered and refuses to pass on nothing."""
from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts.parity import board

QUESTIONS = [{"name": f"n{i}", "query": f"question {i}"} for i in range(4)]
GOLD = {"n0": ["g1"], "n1": ["g2"], "n2": ["zz"], "n3": ["g1"]}


class Stub(ThreadingHTTPServer):
    """An engine that delivers g1 and g2 for every question."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.asked: list[dict] = []
        self.fail_on: set[str] = set()
        self.commit = "aaaa"
        self.text = "delivered text"
        self.settings = {"test_now": 1798000000.0, "math": "loops", "hash_seed": "0"}
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.reply(200, {"engine": {"version": "1", "commit": self.server.commit}, "config": {},
                         "test_settings": self.server.settings,
                         "genome": {"path": "stub.db", "total_genes": 2}})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.asked.append(body)
        if body["query"] in self.server.fail_on:
            return self.reply(500, {"error": "boom"})
        self.reply(200, [{
            "content": self.server.text, "delivery": {"delivered_gene_ids": ["g1", "g2"]},
            "stage_dump": {"version": 1, "stages": {"ranked": ["g2", "g1", "g3"]}}}])


@pytest.fixture
def stub():
    server = Stub()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def inputs(tmp_path):
    (tmp_path / "q.json").write_text(json.dumps({"needles": QUESTIONS}), encoding="utf-8")
    (tmp_path / "g.json").write_text(json.dumps(GOLD), encoding="utf-8")
    return tmp_path


def run(stub, inputs, out="a/locomo.jsonl", **extra):
    argv = ["run", "--url", stub.url, "--bed", "locomo", "--questions", str(inputs / "q.json"),
            "--gold", str(inputs / "g.json"), "--out", str(inputs / out)]
    for key, value in extra.items():
        argv += [f"--{key}", str(value)]
    return board.main(argv), inputs / out


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_records_rank_text_and_delivery(stub, inputs, monkeypatch):
    monkeypatch.setenv("CYMATIX_ADMIN_PASSWORD", "hunter2")  # receipts get shared
    code, out = run(stub, inputs)
    assert code == 0
    first, _, missing, _ = rows(out)
    assert first["final_rank_of_first_gold"] == 2
    assert first["delivered_gene_ids"] == ["g1", "g2"]
    assert first["delivered_gold"] == 1
    assert first["delivered_chars"] == len("delivered text")
    assert first["text_sha256"] == hashlib.sha256(b"delivered text").hexdigest()
    assert missing["final_rank_of_first_gold"] is None and missing["delivered_gold"] == 0
    meta = json.loads((out.parent / "locomo.meta.json").read_text(encoding="utf-8"))
    assert meta["questions"] == 4 and meta["engine"]["commit"] == "aaaa"
    assert "hunter2" not in json.dumps(meta)


def test_asks_read_only_without_elision(stub, inputs):
    run(stub, inputs)
    assert all(b["clean"] and b["read_only"] and b["ignore_delivered"] for b in stub.asked)


def test_resume_skips_finished_questions(stub, inputs):
    _, out = run(stub, inputs)
    out.write_text("".join(out.read_text(encoding="utf-8").splitlines(keepends=True)[:3]), encoding="utf-8")
    stub.asked.clear()
    code, _ = run(stub, inputs)
    assert code == 0
    assert [b["query"] for b in stub.asked] == ["question 3"]
    assert [r["needle"] for r in rows(out)] == ["n0", "n1", "n2", "n3"]


def test_resume_survives_a_half_written_line(stub, inputs):
    _, out = run(stub, inputs)
    lines = out.read_text(encoding="utf-8").splitlines(keepends=True)
    out.write_text("".join(lines[:2]) + lines[2][:20], encoding="utf-8")
    assert run(stub, inputs)[0] == 0
    assert [r["needle"] for r in rows(out)] == ["n0", "n1", "n2", "n3"]


def test_resume_refuses_another_engine(stub, inputs):
    run(stub, inputs)
    stub.commit = "bbbb"
    with pytest.raises(SystemExit, match="another run"):
        run(stub, inputs)


def test_server_error_is_recorded_and_fails_the_run(stub, inputs):
    stub.fail_on = {"question 1"}
    code, out = run(stub, inputs)
    assert code == 1
    assert [r["status"] for r in rows(out)] == [200, 500, 200, 200]


def test_a_dropped_connection_is_retried_and_noted(stub, inputs, monkeypatch):
    monkeypatch.setattr(board, "RETRY_WAIT_S", 0)
    answer, dropped = Handler.do_POST, []

    def drop_first(self):
        if not dropped:
            dropped.append(1)
            self.connection.close()  # no status line: the client sees a broken connection
            return None
        return answer(self)

    monkeypatch.setattr(Handler, "do_POST", drop_first)
    code, out = run(stub, inputs)
    assert code == 0
    assert [r.get("retries", 0) for r in rows(out)] == [1, 0, 0, 0]


def test_an_engine_that_is_gone_stops_the_run(stub, inputs, monkeypatch):
    monkeypatch.setattr(board, "RETRY_WAIT_S", 0)
    monkeypatch.setattr(Handler, "do_POST", lambda self: self.connection.close())
    with pytest.raises(OSError):
        run(stub, inputs)


def test_a_missing_dump_fails_loudly(stub, inputs, monkeypatch):
    # The engine was started without CYMATIX_STAGE_DUMP=1: ranks would all be None.
    monkeypatch.setattr(Handler, "do_POST", lambda self: (
        self.rfile.read(int(self.headers["Content-Length"])), self.reply(200, [{"content": "x"}])))
    with pytest.raises(SystemExit, match="CYMATIX_STAGE_DUMP"):
        run(stub, inputs)


def test_zero_questions_fails(stub, inputs):
    (inputs / "q.json").write_text('{"needles": []}', encoding="utf-8")
    with pytest.raises(SystemExit, match="no questions"):
        run(stub, inputs)


def compare(inputs, a="a", b="b"):
    return board.main(["compare", "--a", str(inputs / a), "--b", str(inputs / b),
                       "--out", str(inputs / "report.json")])


def test_identical_runs_compare_equal(stub, inputs):
    run(stub, inputs)
    run(stub, inputs, out="b/locomo.jsonl")
    assert compare(inputs) == 0
    report = json.loads((inputs / "report.json").read_text(encoding="utf-8"))
    assert report["beds"]["locomo"]["questions"] == 4 and report["exact"] is True


def test_text_only_change_is_flagged(stub, inputs):
    run(stub, inputs)
    stub.text = "delivered next"  # same length, same ids
    run(stub, inputs, out="b/locomo.jsonl")
    assert compare(inputs) == 1
    report = json.loads((inputs / "report.json").read_text(encoding="utf-8"))
    assert report["beds"]["locomo"]["different"] == {"text_sha256": 4}


def test_a_short_side_fails(stub, inputs):
    run(stub, inputs)
    _, out = run(stub, inputs, out="b/locomo.jsonl")
    out.write_text("".join(out.read_text(encoding="utf-8").splitlines(keepends=True)[:2]), encoding="utf-8")
    assert compare(inputs) == 1


def test_a_missing_bed_or_empty_folder_fails(stub, inputs):
    run(stub, inputs)
    (inputs / "b").mkdir()
    assert compare(inputs) == 1
    (inputs / "c").mkdir()
    assert compare(inputs, "b", "c") == 1


def test_release_receipt_compares_without_text(stub, inputs):
    _, out = run(stub, inputs)
    keep = ("needle", "final_rank_of_first_gold", "delivered_gene_ids", "delivered_chars", "delivered_gold")
    receipt = {"arms": [{"per_query": [{k: r[k] for k in keep} for r in rows(out)]}]}
    (inputs / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    assert board.main(["import-receipt", "--receipt", str(inputs / "receipt.json"),
                       "--out", str(inputs / "b" / "locomo.jsonl")]) == 0
    assert compare(inputs) == 0
    report = json.loads((inputs / "report.json").read_text(encoding="utf-8"))
    assert report["beds"]["locomo"]["not_compared"] == ["status", "text_sha256"]
    assert report["verdict"] == "EXACT EXCEPT TEXT"


def edit_rows(path, edit):
    changed = rows(path)
    for i, row in enumerate(changed):
        edit(i, row)
    path.write_text("".join(json.dumps(r) + "\n" for r in changed), encoding="utf-8")


def edit_meta(path, **changes):
    meta_path = path.with_name(path.stem + ".meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.update(changes)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


@pytest.fixture
def two_runs(stub, inputs):
    _, a = run(stub, inputs)
    _, b = run(stub, inputs, out="b/locomo.jsonl")
    return a, b


def test_two_runs_that_failed_the_same_way_do_not_pass(stub, inputs):
    stub.fail_on = {q["query"] for q in QUESTIONS}
    run(stub, inputs)
    run(stub, inputs, out="b/locomo.jsonl")
    assert compare(inputs) == 1


def test_one_row_without_a_field_does_not_hide_the_others(two_runs, inputs):
    def edit(i, row):
        row.pop("text_sha256") if i == 0 else row.update(text_sha256="changed")
    edit_rows(two_runs[1], edit)
    assert compare(inputs) == 1


def test_a_real_run_may_not_lack_a_field(two_runs, inputs):
    edit_rows(two_runs[1], lambda i, row: row.pop("text_sha256"))
    assert compare(inputs) == 1


def test_a_run_without_its_meta_file_fails(two_runs, inputs):
    two_runs[1].with_name("locomo.meta.json").unlink()
    assert compare(inputs) == 1


@pytest.mark.parametrize("field", ["questions_sha256", "gold_sha256", "total_genes", "test_settings"])
def test_runs_over_different_inputs_fail(two_runs, inputs, field):
    edit_meta(two_runs[1], **{field: "other"})
    assert compare(inputs) == 1
    report = json.loads((inputs / "report.json").read_text(encoding="utf-8"))
    assert report["beds"]["locomo"]["different_inputs"] == [field]


def test_beds_that_were_expected_must_be_there(two_runs, inputs):
    argv = ["compare", "--a", str(inputs / "a"), "--b", str(inputs / "b"), "--out", str(inputs / "report.json")]
    assert board.main([*argv, "--beds", "locomo"]) == 0
    assert board.main([*argv, "--beds", "locomo,cosqa"]) == 1
    assert board.main([*argv, "--beds", "release"]) == 1


def test_resume_refuses_another_clock(stub, inputs):
    run(stub, inputs)
    stub.settings = {**stub.settings, "test_now": None}
    with pytest.raises(SystemExit, match="test_settings"):
        run(stub, inputs)
