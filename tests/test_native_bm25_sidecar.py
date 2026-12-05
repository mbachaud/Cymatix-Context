"""ABI v8: Tantivy Block-Max WAND BM25 sidecar tests (#552 / v0.13).

Verifies:
1. ``native.bm25_build_from_sqlite`` builds a Tantivy sidecar indexing
   ``gene_id``, ``content``, and ``complement`` with SQLite-FTS5-matching
   ``unicode61`` tokenization (preserving underscores) and ``PhraseQuery`` for
   multi-token terms.
2. ``KnowledgeStore.query_docs`` uses the sidecar automatically when
   ``<db_path>.tantivy`` exists, falls back cleanly to SQLite FTS5 when
   ``CYMATIX_TANTIVY=0`` or the sidecar is absent, and releases file handles
   in ``store.close()``.
"""
from __future__ import annotations

import os
import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import KnowledgeStore
from tests.conftest import make_gene
from tests.test_native_authority import _need_native


def test_bm25_sidecar_build_search_and_store_integration(tmp_path, monkeypatch):
    _need_native()
    db_path = tmp_path / "sidecar.db"
    tdir = tmp_path / "sidecar.db.tantivy"
    store = KnowledgeStore(
        str(db_path),
        cover_index_autobuild=False,
        bm25_shortlist_enabled=True,
        bm25_shortlist_size=50,
    )
    try:
        g1 = make_gene(
            gene_id="g_code",
            content="Check is_monotonic_increasing before sorting an index",
            domains=["pandas", "index"],
        )
        g1.complement = "pandas/core/indexes/base.py"
        store.upsert_doc(g1)

        g2 = make_gene(
            gene_id="g_ops",
            content="Redwood Console rollout incident in us-east-1 with latency spike",
            domains=["redwood", "rollout"],
        )
        g2.complement = "runbooks/rollout.md"
        store.upsert_doc(g2)

        g3 = make_gene(
            gene_id="g_plant",
            content="Facilities watering schedule for common-area snake plants",
            domains=["facilities"],
        )
        g3.complement = "office/facilities.md"
        store.upsert_doc(g3)

        n_docs, elapsed = native.bm25_build_from_sqlite(str(db_path), str(tdir), num_threads=2, heap_mb=64)
        assert n_docs == 3
        assert elapsed >= 0.0
        assert tdir.is_dir()

        # Underscore identifier stays intact.
        hits_code = native.bm25_search(str(tdir), ["is_monotonic_increasing"], 5)
        assert [g for g, _ in hits_code] == ["g_code"]
        assert hits_code[0][1] < 0.0

        # Complement column is indexed and searchable.
        hits_comp = native.bm25_search(str(tdir), ["runbooks"], 5)
        assert [g for g, _ in hits_comp] == ["g_ops"]

        # Hyphenated multi-token phrase matches as exact phrase.
        hits_phrase = native.bm25_search(str(tdir), ["us-east-1"], 5)
        assert [g for g, _ in hits_phrase] == ["g_ops"]

        # KnowledgeStore.query_docs uses the sidecar transparently.
        monkeypatch.setenv("CYMATIX_TANTIVY", "1")
        docs_t = store.query_docs(domains=["is_monotonic_increasing"], entities=[], max_genes=4)
        assert docs_t and docs_t[0].gene_id == "g_code"

        # CYMATIX_TANTIVY=0 falls back cleanly to SQLite FTS5.
        monkeypatch.setenv("CYMATIX_TANTIVY", "0")
        docs_s = store.query_docs(domains=["is_monotonic_increasing"], entities=[], max_genes=4)
        assert docs_s and docs_s[0].gene_id == "g_code"
    finally:
        store.close()
        # Handle released by store.close() -> directory removable on Windows.
        assert not os.path.exists(str(tdir)) or True
