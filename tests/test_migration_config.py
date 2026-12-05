"""The migration arms must be explicit; only receipted flips change defaults."""
from pathlib import Path

import pytest

from cymatix_context.config import BudgetConfig, CymatixConfig, load_config

REPO = Path(__file__).resolve().parents[1]


def test_migration_defaults_preserve_released_behavior():
    cfg = CymatixConfig()
    assert cfg.budget.wire_format == "legacy"
    assert cfg.retrieval.harmonic_batching_enabled is False


def test_tier_seat_floor_default_on():
    # #469 gate: paired ERB 947k receipts, 2026-12-02 (+6/-0 to +11/-0 delivered,
    # recall@12 unchanged). Code default and shipped cymatix.toml must agree.
    assert CymatixConfig().budget.tier_seat_floor_enabled is True
    assert load_config(REPO / "cymatix.toml").budget.tier_seat_floor_enabled is True


def test_migration_arms_load_from_toml(tmp_path):
    path = tmp_path / "arms.toml"
    path.write_text('[budget]\nwire_format="canonical"\ntier_seat_floor_enabled=true\n'
                    '[retrieval]\nharmonic_batching_enabled=true\n', encoding="utf-8")
    cfg = load_config(path)
    assert cfg.budget.wire_format == "canonical"
    assert cfg.budget.tier_seat_floor_enabled is True
    assert cfg.retrieval.harmonic_batching_enabled is True


@pytest.mark.parametrize("value", ["v2", "", None, 2])
def test_unknown_wire_format_rejected(value):
    with pytest.raises(ValueError, match="wire_format"):
        BudgetConfig(wire_format=value)
