"""The fixture builder must walk corpus folders in a fixed order.

Identical files collapse to one document, and the document keeps the path of
the file ingested last; its domain tags come from that path. ``os.walk``
returns entries in filesystem order: alphabetical (case-insensitive) on NTFS,
hash order on ext4. An unsorted walk therefore builds a different bed from the
same corpus on Linux than on Windows (cosqa: 2,236 of 6,271 documents kept a
different file, so their tags differed).

These tests make ``os.walk`` return entries in reverse order, as a stand-in for
a filesystem that does not list alphabetically, and check that the builder
still visits files in NTFS order.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import build_fixture_matrix as bfm  # noqa: E402

_REAL_WALK = os.walk


def _reversed_walk(top, *args, **kwargs):
    """os.walk that lists directories and files in reverse order.

    Reverses ``dirnames`` in place before yielding so the caller's
    ``dirnames[:] = ...`` pruning still controls the descent.
    """
    for dirpath, dirnames, filenames in _REAL_WALK(top, *args, **kwargs):
        dirnames.sort(reverse=True)
        filenames.sort(reverse=True)
        yield dirpath, dirnames, filenames


@pytest.fixture
def tree(tmp_path):
    body = "def f():\n    return 1\n" * 20
    for rel in ("a.py", "B.py", "c.py", "A/x.py", "b/y.py", "b/Z.py"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return tmp_path


# NTFS order: case-insensitive by name, a directory's files before its subdirs.
EXPECTED = ["a.py", "B.py", "c.py", "A/x.py", "b/y.py", "b/Z.py"]


def _rel(root, paths):
    return [os.path.relpath(p, root).replace(os.sep, "/") for p in paths]


def test_iter_ingestable_files_order_is_filesystem_independent(tree, monkeypatch):
    monkeypatch.setattr(os, "walk", _reversed_walk)
    stats = {"missing_roots": [], "skipped": 0}
    files = bfm._iter_ingestable_files([str(tree)], set(), [], stats, min_bytes=1)
    assert _rel(tree, [f for f, _ext in files]) == EXPECTED


def test_ingest_tree_order_is_filesystem_independent(tree, monkeypatch):
    monkeypatch.setattr(os, "walk", _reversed_walk)
    seen: list[str] = []

    class Tagger:
        def pack(self, content, content_type, source_id, sequence_index):
            seen.append(source_id)
            return SimpleNamespace(is_fragment=False)

    class Chunker:
        def chunk(self, content, content_type):
            return [SimpleNamespace(content=content, is_fragment=False)]

    genome = SimpleNamespace(upsert_gene=lambda gene: None)
    stats = {"missing_roots": [], "skipped": 0, "errors": 0, "files": 0,
             "genes": 0, "t0": 0.0}
    bfm.ingest_tree(str(tree), genome, Tagger(), Chunker(), stats, set(), [],
                    min_bytes=1)
    assert _rel(tree, seen) == EXPECTED
