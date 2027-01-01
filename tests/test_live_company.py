"""The company stream of ``benchmarks/live/company.py``."""
import json
import os
from pathlib import Path

import pytest

from benchmarks.live import company

RUST = os.environ.get("CYMATIX_RS")


def test_a_seed_gives_the_same_log():
    first = company.build_log(company.simulate(3, 24), 3)
    assert first == company.build_log(company.simulate(3, 24), 3)
    assert first != company.build_log(company.simulate(4, 24), 4)
    assert len({event["id"] for event in first}) == len(first)


def test_a_rewritten_paper_is_deleted_first_and_a_question_names_its_versions():
    log = company.build_log(company.simulate(1, 36), 1)
    by_id = {event["id"]: event for event in log}
    place = {event["id"]: n for n, event in enumerate(log)}
    kinds = {event["kind"] for event in log if "kind" in event}
    assert kinds == {"new", "changed", "settled", "gone"}
    for event in log:
        if event.get("kind") == "changed":
            source = event["source"]
            assert event["old"] and event["right"] not in event["old"]
            assert by_id[event["right"]]["body"]["metadata"]["source_id"] == source
            assert event["has"] in by_id[event["right"]]["body"]["content"]
            before = log[place[event["right"]] - 1]
            assert before["path"] == "/admin/documents/delete" and before["body"] == {"source_id": source}
        if event.get("kind") == "gone":
            assert "right" not in event and event["old"]
        if "kind" in event:
            assert event["has"] not in event["body"]["query"]
    appended = company.build_log(company.simulate(1, 36), 1, revise="append")
    deletes = [e for e in appended if e["path"] == "/admin/documents/delete"]
    assert deletes and len(deletes) < sum(e["path"] == "/admin/documents/delete" for e in log)


def test_events_of_the_game_make_papers(tmp_path: Path):
    events = [
        {"type": "employee_hired", "game_date": "1980-01-D2", "details": {"name": "Ann Lee", "team": "Core",
                                                                          "salary": 4000, "role": "Programmer"}},
        {"type": "contract_accepted", "game_date": "1980-01-D3", "details": {
            "work_id": 7, "company": "Acme", "software_type": "Game", "initial": 1000, "done": 12000, "months": 3,
            "team": "Core"}},
        {"type": "dialog_dismissed", "game_date": "1980-01-D4", "details": {}},
        {"type": "contract_completed", "game_date": "1980-01-D20", "details": {
            "company": "Acme", "status": "Fulfilled", "income": 12000, "final_result": 0.8, "bugs": 3}},
        {"type": "new_month", "game_date": "1980-01-D28", "details": {"year": 1980, "month": 1, "money": 50000,
                                                                      "business_reputation": 0.2}},
    ]
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    log = company.build_log(company.read_events(path), questions_per_month=4)
    sources = [e["body"]["metadata"]["source_id"] for e in log if e["path"] == "/ingest"]
    assert sources == ["hr/ann-lee.md", "contracts/sow-7.md", "contracts/closeout-7.md", "finance/month-1980-01.md"]
    assert any("kind" in e for e in log)


def test_score_counts_right_old_and_nothing():
    log = [
        {"id": "w0", "path": "/ingest", "month": "1980-01"}, {"id": "w1", "path": "/ingest", "month": "1980-02"},
        {"id": "q1", "path": "/context", "month": "1980-02", "kind": "changed", "right": "w1", "old": ["w0"]},
        {"id": "q2", "path": "/context", "month": "1980-02", "kind": "gone", "old": ["w0"]},
    ]
    results = [
        {"id": "w0", "path": "/ingest", "status": 200, "written": ["a"], "documents": []},
        {"id": "w1", "path": "/ingest", "status": 200, "written": ["b"], "documents": []},
        {"id": "q1", "path": "/context", "status": 200, "documents": ["b", "a"], "has": True, "server_ms": 2.0},
        {"id": "q2", "path": "/context", "status": 200, "documents": [], "has": False, "server_ms": 4.0},
    ]
    found = company.score(log, results)
    assert found["by_kind"]["changed"] == {"n": 1, "right_paper": 1, "value_in_text": 1, "old_version": 1, "nothing": 0}
    assert found["by_kind"]["gone"] == {"n": 1, "right_paper": 0, "value_in_text": 0, "old_version": 0, "nothing": 1}
    assert found["by_year"]["1980"]["n"] == 1


@pytest.mark.skipif(not RUST, reason="needs CYMATIX_RS")
def test_a_year_against_the_program(tmp_path: Path):
    log = company.build_log(company.simulate(1, 12), 1)
    first = company.replay(Path(RUST), log, tmp_path / "first")
    found = company.score(log, first)
    assert found["failed"] == 0
    assert found["by_kind"]["changed"]["old_version"] == 0
    assert found["by_kind"]["changed"]["right_paper"] == found["by_kind"]["changed"]["n"]
    second = company.replay(Path(RUST), log, tmp_path / "second")
    again = company.compare(first, second, paths=("/context",))
    assert not (again["documents"] or again["order"] or again["text"] or again["status"])
    appended = company.build_log(company.simulate(1, 12), 1, revise="append")
    kept = company.score(appended, company.replay(Path(RUST), appended, tmp_path / "append"))
    assert kept["by_kind"]["changed"]["old_version"] > 0
