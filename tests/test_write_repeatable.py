"""Two runs that make the same calls leave the same rows."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cymatix_context import clock
from cymatix_context.identity.registry import Registry
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.schemas import EpigeneticMarkers, Gene, PromoterTags
from cymatix_context.storage.co_activation import auto_link_by_entity

REPO = Path(__file__).resolve().parents[1]
NOW = 1798000000.0


def document(gene_id: str, linked=()) -> Gene:
    return Gene(gene_id=gene_id, content=f"text of {gene_id}", complement="", codons=["c"],
                promoter=PromoterTags(domains=["d"]),
                epigenetics=EpigeneticMarkers(created_at=NOW, last_accessed=NOW, co_activated_with=list(linked)))


@pytest.fixture
def store(tmp_path):
    s = KnowledgeStore(path=str(tmp_path / "s.db"))
    yield s
    s.close()


def links(store, gene_id):
    row = store.conn.execute("SELECT epigenetics FROM genes WHERE gene_id = ?", (gene_id,)).fetchone()
    return json.loads(row[0])["co_activated_with"]


def link_in_a_new_process(path: Path, hash_seed: str) -> list:
    """Store 15 documents, link them, and return every ``epigenetics`` value."""
    code = (
        "import sys\n"
        "from tests.test_write_repeatable import KnowledgeStore, document\n"
        "s = KnowledgeStore(path=sys.argv[1])\n"
        "ids = [f'doc{n:02d}' for n in range(15)]\n"
        "for i in ids: s.upsert_doc(document(i), apply_gate=False)\n"
        "s.link_coactivated(ids[:8]); s.link_coactivated(ids[5:])\n"
        "s.close()\n"
    )
    env = {**os.environ, "PYTHONHASHSEED": hash_seed, "CYMATIX_TEST_NOW": str(NOW), "PYTHONPATH": str(REPO)}
    done = subprocess.run([sys.executable, "-c", code, str(path)], cwd=REPO, env=env, capture_output=True, text=True,
                          timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT gene_id, epigenetics FROM genes ORDER BY gene_id").fetchall()
    finally:
        conn.close()


def test_links_do_not_depend_on_the_hash_seed(tmp_path):
    first = link_in_a_new_process(tmp_path / "a.db", "1")
    assert len(first) == 15
    assert first == link_in_a_new_process(tmp_path / "b.db", "2")


def test_a_full_link_list_keeps_its_entries(store):
    full = [f"old{n}" for n in range(10)]
    store.upsert_doc(document("a", linked=full), apply_gate=False)
    store.upsert_doc(document("b"), apply_gate=False)
    store.link_coactivated(["a", "b"])
    assert links(store, "a") == full


def test_new_links_follow_the_old_ones_in_ranked_order(store):
    for gene_id in "abcd":
        store.upsert_doc(document(gene_id, linked=["z", "c"] if gene_id == "a" else ()), apply_gate=False)
    store.link_coactivated(["d", "a", "c", "b"])
    assert links(store, "a") == ["z", "c", "d", "b"]


def test_a_document_with_unreadable_signals_does_not_stop_learning(store):
    for gene_id in "abc":
        store.upsert_doc(document(gene_id), apply_gate=False)
    store.conn.execute("UPDATE genes SET epigenetics = 'not json' WHERE gene_id = 'b'")
    store.conn.commit()
    store.touch_genes(["a", "b", "c"])
    store.link_coactivated(["a", "b", "c"])
    assert not store.conn.in_transaction
    signals = dict(store.conn.execute("SELECT gene_id, epigenetics FROM genes"))
    assert signals.pop("b") == "not json"
    assert {i: json.loads(s)["access_count"] for i, s in signals.items()} == {"a": 1, "c": 1}
    assert links(store, "a") == ["b", "c"] and links(store, "c") == ["a", "b"]


def test_entity_links_break_ties_by_id():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    # WITHOUT ROWID and a descending key: the scan order is the wrong order.
    conn.execute("CREATE TABLE entity_graph (entity TEXT, gene_id TEXT, PRIMARY KEY (entity, gene_id DESC)) WITHOUT ROWID")
    conn.execute("CREATE INDEX by_gene ON entity_graph(gene_id DESC, entity)")
    conn.execute("CREATE TABLE gene_relations (gene_id_a, gene_id_b, relation, confidence, updated_at, "
                 "PRIMARY KEY (gene_id_a, gene_id_b))")
    conn.executemany("INSERT INTO entity_graph VALUES (?, ?)",
                     [(e, f"peer{n:02d}") for n in range(14) for e in ("x", "y")])
    seen = []
    conn.set_trace_callback(seen.append)
    auto_link_by_entity("new", ["x", "y"], conn.cursor())
    linked = [r[0] for r in conn.execute("SELECT gene_id_b FROM gene_relations ORDER BY rowid")]
    assert linked == [f"peer{n:02d}" for n in range(10)]
    # The planner happens to group in id order, so the rows alone prove little.
    assert any(re.search(r"ORDER BY shared DESC,\s*gene_id", statement) for statement in seen)


def test_registry_uses_the_test_clock(store, monkeypatch):
    monkeypatch.setenv(clock.ENV, str(NOW))
    registry = Registry(store)
    person = registry.register_participant(party_id="party", handle="handle")
    registry.local_org("org")
    registry.ensure_party("second")
    registry.local_agent("agent", person.participant_id)
    registry.attribute_gene("gene", party_id="party")
    registry.emit_hitl_event(person.participant_id, "other")
    assert person.started_at == person.last_heartbeat == NOW
    assert [p.status for p in registry.list_participants()] == ["active"]
    for table, column in [("parties", "created_at"), ("participants", "started_at"), ("agents", "created_at"),
                          ("gene_attribution", "authored_at"), ("hitl_events", "ts")]:
        assert {r[0] for r in store.conn.execute(f"SELECT {column} FROM {table}")} == {NOW}, table
    assert store.conn.execute("SELECT created_at FROM orgs WHERE org_id = 'org'").fetchone()[0] == NOW

    monkeypatch.setenv(clock.ENV, str(NOW + 200))
    assert registry.sweep()["idle"] == 1
    assert registry.heartbeat(person.participant_id) is not None
    assert store.conn.execute("SELECT last_heartbeat FROM participants").fetchone()[0] == NOW + 200


def test_clock_reads_the_file_each_time(tmp_path, monkeypatch):
    moment = tmp_path / "now"
    monkeypatch.setenv(clock.ENV, f"@{moment}")
    moment.write_text("1798000000\n", encoding="utf-8")
    assert clock.now() == NOW
    moment.write_text("1798000060.5", encoding="utf-8")
    assert clock.now() == NOW + 60.5


@pytest.mark.parametrize("text", [None, "", "soon", "-4", "nan"])
def test_a_clock_file_without_a_moment_is_ignored(tmp_path, monkeypatch, text):
    if text is not None:
        (tmp_path / "now").write_text(text, encoding="utf-8")
    monkeypatch.setenv(clock.ENV, f"@{tmp_path / 'now'}")
    assert abs(clock.now() - time.time()) < 5
