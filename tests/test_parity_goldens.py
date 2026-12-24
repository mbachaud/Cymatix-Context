"""The answer checker catches real differences, and Python passes its own goldens."""
from __future__ import annotations

import copy
import os

import pytest

from cymatix_context import native
from scripts.parity import goldens


def answer(qid="q1", status=200, **stages):
    return {"id": qid, "status": status, "body": [{
        "packet_id": "random", "content": "text", "agent": {"latency_ms": 3.2, "hint": "h"},
        "stage_dump": {"version": 1, "stages": stages or {
            "signals": {"domains": ["cache"]},
            "tier.fts5": [["a", 0.5], ["b", 0.25]],
            "ranked": ["a", "b"],
            "packet": {"chars": 4, "text_sha256": "00"},
        }}}]}


def changed(edit):
    other = copy.deepcopy(answer())
    edit(other["body"][0], other["body"][0]["stage_dump"]["stages"])
    return goldens.compare([answer()], [other])


def test_identical_answers_have_no_differences():
    assert goldens.compare([answer()], [answer()]) == []


def test_per_request_values_are_ignored():
    def edit(body, stages):
        body["packet_id"] = "other"
        body["agent"]["latency_ms"] = 99.0
        body["plr_confidence"] = {"log_odds": 1.0}
    assert changed(edit) == []


def test_reports_the_first_differing_stage():
    def edit(body, stages):
        stages["packet"]["chars"] = 5
        stages["tier.fts5"][1][0] = "c"
        body["content"] = "texts"
    found = changed(edit)
    assert [(d.stage, d.path) for d in found] == [("tier.fts5", "[1][0]")]


@pytest.mark.parametrize("factor, same", [(1 + 5e-10, True), (1 + 5e-9, False)])
def test_score_tolerance(factor, same):
    def edit(body, stages):
        stages["tier.fts5"][0][1] *= factor
    assert (changed(edit) == []) is same


def test_counts_have_no_tolerance():
    def edit(body, stages):
        stages["packet"]["chars"] = 5
    assert changed(edit)[0].stage == "packet"


def test_swapped_order_fails_even_with_equal_scores():
    a = answer(ranked=["a", "b"], fused=[["a", 0.5], ["b", 0.5]])
    b = answer(ranked=["a", "b"], fused=[["b", 0.5], ["a", 0.5]])
    assert goldens.compare([a], [b])[0].stage == "fused"


def test_text_difference_outside_the_dump_is_found():
    def edit(body, stages):
        body["content"] = "Text"
    assert [(d.stage, d.path) for d in changed(edit)] == [("answer", ".content")]


@pytest.mark.parametrize("edit", [
    lambda body, stages: stages.pop("ranked"),
    lambda body, stages: stages.update(extra=[]),
    lambda body, stages: stages["ranked"].append("c"),
    lambda body, stages: body.pop("content"),
    lambda body, stages: body.update(content=None),
])
def test_missing_and_extra_parts_fail(edit):
    assert len(changed(edit)) == 1


def test_true_is_not_one():
    a, b = answer(know={"stale": True}), answer(know={"stale": 1})
    assert len(goldens.compare([a], [b])) == 1


def test_missing_question_fails():
    assert goldens.compare([answer("q1"), answer("q2")], [answer("q1")])[0].id == "q2"


def test_unexpected_question_fails():
    assert goldens.compare([answer("q1")], [answer("q1"), answer("q2")])[0].id == "q2"


def test_nothing_to_compare_fails():
    assert goldens.compare([], []) and goldens.compare([answer()], [])


def test_error_status_must_match():
    refused = {"id": "q1", "status": 400, "body": {"error": "No query provided"}}
    assert goldens.compare([refused], [answer()])[0].path == "status"
    other = {**refused, "body": {"error": "no query"}}
    assert goldens.compare([refused], [other])[0].path == ".error"


def test_two_engines_that_crash_alike_do_not_match():
    crash = {"id": "q1", "status": 500, "body": "Internal Server Error"}
    assert goldens.compare([crash], [crash])[0].path == "status"


def test_a_crash_is_never_recorded(monkeypatch, tmp_path):
    monkeypatch.setattr(goldens, "golden_path", lambda variant: tmp_path / "g.jsonl.gz")
    with pytest.raises(RuntimeError, match="q1"):
        goldens.save_goldens("fts", [{"id": "q1", "status": 500, "body": "boom"}])
    assert not (tmp_path / "g.jsonl.gz").exists()


@pytest.mark.parametrize("variant", goldens.VARIANTS)
def test_goldens_cover_every_question(variant):
    ids = [q["id"] for q in goldens.load_queries(variant=variant)]
    rows = goldens.load_goldens(variant)
    assert [r["id"] for r in rows] == ids
    assert len(ids) >= (150 if variant in ("fts", "tantivy", "tight") else 35)
    assert sum(r["status"] == 200 for r in rows) > 0.8 * len(ids)


@pytest.mark.parametrize("variant", goldens.VARIANTS)
def test_answers_that_found_nothing_hold_no_scores(variant):
    """Otherwise the scores are an earlier question's, and depend on thread timing."""
    stages = {a["id"]: goldens.normalise(a)["stages"] for a in goldens.load_goldens(variant)}
    empty = {qid: s["know"] for qid, s in stages.items() if "know" in s and not s.get("ranked")}
    assert empty
    assert {qid: k["top_score"] for qid, k in empty.items() if k["top_score"]} == {}


def texts(variant):
    return {a["id"]: str(goldens.normalise(a)["body"].get("content", "")) for a in goldens.load_goldens(variant)}


def test_the_other_text_formats_are_really_on():
    normal, canonical, fulltext = texts("fts"), texts("canonical"), texts("fulltext")
    assert not any("<DOCUMENT" in t for t in normal.values())
    assert sum("<DOCUMENT" in t for t in canonical.values()) > 20
    # Whole bodies and companion chunks: longer than the trimmed answer, where one was trimmed.
    assert sum(len(t) > len(normal[qid]) for qid, t in fulltext.items()) >= 5


def _needs_native(variant):
    if variant != "tantivy" or os.environ.get("CYMATIX_REQUIRE_NATIVE") == "1":
        return
    # Installed is not enough: CYMATIX_NATIVE=0 turns the extension off.
    status = native.status()
    if not status["available"]:
        pytest.skip(f"native extension unavailable: {status['reason']}")


@pytest.mark.parametrize("variant", goldens.VARIANTS)
def test_python_matches_its_own_goldens(variant, tmp_path):
    _needs_native(variant)
    differences = goldens.compare(goldens.load_goldens(variant), goldens.answers_from_python(variant, tmp_path))
    assert not differences, "\n".join(map(str, differences[:10]))


def test_tantivy_variant_really_uses_the_sidecars(tmp_path):
    """Otherwise it would silently repeat the ``fts`` variant."""
    _needs_native("tantivy")
    fts = {a["id"]: goldens.normalise(a)["stages"].get("tier.fts5") for a in goldens.load_goldens("fts")}
    tantivy = {a["id"]: goldens.normalise(a)["stages"].get("tier.fts5") for a in goldens.load_goldens("tantivy")}
    assert sum(fts[q] != tantivy[q] for q in fts) > 50
