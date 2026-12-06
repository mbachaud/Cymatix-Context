"""Parallel ingest (``CymatixContextManager.ingest_many``) writes the same store as serial ingest.

Ingest has two passes per document: tag (chunk + ``CpuTagger.pack`` per strand,
about 87% of ingest time, all spaCy) and write (one transaction per document).
``ingest_many(items, workers=N)`` runs the tag pass for many documents at once
in a process pool and keeps the write pass in the main process, in input order.
The CPU tagger is deterministic, so the store is identical: every table, every
row, the same row order (insert order drives query-time tie-breaks). Wall-clock
columns are excluded from the comparison.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from cymatix_context.config import GenomeConfig
from cymatix_context.context_manager import CymatixContextManager
from tests.conftest import make_cymatix_config, requires_spacy_model

TIME_COLS = {"epigenetics", "observed_at", "last_seen", "last_verified_at", "mtime",
             "created_at", "updated_at", "ts", "timestamp"}
SKIP_TABLES = {"health_log", "sqlite_sequence"}


def _items(root: Path) -> list:
    """Text and code documents, some long enough to chunk (parent docs), on real paths."""
    root.mkdir(parents=True, exist_ok=True)
    items = []
    for i in range(9):
        body = (f"Report {i}: the Atlas{i} service in region{i % 3} handles billing{i} for "
                f"Acme Corp and Globex. Contact Jane Doe{i}. " * (1 if i % 3 else 90))
        p = root / f"note_{i}.md"
        p.write_text(body, encoding="utf-8")
        items.append((body, "text", {"path": str(p), "source_id": str(p)}))
    for i in range(3):
        code = (f"def handler_{i}(event):\n    return process_{i}(event)\n\n"
                f"def process_{i}(event):\n    return event['body{i}']\n") * (1 if i else 120)
        p = root / f"mod_{i}.py"
        p.write_text(code, encoding="utf-8")
        items.append((code, "code", {"path": str(p), "source_id": str(p)}))
    return items


def _manager(tmp_path: Path, name: str) -> CymatixContextManager:
    path = tmp_path / name / "genome.db"
    path.parent.mkdir(parents=True)
    cfg = make_cymatix_config(genome=GenomeConfig(path=str(path), cold_start_threshold=5))
    return CymatixContextManager(cfg)


def _dump(db: str) -> dict:
    c = sqlite3.connect(db)
    out = {}
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                          "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts_%' ORDER BY name"):
        if t in SKIP_TABLES:
            continue
        cols = [r[1] for r in c.execute(f"PRAGMA table_info('{t}')") if r[1] not in TIME_COLS]
        if not cols:
            continue
        sel = ", ".join(f'"{x}"' for x in cols)
        try:
            rows = c.execute(f'SELECT rowid, {sel} FROM "{t}" ORDER BY rowid').fetchall()
        except sqlite3.OperationalError:
            rows = c.execute(f'SELECT {sel} FROM "{t}" ORDER BY {sel}').fetchall()
        out[t] = rows
    c.close()
    return out


@requires_spacy_model
def test_parallel_ingest_writes_the_same_store_as_serial(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_DISABLE_LEARN", "1")
    items = _items(tmp_path / "docs")
    a = _manager(tmp_path, "serial")
    b = _manager(tmp_path, "parallel")
    try:
        serial_ids = [a.ingest(content, content_type=ct, metadata=md) for content, ct, md in items]
        results = b.ingest_many(items, workers=3)
        assert b.last_ingest_many_parallel is True
        assert [r.error for r in results] == [None] * len(items)
        assert [r.gene_ids for r in results] == serial_ids
        assert any(len(ids) > 1 for ids in serial_ids)  # parent docs exercised
        db_a, db_b = a.genome.path, b.genome.path
    finally:
        a.close()
        b.close()
    da, dbb = _dump(db_a), _dump(db_b)
    assert da.keys() == dbb.keys()
    for t in da:
        assert da[t] == dbb[t], t


@requires_spacy_model
def test_one_bad_item_does_not_stop_the_rest(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_DISABLE_LEARN", "1")
    items = _items(tmp_path / "docs")[:4]
    items.insert(2, (None, "text", None))  # not a string: fails in the tag pass
    m = _manager(tmp_path, "p")
    try:
        results = m.ingest_many(items, workers=2)
    finally:
        m.close()
    assert [r.error is None for r in results] == [True, True, False, True, True]
    assert all(r.gene_ids for i, r in enumerate(results) if i != 2)


@requires_spacy_model
def test_encoders_on_falls_back_to_serial(tmp_path, monkeypatch):
    """Encoders are per-process models; with one on, ingest_many stays serial (same results)."""
    monkeypatch.setenv("CYMATIX_DISABLE_LEARN", "1")
    items = _items(tmp_path / "docs")[:3]
    m = _manager(tmp_path, "p")
    try:
        # The SEMA codec is the remaining ingest-time encoder (BGE-M3 dense
        # was removed in #593).
        monkeypatch.setattr(m, "_sema_codec", object())
        assert m._parallel_ingest_possible() is False
    finally:
        m.close()


def test_workers_1_is_the_serial_path(tmp_path, monkeypatch):
    """No pool for one worker: ingest_many is a loop over ingest()."""
    m = _manager(tmp_path, "p")
    calls = []
    monkeypatch.setattr(m, "ingest", lambda content, content_type="text", metadata=None:
                        calls.append(content) or [f"g{len(calls)}"])
    try:
        res = m.ingest_many([("a", "text", None), ("b", "text", None)], workers=1)
    finally:
        m.close()
    assert calls == ["a", "b"] and [r.gene_ids for r in res] == [["g1"], ["g2"]]
    assert m.last_ingest_many_parallel is False
