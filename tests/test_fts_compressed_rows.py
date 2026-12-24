"""The full-text index of documents that ``compress_to_euchromatin`` shortened.

The index keeps the full text while ``genes.content`` holds a one-line pointer.
FTS5 removes a row by its indexed text, so taking that text from the view left
the old terms behind; a search for one of them then failed with "database disk
image is malformed", or found the document that got the freed rowid.
"""
from __future__ import annotations

import sqlite3

import pytest

from cymatix_context.genome import Genome
from cymatix_context.write_queue import GenomeWriter
from tests.conftest import make_gene

LOW = "lowdens000000001"
TEXT = "Zanzibar ferry, zanzibar CAFÉ: Straße naïve \u6771\u4eac \u0416\u0443\u043a x_1 don't"


@pytest.fixture
def store(tmp_path):
    g = Genome(path=str(tmp_path / "genome.db"), synonym_map={})
    g.upsert_gene(make_gene("a document about pears", gene_id="other00000000001"))
    yield g
    g.close()


def _low(text=TEXT, gene_id=LOW, source="docs/low.md"):
    gene = make_gene(text, domains=["alpha"], entities=["beta"], gene_id=gene_id)
    gene.source_id = source
    gene.complement = "a short summary"
    return gene


def _compressed(store, **kw):
    store.upsert_gene(_low(**kw))
    assert store.compress_to_euchromatin(kw.get("gene_id", LOW))


def _terms(conn):
    return sorted(tuple(r) for r in conn.execute(
        "SELECT doc, col, offset, term FROM genes_fts_vocab"))


def _find(store, term):
    return [r[0] for r in store.conn.execute(
        "SELECT gene_id FROM genes_fts WHERE genes_fts MATCH ? ORDER BY rank", (term,))]


def _ranks(store, term):
    return [tuple(r) for r in store.conn.execute(
        "SELECT gene_id, rank FROM genes_fts WHERE genes_fts MATCH ? ORDER BY rank, gene_id", (term,))]


def _assert_like_rebuilt(store):
    """Terms, sizes and totals equal those of an index built anew.

    Only for a store without compressed rows, where index and view agree.
    """
    def state():
        return (_terms(store.conn),
                [tuple(r) for r in store.conn.execute("SELECT id, sz FROM genes_fts_docsize ORDER BY id")],
                store.conn.execute("SELECT block FROM genes_fts_data WHERE id = 1").fetchone()[0])
    store.conn.execute("INSERT INTO genes_fts(genes_fts, rank) VALUES ('integrity-check', 1)")
    kept = state()
    store.conn.execute("INSERT INTO genes_fts(genes_fts) VALUES ('rebuild')")
    assert kept == state()


def test_compressed_document_is_still_found_by_its_full_text(store):
    _compressed(store)
    assert _find(store, "zanzibar") == [LOW]


@pytest.mark.parametrize("text", [TEXT, "a new text on plums"], ids=["same text", "other text"])
def test_ingesting_again_leaves_no_old_terms(store, text):
    _compressed(store)
    store.upsert_gene(_low(text))
    assert _find(store, "zanzibar") == ([LOW] if text == TEXT else [])
    _assert_like_rebuilt(store)


def test_ingesting_again_under_other_tags_and_source(store):
    _compressed(store)
    again = _low(source="moved/file.md")
    again.promoter.domains = ["gamma"]
    store.upsert_gene(again)
    assert _find(store, "alpha") == []
    _assert_like_rebuilt(store)


def test_same_text_does_not_read_the_whole_index(store):
    """That read takes long on a large store, under the write lock."""
    _compressed(store)
    seen = []
    store.conn.set_trace_callback(seen.append)
    store.upsert_gene(_low())
    store.conn.set_trace_callback(None)
    assert any("'delete'" in s for s in seen)
    assert not [s for s in seen if "genes_fts_vocab" in s]


def test_deleting_leaves_no_old_terms(store):
    _compressed(store)
    assert store.delete_gene(LOW)
    assert _find(store, "zanzibar") == []
    store.upsert_gene(make_gene("a text on plums", gene_id="plums00000000001"))
    assert _find(store, "zanzibar") == []
    _assert_like_rebuilt(store)


def test_write_queue_leaves_no_old_terms(store):
    _compressed(store)
    values = list(store.conn.execute("SELECT * FROM genes WHERE gene_id = ?", (LOW,)).fetchone())
    columns = [r[1] for r in store.conn.execute("PRAGMA table_info(genes)")]
    values[columns.index("content")] = "a new text on plums"
    queue = GenomeWriter(store.path)
    try:
        written = queue.submit_gene_row(tuple(values), [], (LOW, "", ""))
        queue.flush()
        assert written.result(timeout=30) == LOW
    finally:
        queue.close()
    assert _find(store, "zanzibar") == []
    _assert_like_rebuilt(store)


def test_rebuild_keeps_the_full_text(store):
    _compressed(store)
    before = _terms(store.conn), _ranks(store, "zanzibar"), _ranks(store, "document OR caf\u00e9")
    store.rebuild_fts()
    assert (_terms(store.conn), _ranks(store, "zanzibar"), _ranks(store, "document OR caf\u00e9")) == before
    assert store.delete_gene(LOW)
    _assert_like_rebuilt(store)


def test_rebuild_at_open_keeps_the_full_text(tmp_path):
    path = str(tmp_path / "genome.db")
    g = Genome(path=path, synonym_map={})
    _compressed(g)
    for i in range(3):
        g.upsert_gene(make_gene(f"orphan number {i}", gene_id=f"orphan000000000{i}"))
    # Rows that go without their index entries make the next open rebuild.
    g.conn.execute("DELETE FROM genes WHERE gene_id LIKE 'orphan%'")
    g.conn.commit()
    g.close()
    g = Genome(path=path, synonym_map={})
    try:
        assert _find(g, "zanzibar") == [LOW]
        assert not [t for t in _terms(g.conn) if t[3] == "orphan"]
    finally:
        g.close()


def test_rebuild_repairs_a_store_the_old_code_damaged(store):
    _compressed(store)
    row = store.conn.execute("SELECT * FROM genes_fts_source WHERE gene_id = ?", (LOW,)).fetchone()
    store.conn.execute(
        "INSERT INTO genes_fts(genes_fts, rowid, gene_id, content, complement) VALUES ('delete', ?, ?, ?, ?)",
        tuple(row))
    store.conn.execute("DELETE FROM genes WHERE gene_id = ?", (LOW,))
    store.conn.commit()
    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        _find(store, "zanzibar")
    _compressed(store, gene_id="lowdens000000002", text="quagga text", source="docs/two.md")
    store.rebuild_fts()
    assert _find(store, "quagga") == ["lowdens000000002"]
    assert store.delete_gene("lowdens000000002")
    _assert_like_rebuilt(store)


@pytest.mark.parametrize("how", ["ingest", "delete"])
def test_row_whose_pointer_line_was_indexed(store, how):
    """After a plain FTS5 'rebuild' the index holds the pointer, not the text."""
    _compressed(store)
    store.conn.execute("INSERT INTO genes_fts(genes_fts) VALUES ('rebuild')")
    store.conn.commit()
    if how == "ingest":
        store.upsert_gene(_low())
    else:
        assert store.delete_gene(LOW)
    _assert_like_rebuilt(store)


@pytest.mark.parametrize("how", ["ingest", "delete"])
@pytest.mark.parametrize("text, source", [
    ("zanzibar [COMPRESSED:euchromatin] source=unknown ferry", None),
    (TEXT, "docs/a\x00b.md"),
], ids=["text quotes the pointer line", "NUL in the source"])
def test_odd_text_and_source(store, how, text, source):
    _compressed(store, text=text, source=source)
    if how == "ingest":
        store.upsert_gene(_low(text, source=source))
    else:
        assert store.delete_gene(LOW)
    assert _find(store, "zanzibar") == ([LOW] if how == "ingest" else [])
    _assert_like_rebuilt(store)
