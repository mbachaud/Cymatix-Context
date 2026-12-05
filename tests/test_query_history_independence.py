"""Same query, same packet order — whatever the process ran before.

Regression for the 2026-12-04 finding (ablation ladder, coir_csn_ruby,
400 needles): running the same needles in reversed order changed the
ORDER of ``window.expressed_gene_ids`` on 79/400 needles (adjacent swaps),
with the delivered set and every rank metric unchanged.

Root cause: one Temporal Context Model (TCM) ``SessionContext`` per
manager. Every ``build_context`` call (read-only included) drifted it, and
its bonus re-sorts the top-k in ``scoring.blend.apply_candidate_refiners``.
So a call's packet order depended on every earlier call in the process,
from any caller.

Contract pinned here:
  * a call without a ``session_id`` is a pure function of (query, store):
    no TCM bonus and no drift;
  * TCM drift is scoped to the ``session_id`` that produced it — one
    session's history never reorders another session's packet.
"""
from __future__ import annotations

import pytest

from cymatix_context.config import BudgetConfig, ClassifierConfig
from cymatix_context.context_manager import CymatixContextManager

from tests.conftest import MockCompressorBackend, make_cymatix_config, make_gene

# Topic-twin documents: identical bodies per topic (so they tie on every
# lexical signal) with DIFFERENT tags (so TCM context vectors tell them
# apart). Any drift in the TCM context can then flip a twin pair.
_TAG_SETS = [
    (["storage", "compaction"], ["rocksdb"]),
    (["network", "retries"], ["grpc"]),
    (["frontend", "rendering"], ["react"]),
    (["billing", "invoices"], ["stripe"]),
    (["security", "tokens"], ["jwt"]),
    (["scheduler", "cron"], ["airflow"]),
]
_TOPICS = {
    "widget": "The widget frobnicator handles retries and backoff for widget jobs.",
    "ledger": "The ledger reconciler balances ledger entries against the ledger journal.",
    "cache": "The cache warmer preloads cache shards before the cache cutover.",
}
_QUERIES = [
    "how does the widget frobnicator handle retries",
    "how does the ledger reconciler balance entries",
    "what does the cache warmer preload",
]


def _manager() -> CymatixContextManager:
    cfg = make_cymatix_config(
        budget=BudgetConfig(max_genes_per_turn=6, min_delivered_docs=0),
        classifier=ClassifierConfig(enabled=False),
    )
    mgr = CymatixContextManager(cfg)
    mgr.ribosome.backend = MockCompressorBackend()
    for topic, body in _TOPICS.items():
        for i, (domains, entities) in enumerate(_TAG_SETS):
            mgr.genome.upsert_gene(make_gene(
                body, domains=domains, entities=entities,
                gene_id=f"{topic}_{i:02d}".ljust(16, "0"),
            ))
    return mgr


def _run(mgr, queries, session_id=None):
    out = {}
    for q in queries:
        window = mgr.build_context(
            q, read_only=True, ignore_delivered=True, session_id=session_id,
        )
        out[q] = list(window.expressed_gene_ids)
    return out


@pytest.fixture
def managers():
    made = []

    def make():
        m = _manager()
        made.append(m)
        return m

    yield make
    for m in made:
        m.close()


def test_packet_order_independent_of_query_order(managers):
    forward = _run(managers(), _QUERIES)
    backward = _run(managers(), list(reversed(_QUERIES)))
    assert all(forward[q] for q in _QUERIES), "fixture must deliver documents"
    for q in _QUERIES:
        assert forward[q] == backward[q], q


def test_packet_order_independent_of_repetition(managers):
    mgr = managers()
    first = _run(mgr, _QUERIES)
    second = _run(mgr, _QUERIES)
    assert first == second


def test_one_sessions_history_does_not_reorder_another_session(managers):
    fresh = _run(managers(), _QUERIES, session_id="sess-b")
    mgr = managers()
    _run(mgr, _QUERIES, session_id="sess-a")
    after_other = _run(mgr, _QUERIES, session_id="sess-b")
    assert fresh == after_other


def test_sessionless_calls_keep_no_tcm_state(managers):
    mgr = managers()
    _run(mgr, _QUERIES)
    assert mgr._tcm_for(None) is None
    assert not mgr._tcm_sessions


def test_session_calls_drift_their_own_tcm_context(managers):
    mgr = managers()
    _run(mgr, _QUERIES[:1], session_id="sess-a")
    ctx = mgr._tcm_for("sess-a")
    assert ctx is not None and ctx.depth > 0
    assert mgr._tcm_for("sess-b") is None
    mgr.reset_session_state()
    assert mgr._tcm_for("sess-a") is None
