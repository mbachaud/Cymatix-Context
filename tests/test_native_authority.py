"""Native (Rust) authority kernel: shim contract + exact parity (#552 P1).

The kernel in ``native/`` (import name ``cymatix_native``) decides only rows
whose semantics it reproduces exactly and returns ``None`` for everything
else; the Python reference ``_authority_row_boost`` handles those. So the
parity contract is: for every row, native is ``None`` or equal to the
reference. A kernel that answered ``None`` everywhere would pass that
trivially, so ``test_native_decides_model_serialized_rows`` pins that real
model-serialized rows are decided natively.

Native tests skip when the extension is not installed, unless
``CYMATIX_REQUIRE_NATIVE=1`` (set by the CI job that builds it), where a
missing extension is a failure.
"""
from __future__ import annotations

import itertools
import os
import sqlite3

import pytest

from cymatix_context import native
from cymatix_context.knowledge_store import _authority_row_boost
from cymatix_context.schemas import DocumentSignals, DocumentTags

NOW = 1_800_000_000.0
WINDOW = 48 * 3600.0

_REQUIRE = os.environ.get("CYMATIX_REQUIRE_NATIVE", "").strip() == "1"


def _need_native():
    if native.AVAILABLE:
        return
    if _REQUIRE:
        pytest.fail(f"CYMATIX_REQUIRE_NATIVE=1 but native unavailable: {native.status()}")
    pytest.skip(f"cymatix_native not installed: {native.status()['reason']}")


def _prom(domains, **kw):
    return DocumentTags(domains=domains, **kw).model_dump_json()


def _epi(created_at, **kw):
    return DocumentSignals(created_at=created_at, last_accessed=created_at, **kw).model_dump_json()


# ── Python reference ────────────────────────────────────────────────


def test_reference_source_domain_recency_sum():
    b = _authority_row_boost(
        "src/Fusion/rrf.py", _prom(["Fusion", "rank"]), _epi(NOW - 60),
        ["fusion"], NOW, WINDOW,
    )
    assert b == 2.0 + 1.5 + 0.5


def test_reference_domain_only_top3():
    prom = _prom(["a", "b", "c", "fusion"])
    assert _authority_row_boost(None, prom, None, ["fusion"], NOW, WINDOW) == 0.0
    assert _authority_row_boost(None, _prom(["fusion"]), None, ["fusion"], NOW, WINDOW) == 1.5


def test_reference_recency_window_edges():
    assert _authority_row_boost(None, None, _epi(NOW - WINDOW + 1), [], NOW, WINDOW) == 0.5
    assert _authority_row_boost(None, None, _epi(NOW - WINDOW - 1), [], NOW, WINDOW) == 0.0
    assert _authority_row_boost(None, None, _epi(NOW + 10), [], NOW, WINDOW) == 0.0  # future
    assert _authority_row_boost(None, None, _epi(0.0), [], NOW, WINDOW) == 0.0


def test_reference_term_weight_takes_max_of_matched():
    w = {"cymatix": 0.0, "fusion": 0.75}.get
    b = _authority_row_boost("cymatix/fusion.py", None, None, ["cymatix", "fusion"],
                             NOW, WINDOW, term_weight=w)
    assert b == 2.0 * 0.75


def test_reference_swallows_malformed_json():
    # Old inline behaviour: domain/recency parse failures add nothing,
    # the source boost still counts.
    assert _authority_row_boost("fusion.py", "{not json", "{nope", ["fusion"], NOW, WINDOW) == 2.0


# ── shim contract ───────────────────────────────────────────────────


def test_shim_kill_switch(monkeypatch):
    monkeypatch.setenv("CYMATIX_NATIVE", "0")
    try:
        native.reload()
        assert native.AVAILABLE is False
        assert native.status()["reason"] == "disabled by CYMATIX_NATIVE=0"
        assert native.authority_boosts([], [], NOW, WINDOW) is None
    finally:
        monkeypatch.delenv("CYMATIX_NATIVE")
        native.reload()


def test_shim_abi_mismatch_disables(monkeypatch):
    _need_native()
    monkeypatch.setattr(native, "ABI_VERSION", native.ABI_VERSION + 1000)
    try:
        native.reload()
        assert native.AVAILABLE is False
        assert "ABI" in native.status()["reason"]
    finally:
        monkeypatch.undo()
        native.reload()


def test_config_dump_reports_native_status():
    """Receipts cite the loaded state, not whether a wheel is on disk."""
    from cymatix_context.config import ServerConfig
    from tests.conftest import make_client, make_cymatix_config

    cfg = make_cymatix_config(server=ServerConfig(
        upstream="http://localhost:11434", admin_token="tok"))
    with make_client(cfg) as c:
        body = c.get("/admin/config-dump", headers={"Authorization": "Bearer tok"}).json()
    assert body["engine"]["native"] == native.status()


# ── parity ──────────────────────────────────────────────────────────

_SOURCES = [
    None, "", "src/fusion/rrf.py", "SRC/FUSION.PY", "docs/Benchmark_Notes.md",
    "café/fusion.py", "straße/x.py", "İstanbul/fusion", "ΣΑΣ/doc.md", "a\\b\\fusion",
]
_PROMOTERS = [
    None, "", "{not json", "[]",
    _prom([]), _prom(["fusion"]), _prom(["Fusion", "rank", "rrf"]),
    _prom(["a", "b", "c", "fusion"]), _prom(["fusion-pool"]),
    _prom(["café", "fusion"]), _prom(['quo"te', "fusion"]), _prom(["back\\slash"]),
    _prom(["İ"]), _prom(["Σ"]),
    '{"domains":["fusion" , "x"]}', '{"domains":[ ]}', '{"domains":["a",]}',
    '{"domains":[1,"fusion"]}', '{"domains":["fusion"', '{"domains":["fu\tsion"]}',
    '{"domains":["]","fusion"]}', '{ "domains":["fusion"]}', '{"entities":[],"domains":["fusion"]}',
]
_EPIS = [
    None, "", "{nope", _epi(NOW - 60), _epi(NOW - WINDOW - 5), _epi(NOW + 1), _epi(0.0),
    '{"created_at":1.7999e9}', '{"created_at":-5}', '{"created_at":1799999990.5,"x":1}',
    '{"created_at":١٧٩٩٩٩٩٩٩٠}', '{"created_at": 1799999990}', '{"last_accessed":1,"created_at":1799999990}',
    '{"created_at":1e999}', '{"created_at":1799999990', '{"created_at":"1799999990"}',
]
_TERMS = [[], ["fusion"], ["fusion", "rank"], [""], ["café"], ["i̇stanbul"], ["σας"], ["ς"], ["x"]]


def _python_rows():
    for s, p, e in itertools.product(_SOURCES, _PROMOTERS, _EPIS):
        yield ("gid", s, p, e)


def test_native_parity_tuple_rows():
    _need_native()
    rows = list(_python_rows())
    for terms in _TERMS:
        got = native.authority_boosts(rows, terms, NOW, WINDOW)
        assert got is not None and len(got) == len(rows)
        for row, nb in zip(rows, got):
            if nb is None:
                continue
            ref = _authority_row_boost(row[1], row[2], row[3], terms, NOW, WINDOW)
            assert nb == ref, (row, terms, nb, ref)


def test_native_parity_sqlite_rows():
    """Production passes sqlite3.Row objects; index access must work."""
    _need_native()
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE g (gene_id, source_id, promoter, epigenetics)")
    con.executemany("INSERT INTO g VALUES (?,?,?,?)", list(_python_rows()))
    rows = con.execute("SELECT gene_id, source_id, promoter, epigenetics FROM g").fetchall()
    got = native.authority_boosts(rows, ["fusion"], NOW, WINDOW)
    decided = 0
    for r, nb in zip(rows, got):
        if nb is not None:
            decided += 1
            assert nb == _authority_row_boost(r[1], r[2], r[3], ["fusion"], NOW, WINDOW)
    assert decided > 0


def test_native_non_str_columns_are_undecided():
    _need_native()
    got = native.authority_boosts([("g", b"fusion", 3, 4.5)], ["fusion"], NOW, WINDOW)
    assert got == [None]


def _apply(monkeypatch, native_on: bool):
    """Run the real _apply_authority_boosts over the fixture rows."""
    from types import SimpleNamespace

    from cymatix_context.knowledge_store import KnowledgeStore

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE genes (gene_id, source_id, promoter, epigenetics)")
    rows = [(f"g{i}", s, p, e) for i, (_, s, p, e) in enumerate(_python_rows())]
    con.executemany("INSERT INTO genes VALUES (?,?,?,?)", rows)
    monkeypatch.setattr("time.time", lambda: NOW)
    if not native_on:
        monkeypatch.setattr(native, "authority_boosts", lambda *a, **k: None)
    scores = {r[0]: 1.0 for r in rows}
    add, contrib, by_class = {}, {}, {}
    fake = SimpleNamespace(_authority_path_selectivity=False, read_conn=con)
    KnowledgeStore._apply_authority_boosts(
        fake, con.cursor(), scores, ["Fusion", "rank"],
        rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class,
    )
    monkeypatch.undo()
    return scores, add, contrib, by_class


def test_apply_authority_boosts_identical_native_on_off(monkeypatch):
    _need_native()
    on = _apply(monkeypatch, True)
    off = _apply(monkeypatch, False)
    assert on == off
    assert any(v > 1.0 for v in on[0].values())


def test_native_decides_model_serialized_rows():
    """Guard against a kernel that punts everything back to Python."""
    _need_native()
    rows = [
        ("g", f"repo/src/mod_{i}.py", _prom(["fusion", f"d{i}", "rank"], entities=["E"]),
                _epi(NOW - i * 3600.0, access_count=i))
        for i in range(200)
    ]
    got = native.authority_boosts(rows, ["fusion", "mod_7"], NOW, WINDOW)
    assert all(b is not None for b in got)
    assert got == [
        _authority_row_boost(r[1], r[2], r[3], ["fusion", "mod_7"], NOW, WINDOW) for r in rows
    ]
