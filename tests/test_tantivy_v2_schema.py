"""ABI v10: opt-in v2 multi-field Tantivy BM25 sidecar.

v2 indexes three fields — ``body_exact`` (unicode61, like v1), ``body_stem``
(split on punctuation and ``_``, English Porter stem) and ``meta`` (gene_id +
source_id split on ``/ \\ _ - .``) — and ``bm25_search`` weights them with
``exact_boost`` / ``stem_boost`` / ``meta_boost``. v1 (the default) is unchanged
and ignores the boosts. The schema is chosen at build time
(``[retrieval] tantivy_schema``) and read back from the index at search time.
"""
from __future__ import annotations

import pytest

from cymatix_context import native
from cymatix_context.config import RetrievalConfig, load_config
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.storage import sidecars
from tests.conftest import make_gene
from tests.test_native_authority import _need_native


def _filing_store(tmp_path):
    db_path = tmp_path / "v2.db"
    store = KnowledgeStore(str(db_path), cover_index_autobuild=False)
    rows = [
        ("g1", "Capital expenditure totaled 42 million dollars.", "filings/3M_2018_10K/page_04.txt"),
        ("g2", "Capital expenditure totaled 19 million dollars.", "filings/ACME_2020_10K/page_02.txt"),
        ("g3", "Helper validates monotonic sorting order.", "pandas/core/indexes/base.py"),
    ]
    for gid, content, src in rows:
        g = make_gene(gene_id=gid, content=content, domains=["doc"])
        g.source_id = src
        store.upsert_doc(g)
    return store, db_path


# ── pure-Python plumbing (no native build needed) ───────────────────────


def test_abi_version_is_10():
    assert native.ABI_VERSION == 10


def test_bm25_search_wrapper_forwards_boosts(monkeypatch):
    seen = {}

    class _Fake:
        def bm25_search(self, index_dir, terms, limit, **kw):
            seen.update(kw, args=(index_dir, terms, limit))
            return [("g", -1.0)]

    monkeypatch.setattr(native, "_mod", _Fake())
    assert native.bm25_search("d", ["a"], 5, exact_boost=1.0, stem_boost=0.2, meta_boost=0.7) == [("g", -1.0)]
    assert seen == {"exact_boost": 1.0, "stem_boost": 0.2, "meta_boost": 0.7, "args": ("d", ["a"], 5)}


def test_boost_defaults_match_config_everywhere(monkeypatch):
    """The Python wrapper and the store fallback use the config's boost defaults."""
    import types

    from cymatix_context.knowledge_store import KnowledgeStore

    seen = {}

    class _Fake:
        def bm25_search(self, index_dir, terms, limit, **kw):
            seen.update(kw)
            return []

    monkeypatch.setattr(native, "_mod", _Fake())
    native.bm25_search("d", ["a"], 5)
    assert seen == {"exact_boost": 1.0, "stem_boost": 1.0, "meta_boost": 1.0}
    bare = types.SimpleNamespace()
    assert KnowledgeStore._tantivy_boost_kwargs(bare) == {"exact_boost": 1.0, "stem_boost": 1.0, "meta_boost": 1.0}


def test_build_wrapper_forwards_schema(monkeypatch):
    seen = {}

    class _Fake:
        def bm25_build_from_sqlite(self, db, idx, threads, heap, **kw):
            seen.update(kw)
            return (0, 0.0)

    monkeypatch.setattr(native, "_mod", _Fake())
    native.bm25_build_from_sqlite("db", "idx", schema="v2")
    assert seen == {"schema": "v2"}


def test_config_defaults_and_validation():
    r = RetrievalConfig()
    # v2 by default since the 10-bed board (2026-12-07): delivered +160/-42 over 7,039 needles
    assert r.tantivy_schema == "v2"
    assert RetrievalConfig(tantivy_schema="v1").tantivy_schema == "v1"
    # equal field weights since the 10-bed joint boost sweep (2026-12-07): delivered +122/-33 vs 1.0/0.35/0.5
    assert (r.tantivy_exact_boost, r.tantivy_stem_boost, r.tantivy_meta_boost) == (1.0, 1.0, 1.0)
    with pytest.raises(ValueError):
        RetrievalConfig(tantivy_schema="v3")
    with pytest.raises(ValueError):
        RetrievalConfig(tantivy_meta_boost=-0.1)


def test_toml_threads_knobs_into_store_kwargs(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text(
        "[retrieval]\ntantivy_schema = \"v2\"\ntantivy_exact_boost = 0.9\n"
        "tantivy_stem_boost = 0.25\ntantivy_meta_boost = 1.5\n",
        encoding="utf-8",
    )
    cfg = load_config(str(p))
    assert cfg.retrieval.tantivy_schema == "v2"
    from cymatix_context.sharding import build_genome_kwargs
    kw = build_genome_kwargs(cfg)
    assert kw["tantivy_boosts"] == (0.9, 0.25, 1.5)


def test_build_bm25_index_passes_schema(tmp_path, monkeypatch):
    db = tmp_path / "s.db"
    db.write_bytes(b"")
    seen = {}
    monkeypatch.setattr(native, "has", lambda name: name == "bm25_build_from_sqlite")
    monkeypatch.setattr(sidecars, "_stamp_or_read_gen", lambda *a, **k: 1)

    def _fake_build(db_path, index_dir, *, num_threads, heap_mb, schema="v1"):
        seen["schema"] = schema
        import os
        os.makedirs(index_dir, exist_ok=True)
        return (0, 0.0)

    monkeypatch.setattr(native, "bm25_build_from_sqlite", _fake_build)
    monkeypatch.setattr(native, "clear_bm25_pool", lambda *a: None)
    sidecars.build_bm25_index(str(db), schema="v2")
    assert seen["schema"] == "v2"
    # a caller that names no schema (scripts, CLI helpers) gets the shipped default
    sidecars.build_bm25_index(str(db))
    assert seen["schema"] == "v2"
    sidecars.build_bm25_index(str(db), schema="v1")
    assert seen["schema"] == "v1"


def test_build_all_sidecars_defaults_to_v2():
    import inspect
    assert inspect.signature(sidecars.build_all_sidecars).parameters["tantivy_schema"].default == "v2"
    assert inspect.signature(sidecars.build_bm25_index).parameters["schema"].default == "v2"


# ── native ──────────────────────────────────────────────────────────────


def test_v2_meta_field_routes_path_terms(tmp_path):
    _need_native()
    store, db_path = _filing_store(tmp_path)
    try:
        tdir = tmp_path / "v2.db.tantivy"
        n, _ = native.bm25_build_from_sqlite(str(db_path), str(tdir), num_threads=2, heap_mb=64, schema="v2")
        assert n == 3
        # "3m" and "2018" occur only in g1's source path.
        hits = native.bm25_search(str(tdir), ["3m", "2018", "capital", "expenditure"], 5)
        assert hits[0][0] == "g1"
        # meta off: g1 and g2 tie on body text, so g1 is no longer forced first by the path.
        off = native.bm25_search(str(tdir), ["3m", "2018"], 5, meta_boost=0.0)
        assert off == []
    finally:
        store.close()


def test_v2_stem_field_matches_inflections(tmp_path):
    _need_native()
    store, db_path = _filing_store(tmp_path)
    try:
        tdir = tmp_path / "v2.db.tantivy"
        native.bm25_build_from_sqlite(str(db_path), str(tdir), num_threads=2, heap_mb=64, schema="v2")
        hits = native.bm25_search(str(tdir), ["validating", "sorted"], 5)
        assert hits and hits[0][0] == "g3"
        assert native.bm25_search(str(tdir), ["validating", "sorted"], 5, stem_boost=0.0) == []
    finally:
        store.close()


def test_v1_default_build_ignores_boosts(tmp_path):
    _need_native()
    store, db_path = _filing_store(tmp_path)
    try:
        tdir = tmp_path / "v1.db.tantivy"
        native.bm25_build_from_sqlite(str(db_path), str(tdir), num_threads=2, heap_mb=64)
        a = native.bm25_search(str(tdir), ["capital", "monotonic"], 5)
        b = native.bm25_search(str(tdir), ["capital", "monotonic"], 5, exact_boost=3.0, stem_boost=0.0, meta_boost=9.0)
        assert a == b and a
        # v1 never indexes source_id.
        assert native.bm25_search(str(tdir), ["3m"], 5) == []
    finally:
        store.close()


def test_store_passes_configured_boosts(tmp_path, monkeypatch):
    _need_native()
    store, db_path = _filing_store(tmp_path)
    try:
        native.bm25_build_from_sqlite(str(db_path), str(tmp_path / "v2.db.tantivy"), num_threads=2, heap_mb=64, schema="v2")
        store._tantivy_boosts = (1.0, 0.0, 0.0)
        seen = []
        real = native.bm25_search

        def spy(index_dir, terms, limit, **kw):
            seen.append(kw)
            return real(index_dir, terms, limit, **kw)

        monkeypatch.setattr(native, "bm25_search", spy)
        monkeypatch.setattr(store, "_tantivy_dir_if_fresh", lambda *a, **k: str(tmp_path / "v2.db.tantivy"))
        monkeypatch.setenv("CYMATIX_TANTIVY", "1")
        store.query_docs(domains=["capital"], entities=[], max_genes=4, query_text="capital expenditure")
        assert seen and all(k == {"exact_boost": 1.0, "stem_boost": 0.0, "meta_boost": 0.0} for k in seen)
    finally:
        store.close()
