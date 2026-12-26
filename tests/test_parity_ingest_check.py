"""The ingest check builds a store from awkward files and reports every real difference, and only those."""
from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing

import pytest

from scripts.parity import ingest_check as ic
from scripts.parity import recorded
from scripts.parity.write_check import COMPRESSED_PREFIX, compare_stores
from tests.test_rust_ingest_command import BINARY


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """The folder, and the store Python made of it."""
    root = tmp_path_factory.mktemp("ingest")
    store = root / "python.db"
    store.write_bytes(recorded.load(f"ingest-{ic.PLACE}.db"))
    return ic.write_folder(root / "files"), store


@pytest.fixture
def pair(built, tmp_path):
    copies = [tmp_path / "a.db", tmp_path / "b.db"]
    for copy in copies:
        shutil.copy2(built[1], copy)
    return copies


def rows(path, sql, *args):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql, args).fetchall()


def edit(path, sql, *args):
    with closing(sqlite3.connect(path)) as conn:
        changed = conn.execute(sql, args).rowcount
        conn.commit()
    assert changed >= 1, sql


# ── the comparison ────────────────────────────────────────────────────


def test_a_store_against_its_copy_is_equal(pair):
    assert compare_stores(*pair) == []


def test_one_changed_tag_is_reported(pair):
    gene_id, text = rows(pair[1], "SELECT gene_id, promoter FROM genes WHERE json_array_length(promoter, '$.domains') > 1")[0]
    tags = json.loads(text)
    tags["domains"].reverse()
    edit(pair[1], "UPDATE genes SET promoter = ? WHERE gene_id = ?", json.dumps(tags), gene_id)
    assert any(d.stage == "genes" and "domains" in d.path for d in compare_stores(*pair))


def test_a_missing_parent_is_reported(pair):
    edit(pair[1], "DELETE FROM genes WHERE key_values LIKE '%is_parent=true%'")
    assert ("genes", ic.MISSING) in {(d.stage, d.actual) for d in compare_stores(*pair)}


def test_row_order_matters(pair):
    with closing(sqlite3.connect(pair[1])) as conn:
        conn.execute("UPDATE genes SET rowid = rowid + 100000 WHERE rowid = 1")
        conn.commit()
    assert "order" in {d.path for d in compare_stores(*pair)}


def test_a_word_missing_from_a_shrunk_documents_index_is_reported(pair):
    """Its full text is only in the index, so SQLite's own check cannot see this."""
    gene_id, content = rows(pair[1], "SELECT gene_id, content FROM genes WHERE compression_tier = 1 AND source_id LIKE '%meadow.txt'")[0]
    assert content.startswith(COMPRESSED_PREFIX)
    with closing(sqlite3.connect(pair[1])) as conn:
        rowid, gid, summary = conn.execute("SELECT rowid, gene_id, complement FROM genes_fts_source WHERE gene_id = ?", (gene_id,)).fetchone()
        text = " ".join(term for term, in conn.execute("SELECT term FROM genes_fts_vocab WHERE doc = ? AND col = 'content' ORDER BY offset", (rowid,)))
        fields = "INSERT INTO genes_fts({}rowid, gene_id, content, complement) VALUES ({}?, ?, ?, ?)"
        conn.execute(fields.format("genes_fts, ", "'delete', "), (rowid, gid, text, summary))
        conn.execute(fields.format("", ""), (rowid, gid, text.replace("meadow", "", 1), summary))
        conn.commit()
    found = compare_stores(*pair)
    assert [(d.stage, d.id) for d in found] == [("genes_fts", "meadow")], found


# ── the folder ────────────────────────────────────────────────────────


def test_the_folder_is_the_same_every_time(built, tmp_path):
    again = ic.write_folder(tmp_path / "again")
    files = [{p.relative_to(f).as_posix(): p.read_bytes() for p in f.rglob("*") if p.is_file()} for f in (built[0], again)]
    assert files[0] == files[1]


def test_the_folder_holds_the_awkward_bytes(built):
    data = {p.name: p.read_bytes() for p in built[0].rglob("*") if p.is_file()}
    assert data["empty.txt"] == b"" and data["spaces.txt"].strip() == b"" != data["spaces.txt"]
    assert [len(data[f"line-{n}.txt"]) for n in (3999, 4000, 4001)] == [3999, 4000, 4001]
    assert b"\r\n" in data["windows.md"] and data["bom.md"].startswith(b"\xef\xbb\xbf")
    with pytest.raises(UnicodeDecodeError):
        data["latin1.txt"].decode("utf-8")
    assert data["same-one.md"] == data["same-two.md"]
    assert len(data["big.md"]) > 60_000
    suffixes = {p.suffix for p in built[0].rglob("*") if p.is_file()}
    assert {".md", ".txt", ".json", ".toml", ".yaml", ".py", ".rs", ".js", ".ts", ".tsx", ".go", ".sql"} <= suffixes


def test_the_store_covers_every_way_a_document_is_kept(built):
    store = built[1]
    assert {t for t, in rows(store, "SELECT DISTINCT compression_tier FROM genes")} == {0, 1, 2}
    assert rows(store, "SELECT COUNT(*) FROM genes WHERE key_values LIKE '%is_parent=true%'")[0][0] >= 3
    assert rows(store, "SELECT COUNT(*) FROM genes WHERE is_fragment = 1")[0][0] >= 1
    text, = rows(store, "SELECT group_concat(content) FROM genes")[0]
    for piece in ("\ufffd", "\ufeff", "\u0130", "\u6e2c\u8a66", "\U0001f9ed"):
        assert piece in text, ascii(piece)
    assert "\r" not in text  # the command translates line ends


@pytest.mark.skipif(BINARY is None, reason="no cymatix program")
def test_an_engine_that_fails_is_an_error(built, tmp_path):
    with pytest.raises(RuntimeError, match="ingest failed"):
        ic.build(BINARY, tmp_path / "no-such-folder", tmp_path / "x.db")
