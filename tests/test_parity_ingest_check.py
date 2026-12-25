"""The ingest check builds a store from awkward files and reports every real difference, and only those."""
from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing

import pytest

from cymatix_context.storage.indexes import COMPRESSED_PREFIX, fetch_indexed_fts_row
from scripts.parity import ingest_check as ic
from scripts.parity.write_check import compare_stores


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """The folder, and two stores Python made from it under different hash seeds."""
    root = tmp_path_factory.mktemp("ingest")
    folder = ic.write_folder(root / "files")
    return folder, [ic.build("python", folder, root / f"{seed}.db", hash_seed=seed) for seed in "12"]


@pytest.fixture
def pair(built, tmp_path):
    copies = [tmp_path / "a.db", tmp_path / "b.db"]
    for store, copy in zip(built[1], copies):
        shutil.copy2(store, copy)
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


def test_python_against_itself_is_equal(pair):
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
        rowid, gid, text, summary = fetch_indexed_fts_row(conn.cursor(), gene_id)
        fields = "INSERT INTO genes_fts({}rowid, gene_id, content, complement) VALUES ({}?, ?, ?, ?)"
        conn.execute(fields.format("genes_fts, ", "'delete', "), (rowid, gid, text, summary))
        conn.execute(fields.format("", ""), (rowid, gid, text.replace("meadow", "", 1), summary))
        conn.commit()
    found = compare_stores(*pair)
    assert [(d.stage, d.id) for d in found] == [("genes_fts", "meadow")], found


def test_a_store_is_complete_without_its_wal_file(built, pair):
    counts = [rows(path, "SELECT COUNT(*) FROM genes") for path in (built[1][0], pair[0])]
    assert counts[0] == counts[1] and counts[0][0][0] > 80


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
    store = built[1][0]
    assert {t for t, in rows(store, "SELECT DISTINCT compression_tier FROM genes")} == {0, 1, 2}
    assert rows(store, "SELECT COUNT(*) FROM genes WHERE key_values LIKE '%is_parent=true%'")[0][0] >= 3
    assert rows(store, "SELECT COUNT(*) FROM genes WHERE is_fragment = 1")[0][0] >= 1
    text, = rows(store, "SELECT group_concat(content) FROM genes")[0]
    for piece in ("\ufffd", "\ufeff", "\u0130", "\u6e2c\u8a66", "\U0001f9ed"):
        assert piece in text, ascii(piece)
    assert "\r" not in text  # the command translates line ends


def test_an_engine_that_fails_is_an_error(built, tmp_path):
    with pytest.raises(RuntimeError, match="ingest failed"):
        ic.build("python", tmp_path / "no-such-folder", tmp_path / "x.db")
