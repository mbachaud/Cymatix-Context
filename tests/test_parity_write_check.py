"""The write check reports real differences between two stores, and only those."""
from __future__ import annotations

import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from scripts.parity import write_check as wc

STORE = Path(__file__).parent / "parity" / "store.db"


@pytest.fixture
def pair(tmp_path):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    shutil.copy2(STORE, a)
    shutil.copy2(STORE, b)
    return a, b


def edit(path, sql, *args):
    with closing(sqlite3.connect(path)) as conn:
        changed = conn.execute(sql, args).rowcount
        conn.commit()
    assert changed == 1, sql


def add_event(path, event_id, participant_id, ts=5.0):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT OR IGNORE INTO parties VALUES ('p', 'p', 'local', 1.0, NULL, NULL, NULL)")
        conn.execute("INSERT INTO participants (participant_id, party_id, handle, started_at, last_heartbeat, metadata) "
                     "VALUES (?, 'p', 'h', 1.0, 1.0, ?)", (participant_id, json.dumps({"me": f"presence:{participant_id}"})))
        conn.execute("INSERT INTO hitl_events (event_id, party_id, participant_id, ts, pause_type) "
                     "VALUES (?, 'p', ?, ?, 'other')", (event_id, participant_id, ts))
        conn.commit()


def test_equal_stores_have_no_differences(pair):
    assert wc.compare_stores(*pair) == []


def test_a_changed_number_is_reported(pair):
    edit(pair[1], "UPDATE harmonic_links SET weight = weight + 1e-6 WHERE rowid = 1")
    found = wc.compare_stores(*pair)
    assert [d.stage for d in found] == ["harmonic_links"] and "weight" in found[0].path


def test_a_tiny_difference_is_not_reported(pair):
    edit(pair[1], "UPDATE harmonic_links SET weight = weight * (1 + 1e-12) WHERE rowid = 1")
    assert wc.compare_stores(*pair) == []


@pytest.mark.parametrize("side, missing", [(0, "expected"), (1, "actual")])
def test_a_missing_or_extra_row_is_reported(pair, side, missing):
    edit(pair[side], "DELETE FROM harmonic_links WHERE rowid = 3")
    found = wc.compare_stores(*pair)
    assert [d.stage for d in found] == ["harmonic_links"]
    assert getattr(found[0], missing) == wc.MISSING


def test_a_swapped_order_inside_a_json_list_is_reported(pair):
    with closing(sqlite3.connect(pair[1])) as conn:
        gene_id, text = conn.execute(
            "SELECT gene_id, epigenetics FROM genes WHERE json_valid(epigenetics) "
            "AND json_array_length(epigenetics, '$.co_activated_with') > 1 LIMIT 1").fetchone()
    value = json.loads(text)
    value["co_activated_with"].reverse()
    edit(pair[1], "UPDATE genes SET epigenetics = ? WHERE gene_id = ?", json.dumps(value), gene_id)
    found = wc.compare_stores(*pair)
    assert [d.stage for d in found] == ["genes"] and "co_activated_with" in found[0].path


def test_json_spacing_is_not_reported(pair):
    with closing(sqlite3.connect(pair[1])) as conn:
        gene_id, text = conn.execute(
            "SELECT gene_id, epigenetics FROM genes WHERE json_valid(epigenetics) LIMIT 1").fetchone()
    edit(pair[1], "UPDATE genes SET epigenetics = ? WHERE gene_id = ?", json.dumps(json.loads(text), indent=1), gene_id)
    assert wc.compare_stores(*pair) == []


def test_random_ids_are_compared_by_order_of_appearance(pair):
    add_event(pair[0], "e" * 32, "1" * 32)
    add_event(pair[1], "f" * 32, "2" * 32)
    assert wc.compare_stores(*pair) == []
    edit(pair[1], "UPDATE hitl_events SET ts = 6.0")
    assert [d.stage for d in wc.compare_stores(*pair)] == ["hitl_events"]


def test_buckets_are_not_compared_but_the_question_is(pair):
    for path, bucket, query in ((pair[0], "A", "q"), (pair[1], None, "q")):
        edit(path, "INSERT INTO cwola_log (ts, query, bucket) VALUES (1.0, ?, ?)", query, bucket)
    assert wc.compare_stores(*pair) == []
    edit(pair[1], "UPDATE cwola_log SET query = 'other'")
    assert [d.stage for d in wc.compare_stores(*pair)] == ["cwola_log"]


def test_documents_stored_in_another_order_are_reported(pair):
    with closing(sqlite3.connect(pair[1])) as conn:
        conn.execute("UPDATE genes SET rowid = rowid + 100000 WHERE rowid = 1")
        conn.execute("INSERT INTO genes_fts(genes_fts) VALUES ('rebuild')")
        conn.commit()
    assert "order" in {d.path for d in wc.compare_stores(*pair)}


def test_a_damaged_text_index_is_reported(pair):
    # The index keeps no text of its own, so a silent edit leaves it wrong.
    edit(pair[1], "UPDATE genes SET content = content || ' unindexed' WHERE rowid = 1")
    assert "integrity-check" in {d.path for d in wc.compare_stores(*pair)}


def test_a_table_one_store_lacks_is_reported(pair):
    with closing(sqlite3.connect(pair[1])) as conn:
        conn.execute("DROP TABLE health_log")
        conn.commit()
    assert [d.stage for d in wc.compare_stores(*pair)] == ["health_log"]


def test_the_sequence_covers_what_the_plan_names():
    lines = wc.load_sequence()
    assert [line["at"] for line in lines] == sorted(line["at"] for line in lines)
    bodies = [(line["path"], line.get("body") or {}) for line in lines]
    contexts = [body for path, body in bodies if path == "/context"]
    for flag in ("read_only", "ignore_delivered", "clean"):
        assert any(body.get(flag) for body in contexts), flag
    assert any(body.get("retrieval_profile") for body in contexts)
    assert any("session_id" not in body for body in contexts)
    asked = [(body["query"], body["session_id"]) for body in contexts if "session_id" in body]
    assert len(set(asked)) < len(asked)
    assert len({body.get("party_id") for body in contexts}) > 2
    assert any(path == "/context/packet" and body.get("session_id") for path, body in bodies)
    paths = " ".join(path for path, _ in bodies)
    for part in ("/sessions/register", "/announce", "/heartbeat", "/hitl/emit"):
        assert part in paths, part
    chats = [body for path, body in bodies if path == "/v1/chat/completions"]
    assert {bool(body.get("stream")) for body in chats} == {True, False}
    texts = [json.dumps(body, ensure_ascii=False) for body in chats]
    assert len(set(texts)) < len(texts) and any(not text.isascii() for text in texts)


def test_saved_values_are_filled_in():
    values = {}
    wc.save_values({"ID": "participant.id", "FIRST": "items.0"}, {"participant": {"id": "x1"}, "items": ["y"]}, values)
    assert wc.fill({"path": "/sessions/$ID/announce", "n": [1, "$FIRST"]}, values) == {
        "path": "/sessions/x1/announce", "n": [1, "y"]}
    with pytest.raises(KeyError, match="NOBODY"):
        wc.fill("$NOBODY", values)


@pytest.mark.parametrize("name", ["store", "store-parties"])
def test_two_python_runs_with_other_hash_seeds_agree(tmp_path, name):
    source = STORE.with_name(f"{name}.db")
    with ThreadPoolExecutor(2) as pool:
        runs = list(pool.map(lambda seed: wc.run("python", source, tmp_path / seed, hash_seed=seed), ("1", "2")))
    assert [str(d) for d in wc.compare_runs(*runs)] == []
    with closing(sqlite3.connect(wc.store_of(runs[0]))) as conn:
        count = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("health_log", "cwola_log", "session_delivery_log", "participants", "hitl_events")}
        saved = conn.execute("SELECT COUNT(*) FROM genes WHERE content LIKE 'User query: %'").fetchone()[0]
    assert all(count.values()), count
    assert saved >= 3


def test_a_short_id_is_not_taken_for_that_of_something_else(pair):
    add_event(pair[0], "abc" + "1" * 29, "abc" + "2" * 29)
    add_event(pair[1], "def" + "3" * 29, "063" + "4" * 29)
    with closing(sqlite3.connect(pair[0])) as a, closing(sqlite3.connect(pair[1])) as b:
        translate = wc._Translate(a, b)
    assert translate("[gene=presence:abc x]") == "[gene=presence:063 x]"
