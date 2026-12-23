"""The stage dump records every stage and never changes the answer."""
from __future__ import annotations

import hashlib

import pytest

from cymatix_context.config import BudgetConfig, CymatixConfig, GenomeConfig, RetrievalConfig, RibosomeConfig
from cymatix_context.context_manager import CymatixContextManager
from cymatix_context.context_packet import build_context_packet
from cymatix_context.retrieval.stage_dump import current_dump, dump_stages
from tests.conftest import make_gene

QUERIES = ["cache eviction policy", "how does the splice step work", "zzzz-no-match", "port"]

CORE = {
    "classify", "signals", "query_terms", "fts_terms", "tier.tag_exact", "tier.fts5",
    "fused", "combined", "ranked", "retrieved", "refined", "budget", "spliced", "packet",
}


def _manager(path: str) -> CymatixContextManager:
    return CymatixContextManager(CymatixConfig(
        ribosome=RibosomeConfig(enabled=False),
        budget=BudgetConfig(max_genes_per_turn=4),
        genome=GenomeConfig(path=path, cold_start_threshold=5),
        retrieval=RetrievalConfig(filename_anchor_enabled=True, bm25_shortlist_enabled=True),
    ))


@pytest.fixture
def manager(tmp_path):
    mgr = _manager(str(tmp_path / "store.db"))
    for i in range(12):
        mgr.genome.upsert_gene(make_gene(
            f"Cache eviction note {i}: the policy evicts the oldest entry first.\n" * (i + 1),
            domains=["cache", "eviction"], entities=["policy", f"note{i}"], gene_id=f"cache{i:011d}"))
    mgr.genome.upsert_gene(make_gene(
        "The splice step trims each document to its target size.",
        domains=["splice"], entities=["splice", "step"], gene_id="splice0000000000"))
    mgr.genome.upsert_gene(make_gene(
        "The server listens on port 11437.", domains=["server"], entities=["port"], gene_id="port000000000000"))
    yield mgr
    mgr.close()


def run_dumped(mgr, query, only=None):
    with dump_stages(only) as dump:
        window = mgr.build_context(query, read_only=True, ignore_delivered=True)
    return window, dump.as_dict()


@pytest.mark.parametrize("query", QUERIES)
def test_dump_does_not_change_the_answer(manager, query):
    plain = manager.build_context(query, read_only=True, ignore_delivered=True)
    dumped, _ = run_dumped(manager, query)
    assert dumped.expressed_context == plain.expressed_context
    assert dumped.expressed_gene_ids == plain.expressed_gene_ids


def test_normal_query_records_every_core_stage(manager):
    window, d = run_dumped(manager, "cache eviction policy")
    assert window.expressed_gene_ids
    assert CORE <= set(d["stages"])
    assert d["order"] == list(d["stages"])
    assert d["version"] == 1


def test_ranked_matches_store_publication(manager):
    _, d = run_dumped(manager, "cache eviction policy")
    assert d["stages"]["ranked"] == manager.genome.last_ranked_ids


def test_packet_describes_the_delivered_text(manager):
    window, d = run_dumped(manager, "cache eviction policy")
    packet = d["stages"]["packet"]
    assert packet["text_sha256"] == hashlib.sha256(window.expressed_context.encode()).hexdigest()
    assert packet["chars"] == len(window.expressed_context)
    assert packet["gene_ids"] == window.expressed_gene_ids


def test_no_match_records_the_packet_but_no_ranking(manager):
    _, d = run_dumped(manager, "zzzz-no-match")
    assert "packet" in d["stages"]
    assert "ranked" not in d["stages"]


def test_only_limits_the_stages(manager):
    _, d = run_dumped(manager, "cache eviction policy", only=["ranked"])
    assert set(d["stages"]) == {"ranked"}


def test_no_dump_outside_the_context(manager):
    run_dumped(manager, "port")
    assert current_dump() is None


def test_context_packet_records_its_items(manager):
    with dump_stages() as dump:
        packet = build_context_packet("cache eviction policy", genome=manager.genome, read_only=True)
    stages = dump.as_dict()["stages"]
    assert [row[0] for row in stages["items"]] == [
        i.gene_id for i in (*packet.verified, *packet.stale_risk)]
    assert "know" in stages
    assert {"signals", "ranked", "retrieved"} <= set(stages)


@pytest.mark.asyncio
async def test_dump_reaches_the_worker_thread(manager):
    with dump_stages() as dump:
        await manager.build_context_async("cache eviction policy", read_only=True, ignore_delivered=True)
    assert CORE <= set(dump.as_dict()["stages"])


@pytest.mark.slow
def test_large_store_dump_matches_compact_answer(tmp_path):
    """Above SQLite's 32,766-variable limit a plain query keeps the tag tiers in Rust."""
    pytest.importorskip("cymatix_native")
    mgr = _manager(str(tmp_path / "big.db"))
    try:
        with mgr.genome.deferred_commits():
            for i in range(17_000):
                mgr.genome.upsert_gene(
                    make_gene(f"sharedtag document number {i}", domains=["sharedtag"],
                              gene_id=f"{i:016d}"), apply_gate=False)
        assert mgr.genome._compact_tiers_possible(None, None, None, None)
        with dump_stages():
            assert not mgr.genome._compact_tiers_possible(None, None, None, None)
        with dump_stages(["ranked"]):
            assert mgr.genome._compact_tiers_possible(None, None, None, None)
        plain = mgr.build_context("sharedtag", read_only=True, ignore_delivered=True)
        dumped, d = run_dumped(mgr, "sharedtag")
        assert len(d["stages"]["tier.tag_exact"]) == 17_000
        assert dumped.expressed_context == plain.expressed_context
        assert plain.expressed_gene_ids
    finally:
        mgr.close()
