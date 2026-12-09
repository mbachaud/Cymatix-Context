"""Per-request ``retrieval_profile`` overrides.

A caller names a profile from ``[retrieval_profiles.<name>]``; that one
request runs with the profile's query-time ``[retrieval]`` / ``[budget]``
knobs on the same store. The contract pinned here:

* the override binds for one request only, and a concurrent request on the
  same store keeps the defaults (no shared state is mutated);
* only allowlisted query-time keys are accepted: unknown keys and keys read
  at ingest, construction or sidecar build are refused at config load;
* naming no profile (or ``default``) is the untouched path;
* session-delivery elision is namespaced by profile, so a retry under
  another profile is not hidden by the earlier deliveries.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from cymatix_context.config import BudgetConfig, CymatixConfig, load_config
from cymatix_context.genome import Genome
from cymatix_context.retrieval import profiles
from cymatix_context.retrieval.profiles import (
    ProfileError,
    RetrievalOverride,
    active_profile,
    bind_active_profile,
    delivery_session_id,
    parse_retrieval_profiles,
    resolve_profile,
    use_retrieval_profile,
)
from cymatix_context.schemas import (
    ChromatinState,
    EpigeneticMarkers,
    Gene,
    PromoterTags,
)

# ── Validation ────────────────────────────────────────────────────────


def test_default_profile_always_present_and_empty():
    parsed = parse_retrieval_profiles({}, CymatixConfig())
    assert parsed == {"default": {"description": "shipped defaults (no override)"}}
    assert CymatixConfig().retrieval_profiles == parsed
    assert resolve_profile(CymatixConfig(), "default") is None
    assert resolve_profile(CymatixConfig(), None) is None
    assert resolve_profile(CymatixConfig(), "") is None
    assert resolve_profile(CymatixConfig(), "default") is None


def test_valid_profile_parses_and_coerces():
    parsed = parse_retrieval_profiles(
        {"code": {"tantivy_meta_boost": 2, "rerank_enabled": False,
                  "min_delivered_docs": 8, "description": "code + API docs"}},
        CymatixConfig(),
    )
    assert parsed["code"]["tantivy_meta_boost"] == 2.0
    assert isinstance(parsed["code"]["tantivy_meta_boost"], float)
    assert parsed["code"]["rerank_enabled"] is False
    assert parsed["code"]["min_delivered_docs"] == 8


@pytest.mark.parametrize("key", ["no_such_knob", "fts5_wieght"])
def test_unknown_key_refused(key):
    with pytest.raises(ProfileError, match="unknown"):
        parse_retrieval_profiles({"p": {key: 1.0}}, CymatixConfig())


@pytest.mark.parametrize("key,value", [
    ("tantivy_schema", "v1"),            # read at sidecar build
    ("splade_enabled", True),            # [ingestion], read at ingest
    ("dense_embed_on_ingest", True),     # [ingestion], read at ingest
    ("entity_autolink_hub_cutoff", 0),   # [ingestion], read at ingest
    ("dense_embedding_enabled", True),   # [retrieval] but bound at store construction
    ("fusion_mode", "additive"),         # [retrieval] but not on the allowlist
    ("session_delivery_enabled", False), # [budget] but not on the allowlist
])
def test_non_query_time_key_refused(key, value):
    with pytest.raises(ProfileError, match="not a per-request"):
        parse_retrieval_profiles({"p": {key: value}}, CymatixConfig())


def test_bad_value_type_refused():
    with pytest.raises(ProfileError):
        parse_retrieval_profiles({"p": {"fts5_weight": "high"}}, CymatixConfig())
    with pytest.raises(ProfileError):
        parse_retrieval_profiles({"p": {"rerank_enabled": "yes"}}, CymatixConfig())


def test_invalid_value_refused_by_section_validation():
    # BudgetConfig.__post_init__ refuses a negative floor; the profile must too.
    with pytest.raises(ProfileError):
        parse_retrieval_profiles({"p": {"min_delivered_docs": -1}}, CymatixConfig())


def test_default_profile_cannot_carry_keys():
    with pytest.raises(ProfileError, match="default"):
        parse_retrieval_profiles({"default": {"fts5_weight": 2.0}}, CymatixConfig())


def test_unknown_profile_name_refused():
    with pytest.raises(ProfileError, match="unknown retrieval_profile"):
        resolve_profile(CymatixConfig(), "nope")


def test_load_config_reads_profiles_table(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text(
        "[retrieval_profiles.code]\n"
        "description = \"code and API docs\"\n"
        "tantivy_meta_boost = 2.0\n"
        "rerank_enabled = false\n",
        encoding="utf-8",
    )
    cfg = load_config(str(p))
    assert cfg.retrieval_profiles["default"] == {"description": "shipped defaults (no override)"}
    assert set(cfg.retrieval_profiles) == {"default", "code"}
    ov = resolve_profile(cfg, "code")
    assert isinstance(ov, RetrievalOverride)
    assert ov.name == "code"
    assert dict(ov.retrieval) == {"tantivy_meta_boost": 2.0, "rerank_enabled": False}


def test_load_config_bad_profile_fails_loudly(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text("[retrieval_profiles.bad]\ntantivy_schema = \"v1\"\n", encoding="utf-8")
    with pytest.raises(ProfileError):
        load_config(str(p))


def test_override_is_frozen():
    ov = RetrievalOverride.from_mapping("p", {"fts5_weight": 2.0})
    with pytest.raises(Exception):
        ov.name = "other"  # type: ignore[misc]


# ── Store knobs: one request only, thread-safe ─────────────────────────


def _store(**kw) -> Genome:
    return Genome(path=":memory:", dense_embedding_enabled=False, **kw)


def test_profile_binds_store_knob_for_the_call_only():
    store = _store(fts5_weight=12.0, tantivy_boosts=(1.0, 1.0, 1.0))
    try:
        ov = RetrievalOverride.from_mapping("code", {"fts5_weight": 2.0, "tantivy_meta_boost": 2.0})
        assert store._fts5_weight == 12.0
        with use_retrieval_profile(ov):
            assert active_profile() is ov
            assert store._fts5_weight == 2.0
            # Partial tantivy override keeps the store's other two boosts.
            assert store._tantivy_boosts == (1.0, 1.0, 2.0)
            assert store._tantivy_boost_kwargs()["meta_boost"] == 2.0
        assert active_profile() is None
        assert store._fts5_weight == 12.0
        assert store._tantivy_boosts == (1.0, 1.0, 1.0)
    finally:
        store.close()


def test_concurrent_request_keeps_defaults():
    store = _store(fts5_weight=12.0)
    try:
        ov = RetrievalOverride.from_mapping("p", {"fts5_weight": 2.0})
        both_inside = threading.Barrier(2, timeout=10)
        seen: dict = {}

        def profiled():
            with use_retrieval_profile(ov):
                both_inside.wait()
                seen["profiled"] = store._fts5_weight
                both_inside.wait()

        def plain():
            both_inside.wait()  # the profiled thread is now inside its override
            seen["plain"] = store._fts5_weight
            both_inside.wait()

        ts = [threading.Thread(target=profiled), threading.Thread(target=plain)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        assert seen == {"profiled": 2.0, "plain": 12.0}
    finally:
        store.close()


def test_override_follows_work_into_worker_threads():
    store = _store(fts5_weight=12.0)
    ov = RetrievalOverride.from_mapping("p", {"fts5_weight": 2.0})
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with use_retrieval_profile(ov):
                bound = pool.submit(bind_active_profile(lambda: store._fts5_weight)).result()
                unbound = pool.submit(lambda: store._fts5_weight).result()
            # The worker is reused afterwards and must be back on defaults.
            after = pool.submit(lambda: store._fts5_weight).result()
        assert (bound, unbound, after) == (2.0, 12.0, 12.0)
    finally:
        store.close()


def test_bind_is_identity_without_a_profile():
    fn = lambda: 1  # noqa: E731
    assert bind_active_profile(fn) is fn


# ── End to end on query_docs ──────────────────────────────────────────

POOL = 30
MARKER = "xylophone"
MARKER_IDX = 25  # below the max_genes*2 = 24 cut unless the rerank lifts it
MAX_GENES = 12


def _gene(content: str, gid: str) -> Gene:
    return Gene(
        gene_id=gid, content=content, complement="", codons=[],
        promoter=PromoterTags(domains=["topic"], entities=[], summary=content),
        epigenetics=EpigeneticMarkers(), chromatin=ChromatinState.OPEN,
        is_fragment=False,
    )


@pytest.fixture
def rerank_store():
    store = Genome(
        path=":memory:", dense_embedding_enabled=False, fusion_mode="rrf",
        rerank_enabled=False, rerank_depth=POOL,
        rerank_scorer=lambda q, texts: [1.0 if MARKER in t else 0.01 for t in texts],
    )
    for i in range(POOL):
        word = MARKER if i == MARKER_IDX else f"filler{i:02d}"
        store.upsert_gene(_gene(
            f"Document {i:02d} covers the subject matter at hand. It discusses "
            f"{word} in enough detail that the body is non-trivial prose.",
            f"g-{i:02d}",
        ), apply_gate=False)
    yield store
    store.close()


def _ids(store, **kw):
    docs = store.query_docs(["topic"], [], max_genes=MAX_GENES,
                            query_text="query text", use_harmonic=False, **kw)
    return [d.gene_id for d in docs]


def test_query_docs_profile_changes_one_request(rerank_store):
    marker = f"g-{MARKER_IDX:02d}"
    ov = RetrievalOverride.from_mapping("rerank", {"rerank_enabled": True})
    before = _ids(rerank_store)
    profiled = _ids(rerank_store, retrieval_profile=ov)
    after = _ids(rerank_store)
    assert marker not in before
    assert marker in profiled
    assert after == before
    assert active_profile() is None


def test_query_docs_concurrent_default_request_unaffected(rerank_store):
    marker = f"g-{MARKER_IDX:02d}"
    ov = RetrievalOverride.from_mapping("rerank", {"rerank_enabled": True})
    baseline = _ids(rerank_store)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [
            pool.submit(_ids, rerank_store, **({"retrieval_profile": ov} if i % 2 else {}))
            for i in range(16)
        ]
        results = [f.result() for f in futs]
    for i, got in enumerate(results):
        if i % 2:
            assert marker in got
        else:
            assert got == baseline


# ── Context-manager config overlay ────────────────────────────────────


def test_config_overlay_applies_inside_profile_only():
    from cymatix_context.context_manager import CymatixContextManager as ContextManager

    cm = ContextManager.__new__(ContextManager)
    base = CymatixConfig(budget=BudgetConfig(max_genes_per_turn=4))
    cm.config = base
    ov = RetrievalOverride.from_mapping("p", {"max_genes_per_turn": 9, "rerank_enabled": True})
    assert cm.config is base
    with use_retrieval_profile(ov, base_config=base):
        assert cm.config.budget.max_genes_per_turn == 9
        assert cm.config.retrieval.rerank_enabled is True
        assert cm.config is not base
    assert cm.config is base
    assert base.budget.max_genes_per_turn == 4  # base never mutated


# ── Session delivery ──────────────────────────────────────────────────


def test_delivery_session_is_namespaced_by_profile():
    assert delivery_session_id("s1") == "s1"
    assert delivery_session_id(None) is None
    ov = RetrievalOverride.from_mapping("code", {"fts5_weight": 2.0})
    with use_retrieval_profile(ov):
        assert delivery_session_id("s1") == "s1@profile:code"
        assert delivery_session_id(None) is None


def test_retry_under_profile_is_not_elided():
    """A doc delivered under the default profile is elided on a repeat, but
    the same doc retried under a named profile is delivered in full (and
    then elided on a second retry under that same profile)."""
    from tests.conftest import make_cymatix_config, make_gene
    from cymatix_context.context_manager import CymatixContextManager

    cm = CymatixContextManager(make_cymatix_config(
        budget=BudgetConfig(session_delivery_enabled=True, legibility_enabled=False,
                            full_text_delivery=False),
        synonym_map={},
    ))
    try:
        doc = make_gene("body", gene_id="abc123456789xyz")
        ov = RetrievalOverride.from_mapping("alt", {"fts5_weight": 2.0})

        def assemble():
            return cm._assemble("q", [doc], {doc.gene_id: "body"}, session_id="s1")

        first = assemble()
        assert "body" in first.expressed_context
        assert "↻" in assemble().expressed_context          # default repeat: elided
        with use_retrieval_profile(ov, base_config=cm.config):
            retry = assemble()
            assert "body" in retry.expressed_context      # profile retry: full
            assert "↻" not in retry.expressed_context
            assert "↻" in assemble().expressed_context    # same profile again: elided
    finally:
        cm.close()


def test_build_context_accepts_profile_name_and_rejects_unknown():
    from tests.conftest import make_cymatix_config
    from cymatix_context.context_manager import CymatixContextManager

    cfg = make_cymatix_config()
    cfg.retrieval_profiles = parse_retrieval_profiles({"alt": {"fts5_weight": 2.0}}, cfg)
    cm = CymatixContextManager(cfg)
    try:
        cm.build_context("what does the splice step do", retrieval_profile="alt")
        cm.build_context("what does the splice step do", retrieval_profile="default")
        with pytest.raises(ProfileError):
            cm.build_context("what does the splice step do", retrieval_profile="nope")
        assert active_profile() is None
    finally:
        cm.close()


# ── HTTP + MCP surface ────────────────────────────────────────────────


def test_context_endpoint_rejects_unknown_profile():
    from tests.conftest import make_client

    client = make_client()
    r = client.post("/context", json={"query": "anything", "retrieval_profile": "nope"})
    assert r.status_code == 400
    assert "default" in r.json()["allowed"]
    r = client.post("/context/packet", json={"query": "anything", "retrieval_profile": "nope"})
    assert r.status_code == 400


def test_context_endpoints_accept_default_profile():
    from tests.conftest import make_client

    client = make_client()
    assert client.post("/context", json={"query": "anything", "retrieval_profile": "default"}).status_code == 200
    assert client.post("/context/packet", json={"query": "anything", "retrieval_profile": "default"}).status_code == 200


def test_context_endpoint_runs_named_profile():
    from tests.conftest import make_client, make_cymatix_config

    cfg = make_cymatix_config()
    cfg.retrieval_profiles = parse_retrieval_profiles({"alt": {"fts5_weight": 2.0}}, cfg)
    client = make_client(cfg)
    r = client.post("/context", json={"query": "anything", "retrieval_profile": "alt"})
    assert r.status_code == 200
    r = client.post("/context/packet", json={"query": "anything", "retrieval_profile": "alt"})
    assert r.status_code == 200
    assert r.json()["retrieval_profile"] == "alt"


@pytest.mark.parametrize("tool", ["cymatix_context", "cymatix_document_query", "cymatix_context_packet"])
def test_mcp_tools_forward_profile(monkeypatch, tool):
    from cymatix_context.mcp import mcp_server

    sent = {}

    def fake_http(method, path, body=None, *a, **k):
        sent["body"] = body
        return {}

    monkeypatch.setattr(mcp_server, "_http", fake_http)
    fn = getattr(mcp_server, tool)
    fn = getattr(fn, "fn", fn)
    fn("q", retrieval_profile="code")
    assert sent["body"]["retrieval_profile"] == "code"
    fn("q")
    assert "retrieval_profile" not in sent["body"]


def test_profiles_module_has_no_shared_mutable_override_state():
    # The only cross-request carrier is a ContextVar.
    import contextvars
    assert isinstance(profiles._ACTIVE, contextvars.ContextVar)
    _ = time  # keep import used
