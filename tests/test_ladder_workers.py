"""Ablation ladder --workers N / --checkpoint-dir: sharded, checkpointed, resumable.

A ladder run that dies mid-bed used to lose everything (the receipt is written
once, at the end) and ran one query at a time. These tests pin the contract of
the sharded mode:

- the receipt is the serial receipt with only timing fields different
  (per-needle records in the same needle order, same aggregates);
- each shard appends one checkpoint line per needle as it goes;
- a rerun skips needles already in its shard's checkpoint and still produces
  the full receipt.
No external services.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from cymatix_context.knowledge_store import KnowledgeStore
from tests.conftest import make_gene

ROOT = Path(__file__).resolve().parents[1]


def _load_ladder():
    spec = importlib.util.spec_from_file_location(
        "ablation_ladder_workers", ROOT / "benchmarks" / "dogfood" / "erb" / "ablation_ladder.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


ladder = _load_ladder()

WORDS = [
    ["zebracrossing", "authentication", "flamingo"],
    ["quasar", "telemetry", "pelican", "rotation"],
    ["marmalade", "checkpoint", "walrus", "ledger"],
    ["harbor", "lantern", "octopus", "invoice"],
    ["glacier", "compiler", "badger", "pipeline"],
    ["meadow", "firmware", "heron", "throttle"],
]
# Timing fields: the only ones allowed to differ between a serial and a sharded run.
TIMING_RECORD = ("wall_ms", "signal_ms", "stage_provenance")
TIMING_ROW = ("latency_ms", "signal_ms_median", "errors", "warmup_ran")


@pytest.fixture
def bed(tmp_path):
    db = tmp_path / "bed.db"
    store = KnowledgeStore(str(db))
    for i, d in enumerate(WORDS):
        text = " ".join(w.capitalize() for w in d) + " notes are kept in the archive."
        store.upsert_gene(make_gene(text, domains=d, gene_id=f"wrk{i:013d}"))
    store.close()
    needles = [{"name": f"n{i}", "query": " ".join(d)} for i, d in enumerate(WORDS)]
    (tmp_path / "needles.json").write_text(json.dumps({"needles": needles}), encoding="utf-8")
    gold = {f"n{i}": [f"wrk{i:013d}"] for i in range(len(WORDS))}
    (tmp_path / "gold.json").write_text(json.dumps(gold), encoding="utf-8")
    (tmp_path / "cfg.toml").write_text("[budget]\nmax_genes_per_turn = 4\n", encoding="utf-8")
    return tmp_path


def _run(bed, out_name, *extra):
    out = bed / out_name
    rc = ladder.main([
        "--genome", str(bed / "bed.db"), "--resolved", str(bed / "needles.json"),
        "--gold", str(bed / "gold.json"), "--config", str(bed / "cfg.toml"),
        "--limit", "0", "--k", "4", "--arms", "baseline", "--per-query",
        "--out", str(out), *extra,
    ])
    assert rc == 0
    return json.loads(out.read_text(encoding="utf-8"))


def _strip(receipt):
    """The receipt minus timing: what must match between serial and sharded."""
    arm = dict(receipt["arms"][0])
    for f in TIMING_ROW:
        arm.pop(f, None)
    arm["per_query"] = [{k: v for k, v in r.items() if k not in TIMING_RECORD}
                        for r in arm["per_query"]]
    return arm


def test_cli_exposes_workers_and_checkpoint_dir():
    help_text = ladder.build_parser().format_help()
    assert "--workers" in help_text
    assert "--checkpoint-dir" in help_text


def test_sharded_receipt_matches_serial_except_timing(bed):
    serial = _run(bed, "serial.json")
    assert serial["arms"][0]["recall_at_k"] > 0, "fixture must retrieve gold"
    sharded = _run(bed, "sharded.json", "--workers", "2", "--checkpoint-dir", str(bed / "ck"))

    assert _strip(sharded) == _strip(serial)
    assert [r["needle"] for r in sharded["arms"][0]["per_query"]] == [f"n{i}" for i in range(len(WORDS))]
    assert sharded["workers"] == 2
    assert "workers" not in serial  # default receipt shape unchanged
    # one checkpoint line per needle, split across the two shards
    lines = [l for p in sorted((bed / "ck").glob("baseline.shard*.jsonl"))
             for l in p.read_text(encoding="utf-8").splitlines() if l]
    assert sorted(json.loads(l)["record"]["needle"] for l in lines) == [f"n{i}" for i in range(len(WORDS))]


def test_resume_skips_checkpointed_needles(bed, monkeypatch):
    serial = _run(bed, "serial.json")
    full = _run(bed, "first.json", "--workers", "1", "--checkpoint-dir", str(bed / "ck"))
    assert _strip(full) == _strip(serial)

    # Simulate a run killed after two needles: keep only the first two checkpoint lines.
    ck = bed / "ck" / "baseline.shard0.jsonl"
    kept = [l for l in ck.read_text(encoding="utf-8").splitlines() if l][:2]
    ck.write_text("\n".join(kept) + "\n", encoding="utf-8")
    for marker in (bed / "ck").glob("*.done.json"):
        marker.unlink()

    from cymatix_context.context_manager import CymatixContextManager
    queried = []
    orig = CymatixContextManager.build_context

    def counting(self, query, *a, **kw):
        queried.append(query)
        return orig(self, query, *a, **kw)

    monkeypatch.setattr(CymatixContextManager, "build_context", counting)
    resumed = _run(bed, "resumed.json", "--workers", "1", "--checkpoint-dir", str(bed / "ck"))

    # 1 untimed warmup + the 4 needles not yet checkpointed; n0 and n1 are not re-run.
    timed = queried[1:]
    assert sorted(timed) == sorted(" ".join(d) for d in WORDS[2:])
    assert _strip(resumed) == _strip(serial)


def test_completed_shard_is_not_rerun(bed, monkeypatch):
    _run(bed, "first.json", "--workers", "1", "--checkpoint-dir", str(bed / "ck"))
    from cymatix_context.context_manager import CymatixContextManager
    calls = []
    monkeypatch.setattr(CymatixContextManager, "build_context",
                        lambda self, q, *a, **kw: calls.append(q))
    again = _run(bed, "again.json", "--workers", "1", "--checkpoint-dir", str(bed / "ck"))
    assert calls == []
    assert len(again["arms"][0]["per_query"]) == len(WORDS)
