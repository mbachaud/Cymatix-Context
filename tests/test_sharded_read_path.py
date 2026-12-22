"""Sharded reads: route on what a shard holds, score on the right scale, and
keep the number of open connections bounded."""
import json
import threading

import pytest

from cymatix_context.genome import Genome
from cymatix_context.shard_router import ShardRouter
from cymatix_context.shard_schema import (
    init_main_db, open_main_db, register_shard, upsert_fingerprint,
)
from cymatix_context.sharding import ShardedGenomeAdapter
from tests.conftest import make_gene


def _shards(root, spec):
    """spec: {shard_name: [(content, domains), ...]} -> main.db path, {content: gene_id}"""
    main_path = str(root / "main.genome.db")
    main = open_main_db(main_path)
    init_main_db(main)
    ids = {}
    for name, docs in spec.items():
        path = str(root / f"{name}.db")
        g = Genome(path)
        for i, (content, domains) in enumerate(docs):
            gene = make_gene(content, domains=domains)
            gene.source_id = f"/{name}/{i}.md"
            ids[content] = g.upsert_gene(gene, apply_gate=False)
        g.close()
        register_shard(main, name, "reference", path, gene_count=len(docs))
        for i, (content, domains) in enumerate(docs):
            upsert_fingerprint(main, gene_id=ids[content], shard_name=name, source_id=f"/{name}/{i}.md",
                               domains_json=json.dumps(domains), entities_json="[]", key_values_json="[]")
    main.commit()
    main.close()
    return main_path, ids


@pytest.fixture
def two(tmp_path):
    return _shards(tmp_path, {
        "alpha": [("The tokenizer splits words on whitespace.", ["parsing"])],
        "beta": [("Rotate the credentials every ninety days.", ["security"])],
    })


def test_shard_is_searched_when_only_its_text_matches(two):
    """'credentials' is in beta's text but is nobody's tag."""
    main, ids = two
    r = ShardRouter(main)
    try:
        assert r.route(["credentials"], []) == ["beta"]
        got = [g.gene_id for g in r.query_genes(domains=["credentials"], entities=[], max_genes=4)]
        assert got == [ids["Rotate the credentials every ninety days."]]
    finally:
        r.close()


def test_a_tag_on_one_shard_does_not_hide_text_on_another(tmp_path):
    main, ids = _shards(tmp_path, {
        "alpha": [("Nothing relevant in here at all.", ["rotation"])],
        "beta": [("Rotation of the signing key is monthly.", ["security"])],
    })
    r = ShardRouter(main)
    try:
        got = {g.gene_id for g in r.query_genes(domains=["rotation"], entities=[], max_genes=4)}
        assert ids["Rotation of the signing key is monthly."] in got
    finally:
        r.close()


def test_tag_only_and_synonym_matches_still_route(tmp_path):
    main, _ = _shards(tmp_path, {
        "alpha": [("Plain body one.", ["go"])],
        "beta": [("Keep the redis ttl short.", ["ops"])],
    })
    r = ShardRouter(main, synonym_map={"cache": ["redis"]})
    try:
        assert r.route(["go"], []) == ["alpha"]      # tag, too short for FTS
        assert r.route(["cache"], []) == ["beta"]    # only via the synonym
        assert r.route(["zzz"], []) == []
    finally:
        r.close()


def test_routing_does_not_scan_the_fingerprint_table(two):
    main, _ = two
    r = ShardRouter(main)
    try:
        seen = []
        r.main_conn.set_trace_callback(seen.append)
        r.query_genes(domains=["credentials"], entities=[], max_genes=4)
        r.main_conn.set_trace_callback(None)
        assert not [s for s in seen if "LIKE" in s.upper()]
    finally:
        r.close()


def test_adapter_reports_the_scale_its_shards_score_on(two):
    main, _ = two
    a = ShardedGenomeAdapter(main)
    try:
        a.query_docs(domains=["credentials"], entities=[], max_genes=4)
        assert a._fusion_mode == a._router._open_shard("beta")._fusion_mode == "rrf"
    finally:
        a.close()


def _registry(store):
    return len(store._thread_reader_registry)


def test_readers_of_finished_threads_are_closed(tmp_path):
    g = Genome(str(tmp_path / "g.db"))
    try:
        conns = []
        for _ in range(8):
            t = threading.Thread(target=lambda: conns.append(g.read_conn))
            t.start()
            t.join()
        assert _registry(g) <= 1
        for c in conns[:-1]:
            with pytest.raises(Exception, match="closed"):
                c.execute("SELECT 1")
    finally:
        g.close()


def test_reader_of_a_live_thread_is_kept(tmp_path):
    g = Genome(str(tmp_path / "g.db"))
    go, ready, out = threading.Event(), threading.Event(), []

    def live():
        c = g.read_conn
        ready.set()
        go.wait(10)
        out.append(c.execute("SELECT count(*) FROM genes").fetchone()[0])

    t = threading.Thread(target=live)
    t.start()
    ready.wait(10)
    try:
        for _ in range(3):
            u = threading.Thread(target=lambda: g.read_conn)
            u.start()
            u.join()
        go.set()
        t.join()
        assert out == [0]
    finally:
        go.set()
        g.close()


def test_parallel_fanout_reuses_its_threads_and_connections(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_SHARD_WORKERS", "3")
    main, _ = _shards(tmp_path, {
        f"s{i}": [(f"common topic number {i}", ["topic"])] for i in range(5)})
    r = ShardRouter(main)
    try:
        def q():
            r.query_genes(domains=["common", "topic"], entities=[], max_genes=4)
            return {n: _registry(s) for n, s in r._shards.items()}
        q()
        threads = {t.ident for t in threading.enumerate() if t.name.startswith("cymatix-shard")}
        for _ in range(6):
            last = q()
        # One fan-out reader per shard whatever the worker or query count, plus
        # up to two for each store's own standing SQL workers.
        assert max(last.values()) <= 3
        assert threads == {t.ident for t in threading.enumerate() if t.name.startswith("cymatix-shard")}
    finally:
        r.close()
    assert not [t for t in threading.enumerate() if t.name.startswith("cymatix-shard")]


def test_fts_doc_count_is_cached_until_the_store_changes(tmp_path):
    g = Genome(str(tmp_path / "g.db"))
    try:
        g.upsert_gene(make_gene("first document"), apply_gate=False)
        assert g.fts_doc_count() == 1
        seen = []
        g.read_conn.set_trace_callback(seen.append)
        assert g.fts_doc_count() == 1
        assert not [s for s in seen if "COUNT" in s.upper()]
        g.read_conn.set_trace_callback(None)
        g.upsert_gene(make_gene("second document"), apply_gate=False)
        assert g.fts_doc_count() == 2
    finally:
        g.close()
