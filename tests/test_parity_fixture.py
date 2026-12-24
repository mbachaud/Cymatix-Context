"""The committed comparison stores match their builder and reach what they are for."""
from __future__ import annotations

import itertools
import json
import os
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from scripts.parity import build_fixture as fx

PARITY = Path(__file__).parent / "parity"
STORES = ("store", "store-parties")


def logical_dump(path: Path) -> dict[str, list]:
    """Every row of every table, plus what full-text search indexes.

    The FTS shadow tables hold SQLite's own b-tree layout, which may differ
    between SQLite versions, so the vocabulary stands in for them.
    """
    with closing(sqlite3.connect(path)) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE 'CREATE VIRTUAL%' "
            "AND name NOT LIKE 'genes_fts%' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out = {t: sorted(map(repr, conn.execute(f'SELECT * FROM "{t}"'))) for t in tables}
        out["fts"] = sorted(map(repr, conn.execute("SELECT * FROM genes_fts_vocab")))
    return out


def load_queries() -> list[dict]:
    return [json.loads(line) for line in (PARITY / "queries.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.fixture(scope="module")
def rebuilt(tmp_path_factory):
    out = tmp_path_factory.mktemp("parity")
    fx.build(out)
    return out


@pytest.mark.parametrize("store", STORES)
def test_committed_store_matches_the_builder(rebuilt, store):
    built, committed = logical_dump(rebuilt / f"{store}.db"), logical_dump(PARITY / f"{store}.db")
    assert built.keys() == committed.keys()
    for table in built:
        assert built[table] == committed[table], table
    assert len(built["genes"]) >= 40 and built["fts"]


def test_committed_queries_match_the_builder(rebuilt):
    assert (rebuilt / "queries.jsonl").read_text(encoding="utf-8") == \
        (PARITY / "queries.jsonl").read_text(encoding="utf-8")


def test_no_source_exists_on_disk():
    sources = {d.source for d in (*fx.main_documents(), *fx.party_documents()) if d.source}
    assert len(sources) > 200
    assert [s for s in sources if os.path.exists(s)] == []


def test_stores_are_small_single_files():
    for store in STORES:
        assert (PARITY / f"{store}.db").stat().st_size < 2_000_000
        assert not (PARITY / f"{store}.db-wal").exists()


def test_queries_are_well_formed():
    queries = load_queries()
    assert len(queries) >= 120
    assert len({q["id"] for q in queries}) == len(queries)
    for q in queries:
        assert q["store"] in STORES and q["endpoint"].startswith("/")
        assert q["body"] is None or q["body"]["clean"] and q["body"]["ignore_delivered"] and q["body"]["stage_dump"]


@pytest.fixture(scope="module")
def answers(tmp_path_factory):
    """Every question answered in-process, on copies of the stores, under both configs."""
    from fastapi.testclient import TestClient

    from cymatix_context.config import load_config
    from cymatix_context.server import create_app

    work = tmp_path_factory.mktemp("parity-run")
    out = {}
    with pytest.MonkeyPatch.context() as mp:
        for key, value in fx.ENV.items():
            mp.setenv(key, value)
        for store, config in itertools.product(STORES, (fx.REPO / "cymatix.toml", PARITY / "config-tight.toml")):
            copy = work / f"{store}-{config.stem}.db"
            shutil.copy2(PARITY / f"{store}.db", copy)
            mp.setenv("CYMATIX_GENOME_PATH", str(copy))
            # /context/packet reads [know] through this, not from the app's config.
            mp.setenv("CYMATIX_CONFIG", str(config))
            app = create_app(load_config(str(config)), plugins=[])
            with TestClient(app) as client:
                for q in load_queries():
                    if q["store"] == store and q["endpoint"] in ("/context", "/context/packet"):
                        r = client.post(q["endpoint"], json=q["body"])
                        body = r.json()
                        out[q["id"], config.stem] = (r.status_code, body[0] if isinstance(body, list) else body, q)
    return out


def test_every_kind_of_content_is_ranked_by_some_question(answers):
    kind_of = {d.gene_id: d.kind for d in (*fx.main_documents(), *fx.party_documents())}
    ranked = {kind_of[g] for _, body, _ in answers.values()
              for g in body.get("stage_dump", {}).get("stages", {}).get("ranked", [])}
    # Cold documents must never be ranked; an empty one has no text to deliver but keeps its tags.
    assert ranked == set(kind_of.values()) - {"cold"}


def test_every_stage_and_outcome_occurs(answers):
    stages, statuses, classes, tiers = set(), set(), set(), set()
    for status, body, _ in answers.values():
        dump = body.get("stage_dump", {}).get("stages", {})
        stages |= {name for name, value in dump.items() if value}
        statuses.add(status)
        classes.add(dump.get("classify", {}).get("cls"))
        tiers.add(dump.get("budget", {}).get("tier"))
    assert statuses == {200, 400}
    assert {"arithmetic", "factual", "procedural", "multi_hop", "default"} <= classes
    assert {"tight", "focused", "broad", "abstain"} <= tiers
    assert {
        "classify", "signals", "query_terms", "fts_terms", "title_terms",
        "tier.filename_anchor", "tier.tag_exact", "tier.tag_prefix", "tier.fts5", "tier.lex_anchor", "tier.harmonic",
        "add.authority", "add.party_attr", "add.access_rate",
        "shortlist", "fused", "combined", "ranked", "retrieved", "refined", "budget", "spliced", "packet",
        "know", "items",
    } <= stages


def test_know_and_miss_both_occur_often_enough(answers):
    """A wrong confidence formula must not be able to hide behind "stale"."""
    seen = Counter()
    for (_, config), (_, body, q) in answers.items():
        verdict = body.get("stage_dump", {}).get("stages", {}).get("know")
        if verdict:
            seen[q["endpoint"], verdict.get("reason", "know")] += 1
    for endpoint in ("/context", "/context/packet"):
        assert seen[endpoint, "know"] >= 8, seen
        assert seen[endpoint, "sparse"] >= 3, seen
    assert {"stale", "superseded", "denatured", "abstain", "no_promoter_match"} <= {reason for _, reason in seen}


def test_packet_titles_do_not_depend_on_the_system(answers):
    """Titles use ``PurePath(source).name``, which splits ``C:\\x\\y`` only on Windows."""
    packets = [b for _, b, q in answers.values()
               if q["endpoint"] == "/context/packet" or q["body"].get("response_mode") == "packet"]
    titles = [i["title"] for b in packets for part in ("verified", "stale_risk", "companions") for i in b.get(part, [])]
    sources = [i["source_id"] or "" for b in packets
               for part in ("verified", "stale_risk", "companions") for i in b.get(part, [])]
    assert len(titles) > 50
    assert not [s for s in sources if "\\" in s]


def test_token_budget_trims_some_answers(answers):
    assert any("budget-trimmed" in str(b.get("content", "")) for _, b, _ in answers.values())


def test_the_random_walk_changes_some_scores(answers, monkeypatch, tmp_path):
    """Without the walk the refined scores differ, so a wrong port of it cannot pass."""
    from cymatix_context.config import load_config
    from cymatix_context.context_manager import CymatixContextManager
    from cymatix_context.retrieval.stage_dump import dump_stages
    from cymatix_context.scoring import ray_trace

    for key, value in fx.ENV.items():
        monkeypatch.setenv(key, value)
    copy = tmp_path / "store.db"
    shutil.copy2(PARITY / "store.db", copy)
    monkeypatch.setenv("CYMATIX_GENOME_PATH", str(copy))
    monkeypatch.setattr(ray_trace, "harmonic_bin_boost", lambda *a, **k: {})
    query = "walkchain resonance"
    manager = CymatixContextManager(load_config(str(fx.REPO / "cymatix.toml")))
    try:
        with dump_stages(["refined"]) as dump:
            manager.build_context(query, read_only=True, ignore_delivered=True)
    finally:
        manager.close()
    with_walk = next(b for _, b, q in answers.values() if q["body"]["query"] == query)
    assert with_walk["stage_dump"]["stages"]["refined"] != dump.as_dict()["stages"]["refined"]
