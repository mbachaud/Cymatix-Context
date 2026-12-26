"""The questions of ``benchmarks/bench_needle.py`` and how it scores answers.

Each question names a list of valid source files; any of them counts. See
docs/benchmarks/MULTI_VALID_GOLD.md for why.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Make benchmarks/ importable without packaging it (matches the
# convention used by tests/test_bench_citations.py).
BENCH_DIR = Path(__file__).resolve().parents[1] / "benchmarks"
sys.path.insert(0, str(BENCH_DIR))

from bench_needle import NEEDLES as NEEDLE_NEEDLES  # noqa: E402


def test_needle_legacy_needles_all_have_list_gold_source():
    """``gold_source`` is a list, also with one file."""
    assert len(NEEDLE_NEEDLES) >= 10, (
        f"NEEDLE_NEEDLES truncated to {len(NEEDLE_NEEDLES)} (< 10 floor)"
    )
    for n in NEEDLE_NEEDLES:
        assert isinstance(n["gold_source"], list), (
            f"{n['name']}: gold_source must be a list, got {type(n['gold_source'])}"
        )
        assert len(n["gold_source"]) >= 1, (
            f"{n['name']}: gold_source list must not be empty"
        )


def test_bench_answer_key_doc_never_in_gold_source():
    """``docs/benchmarks/BENCHMARKS.md`` is the bench answer-key file --
    it must NEVER be listed as a valid source. Including it would
    inflate retrieval-hit rates whenever the answer-key doc is
    retrieved, which is circular."""
    banned = "docs/benchmarks/benchmarks.md"
    for n in NEEDLE_NEEDLES:
        for gs in n["gold_source"]:
            assert banned not in gs.lower(), (
                f"{n['name']}: gold_source contains the bench answer-key "
                f"file {gs!r}; remove it (see docs/benchmarks/MULTI_VALID_GOLD.md)"
            )


# ─── find_needle robustness (review 2026-07-05) ───────────────────────
#
# Pass-1 of the sike bedsweep runs find_needle with a 300s-class client
# while the answer step (Step 2, /v1/chat/completions) can legitimately
# run up to the server's upstream timeout. A Step-2 exception must NOT
# destroy the Step-1 retrieval fields — dropping the row silently
# shrinks the gold_delivered_rate denominator.


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else [{}]

    def json(self):
        return self._payload


class _FakeClient:
    """Captures /context POST bodies; raises on the answer step."""

    def __init__(self):
        self.posts = []

    def post(self, url, json=None, **kwargs):
        self.posts.append((url, json))
        if url.endswith("/context"):
            return _FakeResponse(200, [{
                "content": (
                    "<expressed_context>\n"
                    "[gene=aaaa11112222 ◆ fired=lex:1.0 100c]\n"
                    "The cymatix proxy listens on port 11437.\n"
                    "</expressed_context>"
                ),
                "context_health": {"status": "aligned", "ellipticity": 0.1},
                "agent": {"citations": [
                    {"gene_id": "aaaa11112222aaaa",
                     "source": "cymatix-context/cymatix.toml"},
                ]},
            }])
        raise TimeoutError("simulated answer-step ReadTimeout")


def test_find_needle_survives_answer_step_failure():
    """A Step-2 (answer accuracy) exception must not lose Step-1
    retrieval results: gold_delivered stays True, answer_correct is
    False, and no exception escapes."""
    import bench_needle

    client = _FakeClient()
    needle = {
        "name": "cymatix_port",
        "query": "what port does the cymatix proxy listen on",
        "expected": "11437",
        "accept": ["11437"],
        "gold_source": ["cymatix-context/cymatix.toml"],
    }
    r = bench_needle.find_needle(client, needle)
    assert r["gold_delivered"] is True
    assert r["found_in_context"] is True
    assert r["answer_correct"] is False


def test_find_needle_passes_ignore_delivered():
    """Bench queries must set ignore_delivered so session-delivery
    elision (default-on in production configs) can't replace gold
    bodies with stubs mid-battery (CLAUDE.md bench guidance)."""
    import bench_needle

    client = _FakeClient()
    needle = {
        "name": "cymatix_port",
        "query": "what port does the cymatix proxy listen on",
        "expected": "11437",
        "accept": ["11437"],
        "gold_source": ["cymatix-context/cymatix.toml"],
    }
    bench_needle.find_needle(client, needle)
    ctx_posts = [j for (u, j) in client.posts if u.endswith("/context")]
    assert ctx_posts, "find_needle must POST /context"
    assert ctx_posts[0].get("ignore_delivered") is True


# ─── content_has_answer: honest deliverability (2026-07-06) ───────────
#
# body_has_answer relies on citation->body pairing, which fails closed to
# empty bodies under the legibility-off probe (root-caused 2026-07-06:
# 17/23 xl "gold delivered but body missing" needles had the answer in the
# assembled content all along). content_has_answer word-boundary-matches the
# FULL content the model actually reads, so it recovers those hits.


def test_content_has_answer_recovers_answer_outside_block_bodies():
    """The undercount case: the answer is in the assembled content but NOT in
    any parsed <GENE> body -> body_has_answer=False, content_has_answer=True."""
    import bench_needle
    content = (
        "<expressed_context>\n"
        "note: the proxy listens on 11437 by default\n"
        '<GENE src="cymatix-context/cymatix.toml">unrelated config body</GENE>\n'
        "</expressed_context>"
    )
    r = bench_needle.check_gold_delivery(
        content, ["cymatix-context/cymatix.toml"], ["11437"])
    assert r["gold_delivered"] is True       # gold source delivered
    assert r["body_has_answer"] is False     # not in the gold block's body
    assert r["content_has_answer"] is True   # but in the content the model reads


def test_content_has_answer_word_boundary_guard():
    """content_has_answer must not count 11434 as an 11437 hit (the
    localhost:11434 false-positive the word-boundary rule exists to kill)."""
    import bench_needle
    content = "<expressed_context>\nupstream is http://localhost:11434\n</expressed_context>"
    r = bench_needle.check_gold_delivery(
        content, ["cymatix-context/cymatix.toml"], ["11437"])
    assert r["content_has_answer"] is False


def test_content_has_answer_true_when_body_also_has_it():
    """When the answer IS in a delivered body, both metrics agree."""
    import bench_needle
    content = (
        '<GENE src="cymatix-context/cymatix.toml">port = 11437  # proxy</GENE>'
    )
    r = bench_needle.check_gold_delivery(
        content, ["cymatix-context/cymatix.toml"], ["11437"])
    assert r["body_has_answer"] is True
    assert r["content_has_answer"] is True
