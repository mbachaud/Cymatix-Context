"""``cymatix report`` on traces of the Python version, which a store may still lie beside.

Needs a built ``cymatix``; see ``test_rust_ingest_command.py``. What the report must not hold is mostly tested in
``rust/cymatix/tests/report.rs``.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from scripts.parity import tape
from scripts.parity.client import NO_WINDOW, clean_env
from tests.test_rust_ingest_command import BINARY, REPO

pytestmark = pytest.mark.skipif(BINARY is None, reason="no cymatix program")

QUERY = "zebracrossing authentication flamingo"
TEXT = "Zebracrossing authentication flamingo tokens are rotated nightly."


def python_traces(traces: Path, level: str) -> dict:
    """The file the Python server wrote for one question, one action and one label."""
    from cymatix_context.config import TraceConfig
    from tests.conftest import make_client, make_cymatix_config, make_gene
    client = make_client(make_cymatix_config(trace=TraceConfig(path=str(traces), level=level, hash_chain=True)))
    client.app.state.cymatix.genome.upsert_gene(make_gene(TEXT, domains=QUERY.split(), gene_id="tracegene00000001"))
    answer = client.post("/context", json={"query": QUERY, "session_id": "jane-session"})
    assert answer.status_code == 200
    packet = answer.json()[0]["packet_id"]
    action = {"session_id": "jane-session", "tool_name": "jane_tool", "args": {"jane_path": "C:/jane"}}
    assert client.post("/trace/action", json=action).status_code == 200
    tracer = client.app.state.packet_tracer
    tracer.emit_label(packet, "benign", evidence={"reason": "jane said so"})
    tracer.close()
    return {"packet": packet, "text": (traces / "packets.jsonl").read_text(encoding="utf-8")}


@pytest.fixture(params=["metadata", "full"])
def place(request, tmp_path, monkeypatch):
    """A folder with these traces, and settings that name it."""
    for name in ("CYMATIX_TRACE_ENABLED", "CYMATIX_TRACE_LEVEL", "CYMATIX_TRACE_PATH"):
        monkeypatch.delenv(name, raising=False)
    traces = tmp_path / "traces"
    kept = tape.answer("traces", lambda: python_traces(tmp_path / "python", request.param))
    traces.mkdir()
    (traces / "packets.jsonl").write_text(kept["text"], encoding="utf-8", newline="\n")
    (tmp_path / "cymatix.toml").write_text(f"[trace]\npath = '{traces.as_posix()}'\n", encoding="utf-8")
    return tmp_path, kept["packet"]


def report(folder: Path, *args: str) -> tuple[str, dict]:
    out = folder / "report.json"
    out.unlink(missing_ok=True)
    env = clean_env({"HOME": str(folder), "USERPROFILE": str(folder), "APPDATA": str(folder)})
    subprocess.run([str(BINARY), "report", *args, "--no-network", "--out", str(out)], check=True, capture_output=True,
                   timeout=60, env=env, cwd=folder, creationflags=NO_WINDOW)
    text = out.read_text(encoding="utf-8")
    return text, json.loads(text)


def test_traces_of_the_python_server(place):
    folder, packet = place
    for args in ((), (packet,)):
        text, made = report(folder, *args)
        label, action, first = made["traces"]["records"]
        assert [r["event"] for r in (first, action, label)] == ["packet", "action", "label"]
        assert {r["packet_id"] for r in (first, action, label)} == {packet}
        assert label["labels"] == ["benign"]
        assert action["session"] == first["session"] == "session-1"
        assert first["documents"][0]["document"] == "document-1"
        assert first["documents"][0]["tiers"]
        # Python times the parts of an answer in its traces as well.
        assert first["ms"]["stages"]["express"] >= 0 and first["ms"]["searches"]
        assert first["version"]
        for word in ("zebracrossing", "flamingo", "jane", "tracegene"):
            assert word not in text.lower()


def test_every_name_python_writes_is_known(place):
    """A tier or part that the report leaves out for want of its name would be missing without a word."""
    folder, _ = place
    lines = (folder / "traces" / "packets.jsonl").read_text(encoding="utf-8").splitlines()
    written = json.loads(lines[0])
    shown = report(folder)[1]["traces"]["records"][-1]
    assert set(shown["ms"]["stages"]) == set(written["timing_ms"]["stages"])
    assert set(shown["ms"]["searches"]) == set(written["timing_ms"]["signals"])
    assert set(shown["found_by"]) == set(written["pool"])
    assert set(shown["documents"][0]["tiers"]) == set(written["chunks"][0]["lane_contribs"])
    # Those that did not run for this question.
    def all_names():
        source = "".join((REPO / "cymatix_context" / name).read_text(encoding="utf-8") for name in ("knowledge_store.py", "context_manager.py"))
        return sorted(set(re.findall(r'\b(?:_sig|_stage_timer)\(\s*"(\w+)"', source))
                      | set(re.findall(r'tier_contrib\.setdefault\(\w+, \{\}\)\["(\w+)"\]', source)))
    names = tape.answer("names", all_names)
    assert len(names) > 20
    known = (REPO / "rust" / "cymatix-core" / "src" / "report.rs").read_text(encoding="utf-8")
    assert not {name for name in names if f'"{name}"' not in known}
