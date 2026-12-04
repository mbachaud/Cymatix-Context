"""Tag index sidecar (`<db>.tagidx`): the tag tiers read postings from a memory-mapped file.

On ERB c580 a query's two tag tiers read 1-2M postings out of SQLite and turn
every ``gene_id`` into a string (~1.4 s of ~2.2 s). The sidecar holds the
sorted tag dictionary, each tag's postings as integer document numbers in
``gene_id`` order, and the ``gene_id`` table, so a posting is a 4-byte read.

Exactness contract: with the sidecar the tiers return exactly what the SQL
scans return. It is used only while the store is clean (the #576 snapshot) and
unchanged since the build: any postings or genes write sets ``tagidx_state.dirty``
(trigger), and the query falls back to SQL until the next build.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from cymatix_context import native
from cymatix_context.schemas import ChromatinState

from tests.test_tag_clean_fastpath import _clean, _run
from tests.test_tier_sql_rank_identical import CONFIGS, QUERIES

pytestmark = pytest.mark.skipif(
    not native.has("tag_prefix_scan"), reason="native extension not available")


def _build(store):
    from cymatix_context.storage.tagidx import build_tag_index

    return build_tag_index(store.path)


def _state(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT gen, dirty FROM tagidx_state WHERE id = 0").fetchone()
    finally:
        c.close()


def _write(path, sql, params=()):
    c = sqlite3.connect(path)
    try:
        c.execute(sql, params)
        c.commit()
    finally:
        c.close()


def test_build_writes_sidecar_and_marks_clean(tmp_path):
    store = _clean(tmp_path)
    try:
        assert _state(store.path) == (0, 1)  # never built: dirty
        stats = _build(store)
        assert os.path.isfile(store.path + ".tagidx")
        n_post = store.conn.execute(
            "SELECT COUNT(*) FROM promoter_index WHERE gene_id IS NOT NULL").fetchone()[0]
        n_docs = store.conn.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
        assert stats["n_docs"] == n_docs == 21 and stats["n_postings"] == n_post
        assert _state(store.path) == (stats["gen"], 0) and stats["gen"] >= 1
    finally:
        store.close()


@pytest.mark.parametrize("cfg", list(CONFIGS))
@pytest.mark.parametrize("q", list(QUERIES))
def test_query_output_identical_with_index(tmp_path_factory, monkeypatch, cfg, q):
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
    monkeypatch.setenv("CYMATIX_TAGIDX", "0")
    s0 = _clean(tmp_path_factory.mktemp("off"), **CONFIGS[cfg])
    assert s0._tag_clean_snapshot(block=True)
    off = _run(s0, q)
    assert s0._tagidx_used == 0
    s0.close()

    monkeypatch.setenv("CYMATIX_TAGIDX", "1")
    s1 = _clean(tmp_path_factory.mktemp("on"), **CONFIGS[cfg])
    _build(s1)
    assert s1._tag_clean_snapshot(block=True)
    on = _run(s1, q)
    assert s1._tagidx_used > 0
    s1.close()
    assert on == off


TERM_SETS = [
    ["alpha", "beta"],
    ["alpha", "alpha", "zeta", "missing"],
    ["delta", "epsilon", "theta", "zeta", "eta"],
    ["nothing_here"],
]


@pytest.mark.parametrize("terms", TERM_SETS)
@pytest.mark.parametrize("idf,cap", [(False, 0.0), (True, 0.0), (False, 0.5), (True, 0.3)])
def test_native_exact_and_lex_matches_sql_scan(tmp_path, terms, idf, cap):
    store = _clean(tmp_path)
    try:
        st = _build(store)
        uniq = sorted(set(terms))
        (rows_sql, _), (rows_p, _) = store._tag_postings_sql(uniq)
        vp_sql = "SELECT g.gene_id FROM genes g WHERE g.chromatin < ? AND g.gene_id IN ("
        vp = (int(ChromatinState.HETEROCHROMATIN),)
        want = native.tag_exact_and_lex_scan(
            store.path, rows_sql, rows_p, vp_sql, vp, terms, 3.0, 2.0, 100, -2000,
            batch=3, workers=1, tag_idf_enabled=idf, tag_df_cap=cap)
        got = native.tagidx_exact_and_lex(
            store.path + ".tagidx", st["gen"], terms, 3.0, 2.0, 100,
            tag_idf_enabled=idf, tag_df_cap=cap)
        assert want is not None and got == want
    finally:
        store.close()


PREFIX_SETS = [["alph"], ["alph", "alph", "zet"], ["the", "gam", "e"], ["zzz"], ["a", "b", "d", "e"]]


@pytest.mark.parametrize("terms", PREFIX_SETS)
def test_native_prefix_matches_sql_scan(tmp_path, terms):
    store = _clean(tmp_path)
    try:
        st = _build(store)
        sql, params = store._tag_prefix_sql(terms, join_genes=False)
        want = native.tag_prefix_scan(store.path, sql, params, 1.5, -2000)
        bounds = list(zip(params[0::2], params[1::2]))
        got = native.tagidx_prefix(store.path + ".tagidx", st["gen"], bounds, 1.5)
        assert want is not None and got == want
    finally:
        store.close()


@pytest.mark.parametrize("sql", [
    "INSERT INTO promoter_index(gene_id, tag_type, tag_value) VALUES ('v01', 'domain', 'new')",
    "DELETE FROM promoter_index WHERE gene_id = 'v01' AND tag_value = 'zeta'",
    "UPDATE promoter_index SET tag_value = 'zz' WHERE gene_id = 'v01' AND tag_value = 'zeta'",
    "DELETE FROM genes WHERE gene_id = 'w00'",
])
def test_write_after_build_marks_dirty_and_falls_back(tmp_path, monkeypatch, sql):
    monkeypatch.setenv("CYMATIX_TAGIDX", "1")
    store = _clean(tmp_path)
    try:
        gen = _build(store)["gen"]
        _write(store.path, sql)
        assert _state(store.path) == (gen, 1)
        store._tag_clean_snapshot(block=True)
        used = store._tagidx_used
        _run(store, "rare")
        assert store._tagidx_used == used
    finally:
        store.close()


def test_rebuild_after_dirty_uses_index_again(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_TAGIDX", "1")
    store = _clean(tmp_path)
    try:
        g1 = _build(store)["gen"]
        _write(store.path, "INSERT INTO promoter_index VALUES ('v01', 'domain', 'new')")
        store.close()
        from cymatix_context.knowledge_store import KnowledgeStore

        g2 = _build(store)["gen"]
        assert g2 > g1 and _state(store.path) == (g2, 0)
        store = KnowledgeStore(store.path)
        assert store._tag_clean_snapshot(block=True)
        _run(store, "rare")
        assert store._tagidx_used == 1
    finally:
        store.close()


def test_build_rejects_a_stale_generation(tmp_path):
    store = _clean(tmp_path)
    try:
        gen = _build(store)["gen"]
        with pytest.raises(Exception):
            native.tagidx_build(store.path, str(tmp_path / "x.tagidx"), gen + 5)
    finally:
        store.close()


def test_wrong_generation_or_corrupt_sidecar_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_TAGIDX", "1")
    store = _clean(tmp_path)
    try:
        gen = _build(store)["gen"]
        idx = store.path + ".tagidx"
        assert native.tagidx_prefix(idx, gen + 1, [("alph", "alpi")], 1.0) is None
        expected = _run(store, "rare")
        store.close()
        native.tagidx_release(idx)
        with open(idx, "r+b") as f:
            f.truncate(200)
        from cymatix_context.knowledge_store import KnowledgeStore

        store = KnowledgeStore(store.path)
        assert store._tag_clean_snapshot(block=True)
        assert native.tagidx_prefix(idx, gen, [("alph", "alpi")], 1.0) is None
        assert _run(store, "rare") == expected
        assert store._tagidx_used == 0
    finally:
        store.close()


def test_mid_query_write_falls_back(tmp_path, monkeypatch):
    """A write after the key was read but before the scans finish is caught after them."""
    monkeypatch.setenv("CYMATIX_TAGIDX", "1")
    store = _clean(tmp_path)
    try:
        _build(store)
        key = store._tag_clean_snapshot(block=True)
        assert key
        _write(store.path, "UPDATE genes SET chromatin = ? WHERE gene_id = 'v01'",
               (int(ChromatinState.HETEROCHROMATIN),))
        monkeypatch.setattr(store, "_tag_clean_snapshot", lambda block=False: key)
        ids, contrib = _run(store, "rare")
        assert "v01" not in ids
        assert "v01" not in {gid for gid, _ in contrib}
        assert store._tag_fastpath_fallbacks == 1
    finally:
        store.close()


def test_dropped_sidecar_trigger_disables_index(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_TAGIDX", "1")
    store = _clean(tmp_path)
    try:
        _build(store)
        _write(store.path, "DROP TRIGGER trg_tagidx_promoter_ins")
        assert store._tag_clean_snapshot(block=True)  # the clean fast path still holds
        _run(store, "rare")
        assert store._tagidx_used == 0
    finally:
        store.close()


def test_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_TAGIDX", "0")
    store = _clean(tmp_path)
    try:
        _build(store)
        assert store._tag_clean_snapshot(block=True)
        _run(store, "rare")
        assert store._tagidx_used == 0
    finally:
        store.close()
