"""The recorded answers of ``QueryScope`` that the Rust engine is tested with."""
from scripts.parity import scope_vectors


def test_the_recorded_scopes_are_up_to_date():
    recorded = scope_vectors.OUT.read_text(encoding="utf-8")
    assert recorded == scope_vectors.text(), "run python scripts/parity/scope_vectors.py"
