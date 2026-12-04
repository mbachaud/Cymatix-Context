"""Per-query hot-path micro-optimizations keep their outputs bit-identical.

2026-12-03 profile (ERB 947k): token estimation counted punctuation with a
Python generator over every character, and the TCM input vector re-hashed each
tag with MD5 on every query. Both now do the same arithmetic faster; these
tests pin the outputs to the previous implementations.
"""
from __future__ import annotations

import hashlib
import random

from cymatix_context import accel
from cymatix_context.schemas import Gene, PromoterTags
from cymatix_context.scoring import tcm


def _ref_punct(text):
    return sum(1 for c in text if c in accel._PUNCT_SET)


def _rand_text(rng, n):
    pool = "abc XYZ 123 \n\t{}[]()<>|\\/@#$%^&*+=~`\"':;,!?.-_é漢"
    return "".join(rng.choice(pool) for _ in range(n))


def _ref_estimate_tokens(text):
    """accel.estimate_tokens before 2026-12-03, verbatim."""
    if not text:
        return 0
    n = len(text)
    if n < 20:
        return max(1, n // 4)
    spaces = text.count(" ")
    newlines = text.count("\n")
    punct = _ref_punct(text)
    words = spaces + newlines + 1
    avg_word_len = (n - spaces - newlines) / max(words, 1)
    long_word_penalty = max(0, (avg_word_len - 5)) * 0.15 * words
    tokens = words + punct * 0.5 + long_word_penalty
    return max(n // 6, min(int(tokens), n // 2))


def test_estimate_tokens_matches_reference():
    rng = random.Random(7)
    for _ in range(3000):
        text = _rand_text(rng, rng.randint(0, 400))
        assert accel.estimate_tokens(text) == _ref_estimate_tokens(text)


def _ref_input_vector(tags):
    vec = [0.0] * tcm.N_DIMS
    for tag in tags:
        h = hashlib.md5(tcm._HASH_SEED + tag.lower().encode("utf-8")).digest()
        dim = int.from_bytes(h[:2], "little") % tcm.N_DIMS
        weight = 0.5 + (int.from_bytes(h[2:4], "little") % 1000) / 1000.0
        vec[dim] += weight
    return tcm._normalize(vec)


def test_tcm_input_vector_matches_reference():
    rng = random.Random(11)
    words = ["Alpha", "beta", "GAMMA", "delta", "epsilon", "zeta", "eta", "theta",
             "Δelta", "x", "config.py", "readme"]
    for i in range(500):
        domains = rng.sample(words, rng.randint(0, 5))
        entities = rng.sample(words, rng.randint(0, 5))
        if not domains and not entities:
            continue
        g = Gene(gene_id=f"g{i}", content="c", complement="", codons=[],
                 promoter=PromoterTags(domains=domains, entities=entities))
        assert tcm.gene_input_vector(g) == _ref_input_vector(domains + entities)
