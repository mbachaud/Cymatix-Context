"""A store whose path holds URI-special characters must open the right file.

Read-only connections are opened as ``file:<path>?mode=ro``. Unescaped, ``#``
and ``?`` end the path early and ``%xx`` is decoded, so SQLite opened (and
without ``mode=ro`` could create) a different file.
"""
import sqlite3
import sys
from pathlib import Path

import pytest

from cymatix_context.genome import Genome
from tests.conftest import make_gene

NAMES = ["plain", "a#b", "a%20b", "50%", "caf\u00e9 x"]
if sys.platform != "win32":  # "?" is not a legal file name on Windows
    NAMES.append("a?b")


@pytest.fixture(params=NAMES)
def store_path(request, tmp_path):
    d = tmp_path / request.param
    d.mkdir()
    return d / "genome.db"


def _build(path: Path) -> str:
    g = Genome(str(path))
    try:
        return g.upsert_gene(make_gene("alpha beta gamma", domains=["alpha"]), apply_gate=False)
    finally:
        g.close()


def test_uri_round_trips_through_sqlite(store_path):
    from cymatix_context.sqlite_uri import sqlite_ro_uri

    with sqlite3.connect(store_path) as c:
        c.execute("CREATE TABLE t(x)")
    c.close()
    r = sqlite3.connect(sqlite_ro_uri(store_path), uri=True)
    try:
        assert r.execute("SELECT count(*) FROM t").fetchone() == (0,)
        with pytest.raises(sqlite3.OperationalError):
            r.execute("CREATE TABLE u(x)")
    finally:
        r.close()


def test_plain_path_uri_is_unchanged():
    from cymatix_context.sqlite_uri import sqlite_ro_uri

    assert sqlite_ro_uri("F:/x/genome.db") == "file:F:/x/genome.db?mode=ro"


def test_store_reads_its_own_file(store_path):
    gid = _build(store_path)
    g = Genome(str(store_path), read_only=True)
    try:
        assert g.read_conn.execute("SELECT gene_id FROM genes").fetchone()[0] == gid
        import threading
        seen = []
        t = threading.Thread(target=lambda: seen.append(
            g.read_conn.execute("SELECT count(*) FROM genes").fetchone()[0]))
        t.start()
        t.join()
        assert seen == [1]
    finally:
        g.close()
    # Nothing was opened at the truncated path.
    assert [p.name for p in store_path.parent.parent.iterdir()] == [store_path.parent.name]


def test_launcher_snapshot_copies_the_store(store_path, tmp_path):
    from cymatix_context.launcher import genome_registry, snapshot

    _build(store_path)
    dest = store_path.parent / "copy.db"
    snapshot.snapshot_store(store_path, dest)
    with sqlite3.connect(dest) as c:
        assert c.execute("SELECT count(*) FROM genes").fetchone() == (1,)
    c.close()
    info = genome_registry._read_genome_info(store_path)
    assert info.total_genes == 1


def test_diag_bed_reads_the_store(store_path):
    from cymatix_context.cli.cmd_diag import _bed_payload

    _build(store_path)
    assert _bed_payload(str(store_path), False)["db"] == str(store_path)
