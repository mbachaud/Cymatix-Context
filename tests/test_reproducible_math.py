"""``CYMATIX_MATH=loops``: numpy's spectrum formula as plain, portable loops."""
from __future__ import annotations

import random

import pytest

from cymatix_context.scoring import cymatics
from tests.conftest import make_gene

WIDTH = 1.55  # the shipped effective peak width


def _set(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CYMATIX_MATH", raising=False)
    else:
        monkeypatch.setenv("CYMATIX_MATH", value)


def _flux(query: str, terms: list[str], decay: float) -> float:
    q = cymatics.query_spectrum(query, peak_width=WIDTH)
    d = cymatics.build_spectrum(terms, decay=decay, peak_width=WIDTH)
    w = cymatics.build_weight_vector(query, peak_width=WIDTH)
    return cymatics.flux_score(q, d, w)


def _cases(n: int = 200):
    rng = random.Random(7)
    words = [f"term{i}" for i in range(400)]
    for _ in range(n):
        yield (" ".join(rng.sample(words, rng.randint(1, 12))),
               rng.sample(words, rng.randint(1, 20)), rng.uniform(0.05, 1.0))


def test_env_selects_loops(monkeypatch):
    _set(monkeypatch, "loops")
    assert cymatics.math_backend() == "loops"


@pytest.mark.parametrize("value", [None, "", "numpy", "nonsense"])
def test_anything_else_keeps_todays_backend(monkeypatch, value):
    _set(monkeypatch, value)
    assert cymatics.math_backend() == cymatics.MATH_BACKEND


def test_loops_agree_with_numpy(monkeypatch):
    pytest.importorskip("numpy")
    worst, nonzero = 0.0, 0
    for query, terms, decay in _cases():
        _set(monkeypatch, None)
        expected = _flux(query, terms, decay)
        _set(monkeypatch, "loops")
        actual = _flux(query, terms, decay)
        nonzero += expected > 0
        worst = max(worst, abs(actual - expected) / max(abs(expected), 1e-300))
    assert nonzero >= 190  # peaks that are far apart underflow to exactly 0
    assert worst <= 1e-9


def test_loops_cover_every_bin(monkeypatch):
    # The no-numpy fallback cuts a peak at 4 sigma; loops must not.
    _set(monkeypatch, "loops")
    spectrum = cymatics.build_spectrum(["cache"], peak_width=WIDTH)
    centre = cymatics.term_to_frequency("cache")
    edge = centre + 10 if centre < 128 else centre - 10
    assert 0 < spectrum[edge] < 1e-6


def test_switching_backend_does_not_reuse_cached_spectrum(monkeypatch):
    doc = make_gene("text", domains=["cache"], entities=["eviction"])
    cymatics.clear_spectrum_cache()
    for backend in ("loops", None):
        _set(monkeypatch, backend)
        cymatics.cached_doc_spectrum(doc)
    assert cymatics._cached_doc_spectrum.cache_info().currsize == 2


def test_empty_spectra_score_zero(monkeypatch):
    _set(monkeypatch, "loops")
    zero = [0.0] * cymatics.N_BINS
    assert cymatics.flux_score(zero, zero, [1.0] * cymatics.N_BINS) == 0.0
    assert cymatics.resonance_score(zero, zero) == 0.0


def test_session_context_terms_are_sorted():
    from cymatix_context.context_manager import CymatixContextManager
    from tests.conftest import make_cymatix_config

    manager = CymatixContextManager(make_cymatix_config())
    try:
        _, _, base = manager._prepare_query_signals("deploy")
        _, _, entities = manager._prepare_query_signals(
            "deploy", session_context={"active_files": ["src/zeta/alpha/omega.py", "docs/beta/gamma.md"]})
    finally:
        manager.close()
    added = entities[len(base):]
    assert len(added) >= 4
    assert added == sorted(added)
