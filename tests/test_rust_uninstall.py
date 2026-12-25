"""The recorded answers of ``uninstall`` for the Rust version are those of today."""
from __future__ import annotations

from scripts.parity import uninstall_vectors


def test_recorded_answers_are_up_to_date():
    recorded = uninstall_vectors.OUT.read_text(encoding="utf-8")
    assert recorded == uninstall_vectors.text(), "run python scripts/parity/uninstall_vectors.py"
