"""Unit tests for dynamic tight_packet selection and rank-prior neural logit pruning."""
from __future__ import annotations

from cymatix_context.config import BudgetConfig, load_config
from cymatix_context.retrieval.tight_packet import (
    TightPacketPolicy,
    fuse_rank_prior_and_logits,
    prune_by_relative_margin,
    select_tight_packet,
)


def test_tight_packet_sharp_winner_ships_r1():
    q = "quarterly capital expenditure approval western facilities"
    docs = [
        "Quarterly capital expenditure approval for western facilities signed off at 42M.",
        "Weekly cafeteria menu for headquarters building.",
        "Parking permit renewal notice.",
    ]
    res = select_tight_packet(q, ["g1", "g2", "g3"], docs, [0.95, 0.20, 0.10])
    assert res.tier == "sharp_r1"
    assert res.selected_ids == ["g1"]


def test_tight_packet_abstains_on_zero_coverage_crater():
    q = "quantum chromodynamics lattice perturbation"
    docs = [
        "Sourdough bakery inventory and flour delivery schedule.",
        "Indoor fern watering calendar.",
    ]
    res = select_tight_packet(q, ["g1", "g2"], docs, [0.25, 0.24])
    assert res.tier == "abstain"
    assert res.selected_ids == []


def test_tight_packet_moderate_caps_at_2_docs():
    q = "quarterly capital expenditure approval western facilities"
    docs = [
        "Quarterly capital expenditure memo.",
        "Western facilities approval summary.",
        "Unrelated note.",
    ]
    res = select_tight_packet(
        q, ["g1", "g2", "g3"], docs, [0.50, 0.49, 0.10],
        policy=TightPacketPolicy(sharp_cov=0.70, sharp_sep=0.10, max_moderate_docs=2),
    )
    assert len(res.selected_ids) == 2
    assert res.selected_ids == ["g1", "g2"]


def test_fuse_rank_prior_and_logits_preserves_rank1_and_prunes_relative():
    ids = ["g1", "g2", "g3", "g4"]
    # g1 has strong lexical rank-1 prior and competitive logit; g2-g4 trail
    fused = fuse_rank_prior_and_logits(ids, [2.0, 0.2, -1.0, -2.5], prior_weight=0.45)
    assert fused[0][0] == "g1"
    kept = prune_by_relative_margin(fused, sharp_margin=0.65, keep_delta=0.55, max_docs=3)
    assert kept == ["g1"]


def test_tight_packet_config_default_is_opt_in():
    assert BudgetConfig().tight_packet_enabled is False
    cfg = load_config(None)
    assert cfg.budget.tight_packet_enabled is False


def test_adaptive_neural_packet_dynamic_cap_2_to_4_and_abstain():
    from cymatix_context.retrieval.tight_packet import (
        AdaptiveNeuralPolicy,
        select_adaptive_neural_packet,
    )

    pol = AdaptiveNeuralPolicy.sweet_spot()
    # 1. Deep miss -> abstain (0 docs)
    d_abs = select_adaptive_neural_packet(["g1", "g2"], [-1.2, -2.5], policy=pol)
    assert d_abs.cap_mode == "abstain" and d_abs.selected_ids == []

    # 2. Sharp single winner -> tightened cap (2) and ships r@1
    d_sharp = select_adaptive_neural_packet(["g1", "g2", "g3", "g4"], [5.2, 2.0, 1.5, 1.0], policy=pol)
    assert d_sharp.cap_mode == "tightened"
    assert d_sharp.effective_cap == 2
    assert d_sharp.selected_ids == ["g1"]

    # 3. Tightly clustered high-relevance multi-hop -> widened cap (4) and ships 4 docs
    d_wide = select_adaptive_neural_packet(
        ["g1", "g2", "g3", "g4", "g5"],
        [4.5, 4.4, 4.3, 4.2, 0.1],
        policy=pol,
    )
    assert d_wide.cap_mode == "widened"
    assert d_wide.effective_cap == 4
    assert d_wide.selected_ids == ["g1", "g2", "g3", "g4"]
