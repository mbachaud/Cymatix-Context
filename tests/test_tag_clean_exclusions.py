"""Tag clean fast path with a few cold documents: exclude them instead of turning off.

The fast path (#576, #577, #582) needed a store with no cold documents and no
orphan postings. On the README board, five of ten beds hold 3-381 cold
(chromatin >= HETEROCHROMATIN) documents among 30k-600k, and none has orphans,
so the whole fast path was off there.

Cold documents can be excluded exactly: their postings stay in the per-term
document counts (IDF, df cap, lex_anchor) just as on the validating path, and
they are only kept out of the scores and rows. The snapshot now lists them
(up to ``CYMATIX_TAG_CLEAN_MAX_EXCLUDED``, default 10,000) and the tiers skip
them. Orphan postings still turn the fast path off: the sidecar does not hold
them, so its document counts would differ.
"""
from __future__ import annotations

import pytest

from cymatix_context import native
from cymatix_context.schemas import ChromatinState

from tests.test_tag_clean_fastpath import _clean, _run
from tests.test_tier_sql_rank_identical import CONFIGS, QUERIES

COLD = ("t03", "u01", "v01", "w00")


def _cold(tmp_path, cold=COLD, **kw):
    store = _clean(tmp_path, **kw)
    store.conn.executemany(
        "UPDATE genes SET chromatin = ? WHERE gene_id = ?",
        [(int(ChromatinState.HETEROCHROMATIN), g) for g in cold],
    )
    store.conn.commit()
    return store


def test_snapshot_excludes_cold_genes(tmp_path):
    store = _cold(tmp_path)
    try:
        key = store._tag_clean_snapshot(block=True)
        assert key
        assert store._tag_clean_excluded_for(key) == tuple(sorted(COLD))
        assert store._tag_clean_excluded_for((0, 0, 0, 0)) is None  # other key: unknown
    finally:
        store.close()


def test_exclusion_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_MAX_EXCLUDED", "3")
    store = _cold(tmp_path)  # 4 cold > 3
    try:
        assert store._tag_clean_snapshot(block=True) is None
    finally:
        store.close()


def test_warming_a_cold_gene_drops_it_from_the_set(tmp_path):
    store = _cold(tmp_path, cold=("v01",))
    try:
        key = store._tag_clean_snapshot(block=True)
        assert store._tag_clean_excluded_for(key) == ("v01",)
        store.conn.execute("UPDATE genes SET chromatin = 0 WHERE gene_id = 'v01'")
        store.conn.commit()
        new = store._tag_clean_snapshot(block=True)
        assert new != key and store._tag_clean_excluded_for(new) == ()
    finally:
        store.close()


@pytest.mark.parametrize("cfg", list(CONFIGS))
@pytest.mark.parametrize("q", list(QUERIES))
def test_output_identical_with_cold_genes(tmp_path_factory, monkeypatch, cfg, q):
    monkeypatch.setenv("CYMATIX_TAGIDX", "0")
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "0")
    s0 = _cold(tmp_path_factory.mktemp("off"), **CONFIGS[cfg])
    off = _run(s0, q)
    s0.close()

    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
    s1 = _cold(tmp_path_factory.mktemp("on"), **CONFIGS[cfg])
    assert s1._tag_clean_snapshot(block=True)
    on = _run(s1, q)
    assert s1._tag_fastpath_used > 0
    s1.close()
    assert on == off
    assert not set(COLD) & set(on[0])


@pytest.mark.skipif(not native.has("tagidx_build"), reason="native build without the tag index")
@pytest.mark.parametrize("cfg", list(CONFIGS))
@pytest.mark.parametrize("q", list(QUERIES))
def test_output_identical_with_cold_genes_and_sidecar(tmp_path_factory, monkeypatch, cfg, q):
    from cymatix_context.storage.tagidx import build_tag_index

    monkeypatch.setenv("CYMATIX_TAGIDX", "0")
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "0")
    s0 = _cold(tmp_path_factory.mktemp("off"), **CONFIGS[cfg])
    off = _run(s0, q)
    s0.close()

    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")
    monkeypatch.setenv("CYMATIX_TAGIDX", "1")
    s1 = _cold(tmp_path_factory.mktemp("on"), **CONFIGS[cfg])
    build_tag_index(s1.path)
    assert s1._tag_clean_snapshot(block=True)
    on = _run(s1, q)
    assert s1._tagidx_used > 0
    s1.close()
    assert on == off


TERM_SETS = [
    ["alpha", "beta"],
    ["alpha", "alpha", "zeta", "missing"],
    ["delta", "epsilon", "theta", "zeta", "eta"],
]


@pytest.mark.skipif(not native.has("tag_clean_exclude"),
                    reason="native build without the exclude kernels")
@pytest.mark.parametrize("terms", TERM_SETS)
@pytest.mark.parametrize("idf,cap", [(False, 0.0), (True, 0.0), (False, 0.5), (True, 0.3)])
def test_native_exclude_matches_validated_scan(tmp_path, terms, idf, cap):
    store = _cold(tmp_path)
    try:
        uniq = sorted(set(terms))
        (rows_sql, _), (rows_p, _) = store._tag_postings_sql(uniq)
        vp_sql = "SELECT g.gene_id FROM genes g WHERE g.chromatin < ? AND g.gene_id IN ("
        vp = (int(ChromatinState.HETEROCHROMATIN),)
        args = (store.path, rows_sql, rows_p, vp_sql, vp, terms, 3.0, 2.0, 100, -2000)
        kw = dict(batch=3, workers=1, tag_idf_enabled=idf, tag_df_cap=cap)
        want = native.tag_exact_and_lex_scan(*args, **kw)
        got = native.tag_exact_and_lex_scan(*args, **kw, skip_validation=True, exclude=COLD)
        assert want is not None and got == want
        if native.has("tagidx_build"):
            from cymatix_context.storage.tagidx import build_tag_index

            st = build_tag_index(store.path)
            ix = native.tagidx_exact_and_lex(
                store.path + ".tagidx", st["gen"], terms, 3.0, 2.0, 100,
                tag_idf_enabled=idf, tag_df_cap=cap, exclude=COLD)
            assert ix == want
    finally:
        store.close()


@pytest.mark.skipif(not native.has("tagidx_build"), reason="native build without the tag index")
@pytest.mark.parametrize("terms", [["alph"], ["alph", "alph", "zet"], ["the", "gam", "e"], ["a", "u", "w"]])
def test_native_sidecar_prefix_exclude_matches_validated_sql(tmp_path, terms):
    from cymatix_context.storage.tagidx import build_tag_index

    store = _cold(tmp_path)
    try:
        st = build_tag_index(store.path)
        sql, params = store._tag_prefix_sql(terms)  # validating join form
        want = [tuple(r) for r in store.read_conn.execute(sql, params).fetchall()]
        want = [(g, c * 1.5) for g, c in want]
        got = native.tagidx_prefix(store.path + ".tagidx", st["gen"],
                                   store._tag_prefix_bounds(terms), 1.5, exclude=COLD)
        assert got == want
    finally:
        store.close()
