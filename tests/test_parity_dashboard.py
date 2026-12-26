"""What the launcher's dashboard asks a server for: both servers answer alike."""
from __future__ import annotations

import shutil
import time

import pytest

from scripts.parity.build_fixture import REPO
from tests.test_parity_security import ADMIN, BINARY, QUERY, both, same

pytestmark = pytest.mark.skipif(BINARY is None, reason="no cymatix program")


def test_components(tmp_path):
    with both(tmp_path, 'admin_token = "s3cret"') as servers:
        assert same(servers, "GET", "/admin/components")[0] == 401
        python, rust = (ask("GET", "/admin/components", headers=ADMIN)[2] for ask in servers)
        assert 0 <= rust.pop("last_activity_s_ago") < 60 and python.pop("last_activity_s_ago") >= 0
        assert rust == python
        assert {c["name"] for c in rust["components"]} == {"cpu_tagger", "entity_graph"}


def test_store_file(tmp_path):
    """The file that is open, also after another one took its place."""
    with both(tmp_path, "") as servers:
        for engine, ask in (("rust", servers[1]),):
            store = tmp_path / engine / "store.db"
            shown = ask("GET", "/admin/genome")[2]
            assert shown["path"] == str(store.resolve()) and shown["size_bytes"] == store.stat().st_size
            assert abs(shown["mtime"] - store.stat().st_mtime) < 60
            assert set(shown) == {"path", "configured_path", "env_override", "size_bytes", "mtime", "total_genes"}
            assert shown["total_genes"] > 0
            other = tmp_path / engine / "other" / "second.db"
            other.parent.mkdir()
            shutil.copy2(REPO / "tests/parity/store.db", other)
            assert ask("POST", "/admin/swap-db", {"path": str(other)})[0] == 200
            assert ask("GET", "/admin/genome")[2]["path"] == str(other.resolve())


def test_recent_stages(tmp_path):
    with both(tmp_path, "") as servers:
        assert same(servers, "GET", "/debug/pipeline/recent")[2] == {"events": [], "ring_max": 128}
        seen = []
        for ask in servers:
            answers = [ask("POST", "/context", QUERY)[2][0], ask("POST", "/context", {"query": "zzyzx qwertz"})[2][0]]
            ask("POST", "/context/packet", QUERY)
            events = ask("GET", "/debug/pipeline/recent?limit=200")[2]["events"]
            first = events[0]["request_id"]
            assert len(first) == 12 and {e["request_id"] for e in events if e is not events[-1]} >= {first}
            assert all(e["ms"] >= 0 and (ask is servers[0] or abs(e["ts"] - time.time()) < 60) for e in events)
            # The question log is part of the other writes in Rust.
            seen.append([(e["request_id"] == first, e["stage"], e.get("delivered_chunks"), e.get("delivered_chars"),
                          e.get("n_candidates"), e.get("splice_target")) for e in events
                         if e["stage"] not in ("cwola", "delivery_lookup", "delivery_log")])
            delivered = next(e for e in events if e["stage"] == "assemble")
            assert delivered["delivered_chunks"] == answers[0]["delivery"]["delivered_count"]
            assert len(ask("GET", "/debug/pipeline/recent?limit=3")[2]["events"]) == 3
        assert seen[1] == seen[0]
        assert [stage for is_first, stage, *_ in seen[1] if is_first] == [
            "classify", "extract", "express", "rerank", "splice", "assemble", "tail_writes"]


def test_the_ring_can_be_switched_off(tmp_path):
    with both(tmp_path, "", CYMATIX_PIPELINE_RING="0") as servers:
        for ask in servers:
            ask("POST", "/context", QUERY)
        assert same(servers, "GET", "/debug/pipeline/recent")[2]["events"] == []


def test_reload(tmp_path):
    with both(tmp_path, 'admin_token = "s3cret"') as servers:
        assert same(servers, "POST", "/admin/reload")[0] == 401
        unchanged = same(servers, "POST", "/admin/reload", headers=ADMIN)[2]
        assert unchanged["reloaded"] is True and "restart_required" not in unchanged
        before = [ask("POST", "/context", {**QUERY, "ignore_delivered": True})[2][0]["delivery"]["delivered_count"]
                  for ask in servers]
        config = tmp_path / "cymatix.toml"
        text = config.read_text(encoding="utf-8")
        old = next(line for line in text.splitlines() if line.startswith("max_genes_per_turn"))
        floor = next(line for line in text.splitlines() if line.startswith("min_delivered_docs"))
        config.write_text(text.replace(old, "max_genes_per_turn = 2").replace(floor, "min_delivered_docs = 0"), encoding="utf-8")
        changed = same(servers, "POST", "/admin/reload", headers=ADMIN)[2]
        assert changed["changes"]["max_genes_per_turn"]["new"] == 2
        after = [ask("POST", "/context", {**QUERY, "ignore_delivered": True})[2][0]["delivery"]["delivered_count"]
                 for ask in servers]
        assert before[0] == before[1] > 2 and after == [2, 2]
        # A protection cannot change under a running server, and a broken file changes nothing.
        rust = servers[1]
        config.write_text(text.replace('admin_token = "s3cret"', 'admin_token = "other"\nrequire_auth = true'), encoding="utf-8")
        answer = rust("POST", "/admin/reload", headers=ADMIN)[2]
        assert answer["restart_required"] == ["server.admin_token", "server.require_auth"]
        assert rust("GET", "/stats")[0] == 200 and rust("POST", "/admin/refresh", headers=ADMIN)[0] == 200
        assert "other" not in str(answer)
        config.write_text("[server\nadmin_token = 1", encoding="utf-8")
        assert "config_error" in rust("POST", "/admin/reload", headers=ADMIN)[2]["changes"]
        assert rust("POST", "/context", QUERY)[0] == 200


def test_shutdown(tmp_path):
    with both(tmp_path, 'admin_token = "s3cret"') as servers:
        assert same(servers, "POST", "/admin/shutdown", {"actor": "me"})[0] == 401
        assert servers[1]("GET", "/stats")[0] == 200
        answer = same(servers, "POST", "/admin/shutdown", {"actor": "me", "reason": "a test"}, headers=ADMIN)
        assert answer[2]["shutting_down"] is True and answer[2]["reason"] == "a test"
        assert servers[1].server.process.wait(timeout=20) == 0
        wal = tmp_path / "rust" / "store.db-wal"
        assert not wal.exists() or wal.stat().st_size == 0
