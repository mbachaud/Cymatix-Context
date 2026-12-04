"""Cymatics spectra reuse cached Gaussian peaks, bit-identical to the original.

Profiled 2026-12-03 on ERB 947k: 711 of 720 document spectra per 30 queries
missed the per-document LRU (keys include gene_id), so every query rebuilt
~24 spectra, each running ``np.exp`` over 256 bins once per term, plus an MD5
per term. A peak depends only on (bin, width), so it is computed once by the
same numpy expression and reused; term bins are memoized.
"""
from __future__ import annotations

import hashlib
import random

import numpy as np
import pytest

from cymatix_context.scoring import cymatics as cy


def _reference_build(terms, weights, decay, peak_width):
    """The pre-cache implementation, verbatim."""
    spectrum = np.zeros(cy.N_BINS, dtype=np.float64)
    bins = np.arange(cy.N_BINS, dtype=np.float64)
    for term, weight in zip(terms, weights):
        h = hashlib.md5(b"cymatix" + term.lower().encode("utf-8")).digest()
        freq = int.from_bytes(h[:2], "little") % cy.N_BINS
        amplitude = weight * decay
        dist = (bins - freq) / max(peak_width, 0.1)
        spectrum += amplitude * np.exp(-0.5 * dist * dist)
    return spectrum.tolist()


def _random_terms(rng, n):
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEF_0123456789"
    return ["".join(rng.choice(alphabet) for _ in range(rng.randint(1, 14)))
            for _ in range(n)]


@pytest.mark.parametrize("peak_width", [3.0, 1.5, 0.05, 7.25])
def test_build_spectrum_bit_identical_to_reference(peak_width):
    rng = random.Random(563)
    for _ in range(300):
        terms = _random_terms(rng, rng.randint(1, 30))
        weights = [rng.choice([1.0, 0.5, rng.random() * 3]) for _ in terms]
        decay = rng.choice([1.0, 0.37, rng.random()])
        got = cy.build_spectrum(terms, weights, decay=decay, peak_width=peak_width)
        want = _reference_build(terms, weights, decay, peak_width)
        assert got == want  # exact float equality, element by element


def test_repeated_bins_do_not_recompute_exp(monkeypatch):
    terms = ["alpha", "beta", "gamma", "delta"]
    cy.build_spectrum(terms, peak_width=3.0)  # warm whatever caches exist
    calls = []
    real_exp = np.exp

    def counting_exp(x, *a, **kw):
        calls.append(1)
        return real_exp(x, *a, **kw)

    monkeypatch.setattr(cy.np, "exp", counting_exp)
    for _ in range(5):
        cy.build_spectrum(terms, peak_width=3.0)
    assert calls == []


def test_term_to_frequency_unchanged():
    for t in ["Alpha", "alpha", "ünïcödé", "x", "a-b_c", ""]:
        h = hashlib.md5(b"cymatix" + t.lower().encode("utf-8")).digest()
        assert cy.term_to_frequency(t) == int.from_bytes(h[:2], "little") % cy.N_BINS
