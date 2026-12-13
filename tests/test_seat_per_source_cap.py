"""Per-source cap on the delivered-seat path.

``[budget] seat_per_source_cap`` > 0 keeps at most N chunks per source from the
final-ordered candidate list before the tier cut and the 12-seat floor, so the
seats fill with distinct sources. With the cap on, retrieval first gathers a
deeper pool (``seat_cap_pool``, default 64) so capped seats refill from other
sources; the pool is cut back to the usual length after the cap. Shipped
default: cap 1, pool 64. 0 = legacy (no cap, pool untouched).
"""
import pytest

from cymatix_context.config import (
    BudgetConfig, ClassifierConfig, CymatixConfig, GenomeConfig, RibosomeConfig, load_config,
)


def test_shipped_defaults():
    b = BudgetConfig()
    assert b.seat_per_source_cap == 1
    assert b.seat_cap_pool == 64


def test_loader_reads_keys(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[budget]\nseat_per_source_cap = 0\nseat_cap_pool = 40\n", encoding="utf-8")
    b = load_config(str(p)).budget
    assert b.seat_per_source_cap == 0
    assert b.seat_cap_pool == 40


def test_loader_default_when_absent(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[budget]\n", encoding="utf-8")
    assert load_config(str(p)).budget.seat_per_source_cap == 1


def test_validation():
    with pytest.raises(ValueError):
        BudgetConfig(seat_per_source_cap=-1)
    with pytest.raises(ValueError):
        BudgetConfig(seat_cap_pool=0)


def _cfg(cap, pool=64):
    return CymatixConfig(
        budget=BudgetConfig(max_genes_per_turn=12, min_delivered_docs=12,
                            seat_per_source_cap=cap, seat_cap_pool=pool),
        classifier=ClassifierConfig(enabled=True),  # class cap 2, lifted to the 12-seat floor
        genome=GenomeConfig(path=":memory:", cold_start_threshold=5),
        ribosome=RibosomeConfig(model="mock", timeout=5),
    )


def _run(cap):
    from cymatix_context.context_manager import CymatixContextManager
    from tests.conftest import MockCompressorBackend, make_gene
    from tests.test_abstain_tier import _stub_express
    mgr = CymatixContextManager(_cfg(cap))
    mgr.ribosome.backend = MockCompressorBackend()
    genes = []
    for i in range(24):
        g = make_gene(f"Migration cost report {i:02d}: total {100 + i}.", gene_id=f"spc_gene_{i:010d}")
        g.source_id = "big_file" if i < 8 else f"file_{i}"
        genes.append(g)
    scores = {g.gene_id: (4.0 if i == 0 else 3.0) for i, g in enumerate(genes)}
    try:
        for g in genes:
            mgr.genome.upsert_gene(g)
        _stub_express(mgr, candidates=genes, scores=scores)
        return genes, mgr.build_context("Calculate the total cost of migration.").expressed_gene_ids
    finally:
        mgr.close()


def _run_deep(cap, pool=64):
    """Real post-cut pool: retrieval returns max_genes * 2. 30 chunks of one
    source lead, distinct sources follow, so a 24-deep pool holds only 1 source."""
    from cymatix_context.context_manager import CymatixContextManager
    from tests.conftest import MockCompressorBackend, make_gene
    mgr = CymatixContextManager(_cfg(cap, pool))
    mgr.ribosome.backend = MockCompressorBackend()
    genes = []
    for i in range(60):
        g = make_gene(f"Migration cost report {i:02d}: total {100 + i}.", gene_id=f"spd_gene_{i:010d}")
        g.source_id = "big_file" if i < 30 else f"file_{i}"
        genes.append(g)
    scores = {g.gene_id: 4.0 - i * 0.01 for i, g in enumerate(genes)}
    seen = []
    try:
        for g in genes:
            mgr.genome.upsert_gene(g)

        def fake_retrieve(domains, entities, max_genes, **_kw):
            seen.append(max_genes)
            mgr.genome.last_query_scores = dict(scores)
            return list(genes)[: max_genes * 2]
        mgr._retrieve = mgr._express = fake_retrieve
        mgr._apply_candidate_refiners = lambda q, c, m, **_kw: (list(c), {})
        ids = mgr.build_context("Calculate the total cost of migration.").expressed_gene_ids
        return genes, ids, seen
    finally:
        mgr.close()


def test_off_keeps_legacy_seats():
    genes, ids = _run(0)
    assert ids == [g.gene_id for g in genes[:12]]


def test_cap_one_fills_seats_with_distinct_sources():
    genes, ids = _run(1)
    assert len(ids) == 12
    assert sum(1 for g in genes[:8] if g.gene_id in ids) == 1
    assert ids == [genes[0].gene_id] + [g.gene_id for g in genes[8:19]]


def test_seat_cap_widens_the_pool_and_refills_seats():
    genes, ids, seen = _run_deep(1)
    assert seen and seen[0] * 2 >= 60
    assert len(ids) == 12
    assert ids == [genes[0].gene_id] + [g.gene_id for g in genes[30:41]]


def test_seat_cap_off_leaves_pool_alone():
    genes, ids, seen = _run_deep(0)
    assert seen[0] == 12
    assert ids == [g.gene_id for g in genes[:12]]
