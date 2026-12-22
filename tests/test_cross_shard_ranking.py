"""Candidates from several shards are ranked as one store would rank them."""
import threading

import pytest

from cymatix_context import native
from cymatix_context.genome import Genome
from cymatix_context.shard_router import ShardRouter
from cymatix_context.storage.sidecars import build_all_sidecars
from tests.test_sharded_read_path import _shards

needs_native = pytest.mark.skipif(
    not native.has("bm25_search_shards"), reason="native build without bm25_search_shards")

TOPIC = [(f"The scheduler retries a failed job {i} times before the job is dropped.", ["jobs"])
         for i in range(2, 9)]
NOISE = [(f"Holiday calendar entry {i}: the office is closed, no job today.", ["calendar"])
         for i in range(4)]
SPEC = {"noise": NOISE, "topic": TOPIC, "other": [("Colour palette notes for the logo.", ["design"])]}


def _index(router):
    return [build_all_sidecars(row[0]) for row in router.main_conn.execute("SELECT path FROM shards").fetchall()]


@pytest.fixture
def router(tmp_path):
    main, ids = _shards(tmp_path, SPEC)
    r = ShardRouter(main, rerank_enabled=False)
    _index(r)
    yield r, ids, tmp_path
    r.close()


def _dirs(r):
    return [r._open_shard(n)._tantivy_dir_if_fresh(r._open_shard(n).path) for n in SPEC]


@needs_native
def test_shard_scores_equal_one_index_over_the_same_documents(router):
    r, ids, tmp = router
    one = Genome(str(tmp / "one.db"))
    try:
        for name, docs in SPEC.items():
            for content, _domains in docs:
                one.upsert_gene(r._open_shard(name).get_doc(ids[content]), apply_gate=False)
    finally:
        one.close()
    build_all_sidecars(str(tmp / "one.db"))
    terms = ["scheduler", "job", "calendar"]
    whole = dict(native.bm25_search(str(tmp / "one.db.tantivy"), terms, 50))
    split = {g: s for hits in native.bm25_search_shards(_dirs(r), terms, 50) for g, s in hits}
    assert split.keys() == whole.keys()
    for g in whole:
        assert split[g] == pytest.approx(whole[g], rel=1e-5)


@needs_native
def test_shard_search_keeps_input_order_and_reports_failure_as_none(router):
    r, ids, tmp = router
    hits = native.bm25_search_shards(_dirs(r), ["calendar"], 50)
    assert [bool(h) for h in hits] == [True, False, False]
    assert native.bm25_search_shards(_dirs(r) + [str(tmp / "missing")], ["calendar"], 5) is None


@needs_native
def test_a_shard_can_be_rebuilt_while_all_shards_are_searched(router):
    """The search holds the swap lock (Windows cannot rename an open index)."""
    r, _ids, _tmp = router
    dirs = _dirs(r)
    noise = r._open_shard("noise").path
    stop, failed = threading.Event(), []

    def search():
        while not stop.is_set():
            if native.bm25_search_shards(dirs, ["calendar", "job"], 50) is None:
                failed.append(1)

    threads = [threading.Thread(target=search) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for _ in range(8):
            rep = build_all_sidecars(noise, num_threads=1, heap_mb=64)
            assert not rep["errors"], rep
    finally:
        stop.set()
        for t in threads:
            t.join(30)
    assert not failed


# Shards of very different size and vocabulary: "cache" is everywhere in one,
# rare in another, and the third only mentions the words in passing.
MIXED = {
    "small": [("Cache.", ["misc"]), ("Lunch menu and cache of snacks for the week ahead.", ["misc"])],
    "big": [(f"Cache eviction policy {i}: " + "entries leave the cache by age. " * (i % 4 + 1)
             + ("Eviction runs hourly. " * (i % 3)), ["infra"]) for i in range(14)],
    "side": [("Parking eviction notice for the garage.", ["office"]),
             ("Garage hours and entries.", ["office"]), ("Policy on visitors.", ["office"])],
}
QUESTIONS = [
    (["cache", "eviction"], ["policy"], "what is the cache eviction policy"),
    (["eviction"], ["hourly"], "does eviction run hourly"),
    (["entries"], ["age"], "do entries leave by age"),
]


@needs_native
@pytest.mark.parametrize("rerank", [False, True])
def test_order_matches_one_store_holding_the_same_documents(tmp_path, rerank):
    kw = dict(rerank_enabled=rerank, rerank_model="coverage")
    main, ids = _shards(tmp_path, MIXED)
    r = ShardRouter(main, **kw)
    one = Genome(str(tmp_path / "one.db"), **kw)
    try:
        for name, docs in MIXED.items():
            for content, _domains in docs:
                one.upsert_gene(r._open_shard(name).get_doc(ids[content]), apply_gate=False)
        _index(r)
        build_all_sidecars(one.path)
        for domains, entities, question in QUESTIONS:
            q = dict(domains=domains, entities=entities, max_genes=12, query_text=question, read_only=True)
            assert [g.gene_id for g in r.query_genes(**q)] == [g.gene_id for g in one.query_docs(**q)], question
            scores = list(r.last_query_scores.values())
            assert scores == sorted(scores, reverse=True)
    finally:
        r.close()
        one.close()


def test_without_current_indexes_the_old_merge_still_answers(tmp_path):
    main, ids = _shards(tmp_path, SPEC)
    r = ShardRouter(main, rerank_enabled=False)
    try:
        got = {g.gene_id for g in r.query_genes(domains=["scheduler"], entities=["job"], max_genes=6)}
        assert {ids[c] for c, _ in TOPIC} <= got
    finally:
        r.close()
