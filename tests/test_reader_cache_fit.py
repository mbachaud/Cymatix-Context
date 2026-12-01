"""Reader page cache sized to hold idx_genes_authority (#552 follow-up).

With the default 64 MiB reader cache, every authority lookup on a 947k store
re-reads index pages through the OS (~800 MB of reads per query), and 8
workers plateau at ~1.5-1.8 calls/s. A cache that holds the whole index
(336 MB at 947k) removes those reads: 8 workers reached ~4.1 calls/s.

``hardware.reader_cache_fit`` decides the cache_size for one reader
connection; ``KnowledgeStore`` applies it to every reader it opens when the
index exists. Results never change, only memory use and speed.
"""
from __future__ import annotations

import sqlite3
import threading

import pytest

from cymatix_context import hardware as hw
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.storage import ddl

GiB = 1024 ** 3
MiB = 1024 ** 2
BASE = -65536  # 64 MiB, the auto profile's reader cache on a RAM-rich host
ROWS = 947_000
BIG_RAM = 64 * GiB


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in (hw.READER_CACHE_FIT_ENV, "CYMATIX_MEM_PROFILE", "CYMATIX_SQLITE_CACHE_SIZE",
              "CYMATIX_SQLITE_MMAP_SIZE"):
        monkeypatch.delenv(k, raising=False)


def _want_kib(base_kib_neg, rows):
    want = -base_kib_neg * 1024 + hw._READER_FIT_HEADROOM * rows * hw.AUTHORITY_INDEX_BYTES_PER_ROW
    return -(int(min(want, hw._READER_FIT_MAX_BYTES)) // 1024)


# â”€â”€ the sizing rule â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


def test_fit_holds_index_plus_base_cache():
    got = hw.reader_cache_fit(BASE, ROWS, 0, available_bytes=BIG_RAM)
    assert got == _want_kib(BASE, ROWS)
    # At 947k rows this is ~550 MiB: the measured 512 MiB plus headroom.
    assert 500 * MiB < -got * 1024 < 700 * MiB


def test_fit_capped_per_connection():
    got = hw.reader_cache_fit(BASE, 50_000_000, 0, available_bytes=1024 * GiB)
    assert -got * 1024 == hw._READER_FIT_MAX_BYTES


@pytest.mark.parametrize("rows", [0, -1])
def test_no_rows_no_fit(rows):
    assert hw.reader_cache_fit(BASE, rows, 0, available_bytes=BIG_RAM) is None


def test_never_shrinks_a_larger_base():
    assert hw.reader_cache_fit(-4 * 1024 * 1024, 1000, 0, available_bytes=BIG_RAM) is None


def test_positive_page_count_base_is_understood():
    # cache_size=2000 means 2000 pages (4 KiB each here), not KiB.
    got = hw.reader_cache_fit(2000, ROWS, 0, available_bytes=BIG_RAM)
    want = 2000 * 4096 + hw._READER_FIT_HEADROOM * ROWS * hw.AUTHORITY_INDEX_BYTES_PER_ROW
    assert got == -(int(want) // 1024)


@pytest.mark.parametrize("value", ["0", "false", "off", "no"])
def test_env_switch_disables(monkeypatch, value):
    monkeypatch.setenv(hw.READER_CACHE_FIT_ENV, value)
    assert hw.reader_cache_fit(BASE, ROWS, 0, available_bytes=BIG_RAM) is None


def test_conservative_profile_untouched(monkeypatch):
    monkeypatch.setenv("CYMATIX_MEM_PROFILE", "conservative")
    assert hw.reader_cache_fit(BASE, ROWS, 0, available_bytes=BIG_RAM) is None


def test_explicit_cache_override_wins(monkeypatch):
    monkeypatch.setenv("CYMATIX_SQLITE_CACHE_SIZE", "-8192")
    assert hw.reader_cache_fit(BASE, ROWS, 0, available_bytes=BIG_RAM) is None


def test_ram_guard_counts_readers_already_sized():
    extra = -_want_kib(BASE, ROWS) * 1024 - 65536 * 1024
    # Budget = share * (avail - reserve), reserve = max(4 GiB, 25%).
    avail = int(4.5 * GiB)  # budget 0.25 GiB < one fit (~490 MB)
    assert hw.reader_cache_fit(BASE, ROWS, 0, available_bytes=avail) is None
    avail = 64 * GiB
    budget = hw._READER_FIT_RAM_SHARE * (avail - max(4 * GiB, int(0.25 * avail)))
    n_fit = int(budget // extra)
    assert hw.reader_cache_fit(BASE, ROWS, n_fit - 1, available_bytes=avail) is not None
    assert hw.reader_cache_fit(BASE, ROWS, n_fit, available_bytes=avail) is None


def test_unknown_ram_no_fit(monkeypatch):
    monkeypatch.setattr(hw, "_resolve_available_bytes", lambda _a: None)
    assert hw.reader_cache_fit(BASE, ROWS, 0) is None


# â”€â”€ applied by the store â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


def _store(tmp_path, with_index: bool, monkeypatch, ram=BIG_RAM):
    monkeypatch.setattr(hw, "_resolve_available_bytes",
                        lambda a: a if a is not None else ram)
    db = tmp_path / "g.db"
    KnowledgeStore(str(db), cover_index_autobuild=False).close()
    if with_index:
        c = sqlite3.connect(str(db))
        c.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
        c.commit()
        c.close()
    return KnowledgeStore(str(db), cover_index_autobuild=False)


def _cache(conn):
    return conn.execute("PRAGMA cache_size").fetchone()[0]


def _thread_reader_cache(store):
    out = {}

    def run():
        out["v"] = _cache(store.read_conn)

    t = threading.Thread(target=run)
    t.start()
    t.join()
    return out["v"]


def test_store_without_index_keeps_plan_cache(tmp_path, monkeypatch):
    s = _store(tmp_path, False, monkeypatch)
    try:
        assert _cache(s._reader) == s._sqlite_plan.reader_cache_size
        assert _thread_reader_cache(s) == s._sqlite_plan.reader_cache_size
        assert s.reader_cache_status()["fitted_readers"] == 0
    finally:
        s.close()


def test_empty_store_with_index_unchanged(tmp_path, monkeypatch):
    s = _store(tmp_path, True, monkeypatch)
    try:
        base = s._sqlite_plan.reader_cache_size
        rows = s.conn.execute("SELECT MAX(rowid) FROM genes").fetchone()[0] or 0
        # An empty store has no rows: nothing to hold, nothing changes.
        assert rows == 0 and _cache(s._reader) == base
    finally:
        s.close()


def test_store_with_rows_and_index_fits_main_and_thread_readers(tmp_path, monkeypatch):
    from tests.test_tier_sql_rank_identical import _make

    _s = _make(tmp_path)
    _s.conn.commit()
    _s.close()
    db = tmp_path / "g.db"
    c = sqlite3.connect(str(db))
    c.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    c.commit()
    rows = c.execute("SELECT MAX(rowid) FROM genes").fetchone()[0]
    c.close()
    assert rows > 0
    monkeypatch.setattr(hw, "_resolve_available_bytes",
                        lambda a: a if a is not None else BIG_RAM)
    # Tiny stores would never exceed a 64 MiB base; raise the per-row size so
    # the fit is observable.
    monkeypatch.setattr(hw, "AUTHORITY_INDEX_BYTES_PER_ROW", 4 * MiB)
    s = KnowledgeStore(str(db), cover_index_autobuild=False)
    try:
        base = s._sqlite_plan.reader_cache_size
        want = hw.reader_cache_fit(base, rows, 0, available_bytes=BIG_RAM)
        assert want is not None and want < base
        assert _cache(s._reader) == want
        assert _thread_reader_cache(s) == want
        st = s.reader_cache_status()
        assert st["fitted_readers"] == 2 and st["fitted_cache_size"] == want
        assert _cache(s.conn) == s._sqlite_plan.writer_cache_size  # writer untouched
    finally:
        s.close()


def test_store_env_switch_keeps_plan_cache(tmp_path, monkeypatch):
    from tests.test_tier_sql_rank_identical import _make

    monkeypatch.setenv(hw.READER_CACHE_FIT_ENV, "0")
    _s = _make(tmp_path)
    _s.conn.commit()
    _s.close()
    db = tmp_path / "g.db"
    c = sqlite3.connect(str(db))
    c.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    c.commit()
    c.close()
    monkeypatch.setattr(hw, "AUTHORITY_INDEX_BYTES_PER_ROW", 4 * MiB)
    s = KnowledgeStore(str(db), cover_index_autobuild=False)
    try:
        assert _cache(s._reader) == s._sqlite_plan.reader_cache_size
        st = s.reader_cache_status()
        assert st["fitted_readers"] == 0 and st["fit_enabled"] is False
    finally:
        s.close()


def test_config_dump_reports_reader_cache():
    from cymatix_context.config import ServerConfig
    from tests.conftest import make_client, make_cymatix_config

    cfg = make_cymatix_config(server=ServerConfig(
        upstream="http://localhost:11434", admin_token="tok"))
    with make_client(cfg) as c:
        body = c.get("/admin/config-dump", headers={"Authorization": "Bearer tok"}).json()
    assert "reader_cache" in body["genome"]
