"""#620: the first line of a long, multi-line query keeps its weight.

Until v0.13.1 the lead keywords of a query reached FTS5 twice, so a bug
report's title counted double. #602 deduplicated the BM25 terms and the long
body then drowned the title out: SWE-bench and MULoc lost questions.
``[retrieval] query_title_weight`` adds the title's own BM25 score back, only
for queries that are long and have a title line.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from cymatix_context import native
from cymatix_context.config import RetrievalConfig, load_config
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.retrieval.query_title import fuse_title_hits, query_title_terms, search_terms
from tests.conftest import make_gene
from tests.test_native_authority import _need_native

TITLE = "zebrafish hydrator rejects walrus"
BODY = [f"bodyword{i:02d}" for i in range(30)]
REPORT = TITLE + "\n\n" + " ".join(BODY)
TITLE_TERMS = ["zebrafish", "hydrator", "rejects", "walrus"]


def _terms(q: str) -> list[str]:
    return list(dict.fromkeys(q.lower().split()))


# ── the gate ──────────────────────────────────────────────────────────


def test_title_terms_of_a_long_report():
    assert query_title_terms(REPORT, _terms(REPORT), min_terms=24) == TITLE_TERMS


@pytest.mark.parametrize("query", [
    "",
    " ".join(TITLE_TERMS + BODY),                 # one line: no title
    TITLE + "\n" + " ".join(BODY[:10]),           # too short to drown the title
    "fix walrus\n" + " ".join(BODY),              # title under three terms
    " ".join(BODY[:20]) + "\n" + " ".join(BODY[20:]),  # first line is most of the query
])
def test_gate_leaves_other_queries_alone(query):
    assert query_title_terms(query, _terms(query), min_terms=24) == []


def _title(first_line: str) -> list[str]:
    q = first_line + "\n" + " ".join(f"bodyword{i:02d}" for i in range(60))
    return query_title_terms(q, search_terms(q), min_terms=24)


@pytest.mark.parametrize("first_line", [
    "I will use the programming language pony.",       # the same on every question of a set
    "  You are an experienced database engineer.  ",
    "I'm trying to write a parser class.",
    "I\u2019ve got the following dataframe problem.",
    "PLEASE write a program that sorts numbers.",
    "Hi, the walrus hydrator crashes today.",
])
def test_a_sentence_spoken_to_the_reader_is_no_title(first_line):
    assert _title(first_line) == []


@pytest.mark.parametrize("first_line", [
    "utils.numberformat renders small decimals in exponential notation.",  # issue titles may end in a full stop
    "I keep getting TypeError: Invalid file: WindowsPath",                  # or start with I
    "Please support header rows in RestructuredText output",
    "I/O error while reading walrus files.",
    "i18n strings missing from walrus menu.",
    "Your walrus hydrator config breaks startup.",
])
def test_issue_titles_still_count(first_line):
    assert len(_title(first_line)) >= 3


def test_a_first_line_over_twenty_words_is_a_paragraph():
    # Short words are no search terms, but they count towards the length.
    line = "zebrafish hydrator rejects walrus" + " a" * 16
    assert _title(line) == TITLE_TERMS
    assert _title(line + " a") == []


def test_title_terms_are_a_subset_of_the_search_terms():
    """Stopwords and df-capped terms the search dropped stay dropped."""
    terms = [t for t in _terms(REPORT) if t != "rejects"]
    assert query_title_terms(REPORT, terms, min_terms=24) == ["zebrafish", "hydrator", "walrus"]


def test_title_terms_are_capped():
    title = " ".join(f"titleword{i:02d}" for i in range(20))
    q = title + "\n" + " ".join(f"bodyword{i:02d}" for i in range(60))
    assert len(query_title_terms(q, _terms(q), min_terms=24)) == 16


def test_fuse_adds_weighted_title_scores_and_is_deterministic():
    base = [("a", -10.0), ("c", -9.0), ("b", -9.0)]
    title = [("b", -4.0), ("d", -1.0)]
    assert fuse_title_hits(base, title, 2.0, 10) == [
        ("b", -17.0), ("a", -10.0), ("c", -9.0), ("d", -2.0)]
    assert fuse_title_hits([("z", -1.0), ("y", -1.0)], [], 2.0, 1) == [("y", -1.0)]


# ── the store ─────────────────────────────────────────────────────────


def _store(path: str, **kw) -> KnowledgeStore:
    store = KnowledgeStore(path, cover_index_autobuild=False, rerank_enabled=False,
                           filename_anchor_enabled=False, **kw)
    # Both hold the same number of words. The distractor shares more words with
    # the query, all from the body; the target answers the title.
    store.upsert_doc(make_gene(gene_id="target", domains=["shared"],
                               content=" ".join(TITLE_TERMS + [f"pad{i}" for i in range(12)])))
    store.upsert_doc(make_gene(gene_id="distractor", domains=["shared"],
                               content=" ".join(BODY[:8] + [f"fill{i}" for i in range(8)])))
    for i in range(20):
        store.upsert_doc(make_gene(gene_id=f"other{i}", domains=["misc"],
                                   content=f"unrelated filler document number {i} about nothing"))
    return store


def _rank(store: KnowledgeStore, query: str = REPORT) -> list[str]:
    # No tag matches, so text search alone decides the order.
    docs = store.query_docs(domains=["untagged"], entities=[], max_genes=4, query_text=query)
    return [d.gene_id for d in docs if d.gene_id in ("target", "distractor")]


def test_fts5_title_match_outranks_body_matches(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_TANTIVY", "0")
    store = _store(str(tmp_path / "s.db"), query_title_weight=2.0)
    try:
        assert _rank(store)[0] == "target"
        store._query_title_weight = 0.0
        assert _rank(store)[0] == "distractor"
    finally:
        store.close()


def test_tantivy_title_match_outranks_body_matches(tmp_path, monkeypatch):
    _need_native()
    monkeypatch.setenv("CYMATIX_TANTIVY", "1")
    path = tmp_path / "s.db"
    store = _store(str(path), query_title_weight=2.0)
    try:
        native.bm25_build_from_sqlite(str(path), str(path) + ".tantivy", num_threads=2, heap_mb=64)
        assert _rank(store)[0] == "target"
        store._query_title_weight = 0.0
        assert _rank(store)[0] == "distractor"
    finally:
        store.close()


def test_sharded_store_weighs_the_title_like_one_store(tmp_path):
    """The cross-shard text tier is scored again after the shards answer, so it
    has to apply the title weight itself."""
    if not native.has("bm25_search_shards"):
        pytest.skip("native build without bm25_search_shards")
    from cymatix_context.shard_router import ShardRouter
    from cymatix_context.storage.sidecars import build_all_sidecars
    from tests.test_sharded_read_path import _shards

    target = " ".join(TITLE_TERMS + [f"pad{i}" for i in range(12)])
    distractor = " ".join(BODY[:8] + [f"fill{i}" for i in range(8)])
    main, ids = _shards(tmp_path, {
        "one": [(target, ["misc"])] + [(f"unrelated filler number {i}", ["misc"]) for i in range(10)],
        "two": [(distractor, ["misc"])] + [(f"another filler entry {i}", ["misc"]) for i in range(10)],
    })
    # Keywords the extractor would send: a few from the title, more from the body.
    q = dict(domains=TITLE_TERMS[:2], entities=BODY[:8], max_genes=4, query_text=REPORT, read_only=True)
    tops = {}
    for weight in (0.0, 3.0):
        r = ShardRouter(main, rerank_enabled=False, filename_anchor_enabled=False,
                        query_title_weight=weight)
        try:
            for name in ("one", "two"):
                build_all_sidecars(r._open_shard(name).path)
            tops[weight] = [g.gene_id for g in r.query_genes(**q)][0]
        finally:
            r.close()
    assert tops == {0.0: ids[distractor], 3.0: ids[target]}


def test_one_line_query_runs_a_single_search(tmp_path, monkeypatch):
    """The gate costs nothing on ordinary questions: same statement, no second scan."""
    monkeypatch.setenv("CYMATIX_TANTIVY", "0")
    monkeypatch.setenv("CYMATIX_TIER_SQL_OVERLAP", "0")
    store = _store(str(tmp_path / "s.db"), query_title_weight=2.0)
    try:
        def scans(query):
            seen: list[str] = []
            store.read_conn.set_trace_callback(seen.append)
            _rank(store, query)
            store.read_conn.set_trace_callback(None)
            return [s for s in seen if "genes_fts MATCH" in s]
        assert len(scans(REPORT)) == len(scans(" ".join(TITLE_TERMS + BODY))) + 1
    finally:
        store.close()


# ── the config ────────────────────────────────────────────────────────


def test_config_round_trip_and_validation(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text("[retrieval]\nquery_title_weight = 1.5\nquery_title_min_terms = 40\n", encoding="utf-8")
    r = load_config(str(p)).retrieval
    assert (r.query_title_weight, r.query_title_min_terms) == (1.5, 40)
    with pytest.raises(ValueError, match="query_title_weight"):
        RetrievalConfig(query_title_weight=-1.0)


def test_shipped_toml_matches_the_dataclass_defaults():
    shipped = load_config(str(Path(__file__).resolve().parents[1] / "cymatix.toml")).retrieval
    rc = RetrievalConfig()
    assert rc.query_title_weight > 0
    assert shipped.query_title_weight == rc.query_title_weight
    assert shipped.query_title_min_terms == rc.query_title_min_terms


def test_request_profiles_may_set_the_title_weight():
    from cymatix_context.retrieval.profiles import QUERY_TIME_RETRIEVAL_KEYS
    assert {"query_title_weight", "query_title_min_terms"} <= set(QUERY_TIME_RETRIEVAL_KEYS)
