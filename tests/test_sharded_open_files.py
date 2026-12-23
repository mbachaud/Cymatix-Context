"""A sharded store must not run out of file handles at Linux's default limit.

Each open shard holds about 17 (database and WAL handles of its writer,
readers and native scan connections). Linux starts a process with a soft limit
of 1024, so a 101-shard store failed every query with "Too many open files"
although the hard limit allowed far more.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import textwrap
import types

import pytest

INF = -1


def _ensure(n_shards):
    from cymatix_context.open_files import ensure_for_shards

    return ensure_for_shards(n_shards)


def _fake_resource(monkeypatch, soft, hard, refuse_above=None):
    """Install a stand-in ``resource`` module; returns its mutable limits."""
    state = {"limits": (soft, hard), "calls": 0}

    def setrlimit(_which, limits):
        state["calls"] += 1
        if refuse_above is not None and limits[0] > refuse_above:
            raise ValueError("not allowed to raise maximum limit")
        state["limits"] = limits

    monkeypatch.setitem(sys.modules, "resource", types.SimpleNamespace(
        RLIMIT_NOFILE=7, RLIM_INFINITY=INF,
        getrlimit=lambda _which: state["limits"], setrlimit=setrlimit))
    return state


def test_raises_the_soft_limit_and_keeps_the_hard_one(monkeypatch, caplog):
    state = _fake_resource(monkeypatch, 1024, 524288)
    with caplog.at_level(logging.WARNING):
        assert _ensure(101) == 65536
    assert state["limits"] == (65536, 524288)
    assert not caplog.records


def test_stops_at_the_hard_limit_and_warns_when_it_is_too_low(monkeypatch, caplog):
    state = _fake_resource(monkeypatch, 1024, 1500)
    with caplog.at_level(logging.WARNING):
        assert _ensure(101) == 1500
    assert state["limits"] == (1500, 1500)
    assert "101 shards" in caplog.text and "1500" in caplog.text


@pytest.mark.parametrize("soft", [100000, INF])
def test_never_lowers_a_higher_limit(monkeypatch, soft):
    state = _fake_resource(monkeypatch, soft, INF)
    _ensure(101)
    assert state["limits"] == (soft, INF) and state["calls"] == 0


def test_tries_smaller_steps_when_the_system_refuses(monkeypatch):
    """macOS reports an unlimited hard limit but caps each process lower."""
    state = _fake_resource(monkeypatch, 256, INF, refuse_above=10240)
    assert _ensure(101) == 8192
    assert state["limits"] == (8192, INF)


def test_survives_a_system_that_refuses_every_change(monkeypatch, caplog):
    state = _fake_resource(monkeypatch, 1024, 524288, refuse_above=0)
    with caplog.at_level(logging.WARNING):
        assert _ensure(101) == 1024
    assert state["limits"] == (1024, 524288)
    assert "101 shards" in caplog.text


def test_no_op_without_the_resource_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", None)
    assert _ensure(101) is None


_CHILD = """
import resource, sys
from pathlib import Path
from cymatix_context.genome import Genome
from cymatix_context.schemas import ChromatinState, EpigeneticMarkers, Gene, PromoterTags
from cymatix_context.shard_router import ShardRouter
from cymatix_context.shard_schema import init_main_db, open_main_db, register_shard, upsert_fingerprint

root, n = Path(sys.argv[1]), 12
main = open_main_db(str(root / "main.db"))
init_main_db(main)
for i in range(n):
    path = str(root / f"s{i}.db")
    g = Genome(path)
    gid = g.upsert_gene(Gene(
        gene_id="", content=f"Shard {i} explains the walrus protocol.", complement="walrus",
        codons=[], promoter=PromoterTags(domains=["walrus"], entities=[], sequence_index=0),
        epigenetics=EpigeneticMarkers(), chromatin=ChromatinState.OPEN,
        is_fragment=False, source_id=f"s{i}.md"), apply_gate=False)
    g.close()
    register_shard(main, f"s{i}", "reference", path, gene_count=1)
    upsert_fingerprint(main, gene_id=gid, shard_name=f"s{i}", source_id=f"s{i}.md",
                       domains_json='["walrus"]', entities_json="[]", key_values_json="[]")
main.commit()
main.close()
resource.setrlimit(resource.RLIMIT_NOFILE, (40, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
router = ShardRouter(str(root / "main.db"))
found = {g.source_id for g in router.query_genes(["walrus"], [], max_genes=n)}
router.close()
print("FOUND", len(found))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no RLIMIT_NOFILE")
def test_every_shard_answers_when_the_soft_limit_starts_too_low(tmp_path):
    r = subprocess.run([sys.executable, "-c", textwrap.dedent(_CHILD), str(tmp_path)],
                       capture_output=True, text=True, timeout=120)
    assert "FOUND 12" in r.stdout, r.stdout + r.stderr[-2000:]
