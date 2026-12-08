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
