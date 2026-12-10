"""Issue #593 step 1: deprecation warnings for retired knobs.

Each knob below turns on a path that is off by default and scheduled for
removal. Setting one must warn once per process (log WARNING + a
DeprecationWarning), naming the key, the tombstone tag and the issue, and
``/admin/config-dump`` must list it. Defaults and the shipped cymatix.toml
must stay silent. Behaviour is unchanged: the knob still takes effect.
"""
from __future__ import annotations

import logging
import warnings
from pathlib import Path

import pytest

from cymatix_context import config as cfgmod
from cymatix_context.config import (
    CymatixConfig,
    ServerConfig,
    deprecated_knobs_set,
    load_config,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# (toml section, toml line, dotted key reported)
RETIRED = [
    ("retrieval", "dense_embedding_enabled = true", "retrieval.dense_embedding_enabled"),
    ("ingestion", "dense_embed_on_ingest = true", "ingestion.dense_embed_on_ingest"),
    ("ingestion", "splade_enabled = true", "ingestion.splade_enabled"),
    ("ingestion", "sema_embed_on_ingest = true", "ingestion.sema_embed_on_ingest"),
    ("context", "cold_tier_enabled = true", "context.cold_tier_enabled"),
    ("retrieval", "cover_walk_enabled = true", "retrieval.cover_walk_enabled"),
    ("retrieval", "pki_enabled = true", "retrieval.pki_enabled"),
    ("retrieval", 'fusion_mode = "additive"', "retrieval.fusion_mode"),
    ("retrieval", 'blend_mode = "legacy"', "retrieval.blend_mode"),
]


@pytest.fixture(autouse=True)
def _fresh_warning_state(monkeypatch):
    monkeypatch.delenv("CYMATIX_ENCODER_URL", raising=False)
    cfgmod._reset_retired_warnings()
    yield
    cfgmod._reset_retired_warnings()


def _write_toml(tmp_path: Path, section: str, line: str) -> Path:
    p = tmp_path / "cymatix.toml"
    p.write_text(f"[{section}]\n{line}\n", encoding="utf-8")
    return p


def _retired_records(caplog):
    return [
        r for r in caplog.records
        if r.levelno >= logging.WARNING and cfgmod.RETIRED_KNOBS_TAG in r.getMessage()
    ]


def test_defaults_report_nothing():
    assert deprecated_knobs_set(CymatixConfig()) == []


def test_shipped_toml_is_silent(caplog):
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        cfg = load_config(str(REPO_ROOT / "cymatix.toml"))
    assert deprecated_knobs_set(cfg) == []
    assert _retired_records(caplog) == []


def test_shipped_toml_sets_no_removed_keys(caplog):
    """A key deleted outright (#593) must also leave the shipped cymatix.toml,
    or every load logs "Unknown keys"."""
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        load_config(str(REPO_ROOT / "cymatix.toml"))
    unknown = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("Unknown keys")]
    assert unknown == []


@pytest.mark.parametrize("section,line,key", RETIRED, ids=[r[2] for r in RETIRED])
def test_each_retired_knob_warns_and_is_reported(tmp_path, caplog, section, line, key):
    path = _write_toml(tmp_path, section, line)
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        with pytest.warns(DeprecationWarning, match=key.replace(".", r"\.")):
            cfg = load_config(str(path))
    assert deprecated_knobs_set(cfg) == [key]
    recs = _retired_records(caplog)
    assert len(recs) == 1
    msg = recs[0].getMessage()
    assert key in msg
    assert "#593" in msg


def test_python_encoder_daemon_is_gone_but_rerank_client_stays():
    """#593 PR A: the Python daemon is removed; the rerank client it shared
    with native/rerank-daemon (#602) stays, rerank-only."""
    import importlib.util

    assert importlib.util.find_spec("cymatix_context.encoder_daemon") is None
    from cymatix_context.backends import encoder_client

    assert hasattr(encoder_client.EncoderClient, "encode_rerank")
    for gone in ("encode_dense", "encode_splade", "encode_sema", "encode_bundle"):
        assert not hasattr(encoder_client.EncoderClient, gone), gone
    for gone in ("RemoteBGEM3Codec", "RemoteSemaCodec"):
        assert not hasattr(encoder_client, gone), gone


# Knobs whose code path has been removed (#593 step 2), with the modules that
# went with them. Each removal PR adds its rows here.
REMOVED = [
    # (toml section, toml line, dotted key, modules that must be gone)
    # PR B — BGE-M3 dense retrieval + dense ingest + the ANN gate
    ("retrieval", "dense_embedding_enabled = true", "retrieval.dense_embedding_enabled",
     ("cymatix_context.backends.bgem3_codec",)),
    ("ingestion", "dense_embed_on_ingest = true", "ingestion.dense_embed_on_ingest",
     ("cymatix_context.backends.bgem3_codec",)),
    # PR C — SPLADE sparse expansion (ingest-time index + query-time tier)
    ("ingestion", "splade_enabled = true", "ingestion.splade_enabled",
     ("cymatix_context.backends.splade_backend",)),
    # PR D — SEMA / MiniLM ingest, the Tier-4 sema_boost / sema_cold re-rank,
    # and the cold tier, which could only search by SEMA vector
    ("ingestion", "sema_embed_on_ingest = true", "ingestion.sema_embed_on_ingest",
     ("cymatix_context.backends.sema", "cymatix_context.backends.sema_codec")),
    ("context", "cold_tier_enabled = true", "context.cold_tier_enabled",
     ("cymatix_context.backends.sema",)),
    # PR E — the COVER-edge walk and the Tier-0 path_key_index (PKI) read gate
    ("retrieval", "cover_walk_enabled = true", "retrieval.cover_walk_enabled",
     ("cymatix_context.retrieval.cover_walk",)),
    ("retrieval", "pki_enabled = true", "retrieval.pki_enabled", ()),
    # PR F — additive fusion and the legacy blend
    ("retrieval", 'fusion_mode = "additive"', "retrieval.fusion_mode", ()),
    ("retrieval", 'blend_mode = "legacy"', "retrieval.blend_mode", ()),
]


@pytest.mark.parametrize("section,line,key,modules", REMOVED, ids=[r[2] for r in REMOVED])
def test_removed_knob_is_ignored_and_says_so(tmp_path, caplog, section, line, key, modules):
    """#593 step 2: the path is gone; the key still loads, warns once, does nothing."""
    import importlib.util

    for mod in modules:
        assert importlib.util.find_spec(mod) is None, f"{mod} should be removed"
    path = _write_toml(tmp_path, section, line)
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            cfg = load_config(str(path))
    assert deprecated_knobs_set(cfg) == [key]
    msg = _retired_records(caplog)[0].getMessage()
    assert "has been removed" in msg and "ignored" in msg
    assert "still takes effect" not in msg


def test_removed_dense_tuning_keys_are_no_longer_config_fields():
    """#593 PR B: the dense/ANN tuning knobs are deleted outright (an old
    config that sets one gets the loader's "Unknown keys" warning)."""
    from dataclasses import fields as dc_fields

    from cymatix_context.config import Hardware, IngestionConfig, RetrievalConfig

    gone = {
        RetrievalConfig: {"dense_embedding_dim", "dense_model", "dense_pool_floor_genes",
                          "dense_pool_size", "dense_weight", "dense_additive_weight",
                          "dense_additive_min_cosine", "semantic_dense_additive_weight",
                          "semantic_broaden_routing", "ann_similarity_threshold",
                          "ann_threshold_min_genes", "ann_threshold_max_genes",
                          "ann_threshold_mode", "ann_threshold_sigma_multiplier"},
        IngestionConfig: {"dense_passage_char_cap"},
        Hardware: {"dense_device"},
    }
    for cls, names in gone.items():
        present = names & {f.name for f in dc_fields(cls)}
        assert not present, f"{cls.__name__} still has {sorted(present)}"


def test_removed_splade_tuning_keys_are_no_longer_config_fields():
    """#593 PR C: the SPLADE tuning knobs are deleted outright; only the
    retired ``splade_enabled`` switch still parses (and warns)."""
    from dataclasses import fields as dc_fields

    from cymatix_context.config import Hardware, IngestionConfig, RetrievalConfig

    gone = {
        IngestionConfig: {"splade_model", "splade_content_cap",
                          "splade_auto_enable_below_genes",
                          "splade_auto_disable_above_genes"},
        RetrievalConfig: {"splade_weight", "splade_df_cap_fraction"},
        Hardware: {"splade_device"},
    }
    for cls, names in gone.items():
        present = names & {f.name for f in dc_fields(cls)}
        assert not present, f"{cls.__name__} still has {sorted(present)}"


def test_splade_on_does_not_create_or_write_the_index(tmp_path):
    """#593 PR C: a store built with the retired switch on writes no
    splade_terms rows (the table is no longer created on new stores)."""
    from cymatix_context.knowledge_store import KnowledgeStore
    from cymatix_context.storage import indexes

    assert not hasattr(indexes, "sync_splade_index")
    assert not hasattr(indexes, "resolve_splade_enabled")
    store = KnowledgeStore(path=str(tmp_path / "g.db"))
    try:
        assert not hasattr(store, "_splade_enabled")
        row = store.conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='splade_terms'"
        ).fetchone()
        assert row[0] == 0
    finally:
        store.close()


def test_removed_sema_and_cold_tier_tuning_keys_are_no_longer_config_fields():
    """#593 PR D: the SEMA and cold-tier tuning knobs are deleted outright;
    only the retired switches (sema_embed_on_ingest, cold_tier_enabled)
    still parse (and warn)."""
    from dataclasses import fields as dc_fields

    from cymatix_context.config import (
        ContextConfig,
        Hardware,
        IngestionConfig,
        RetrievalConfig,
    )

    gone = {
        IngestionConfig: {"sema_model"},
        RetrievalConfig: {"sema_boost_weight", "sema_cold_weight"},
        Hardware: {"sema_device"},
        ContextConfig: {"cold_tier_min_hot_genes", "cold_tier_k", "cold_tier_min_cosine"},
    }
    for cls, names in gone.items():
        present = names & {f.name for f in dc_fields(cls)}
        assert not present, f"{cls.__name__} still has {sorted(present)}"


def test_store_has_no_sema_or_cold_tier_path(tmp_path):
    """#593 PR D: the store takes no SEMA codec and has no cold-tier query."""
    import inspect

    from cymatix_context.knowledge_store import KnowledgeStore

    assert "sema_codec" not in inspect.signature(KnowledgeStore.__init__).parameters
    for gone in ("query_cold_tier", "invalidate_sema_cache",
                 "invalidate_cold_sema_cache", "_build_sema_cache"):
        assert not hasattr(KnowledgeStore, gone), gone


def test_cold_tier_on_is_ignored_by_the_retriever(tmp_path):
    """#593 PR D: cold_tier_enabled = true (or include_cold) adds nothing."""
    from cymatix_context.context_manager import CymatixContextManager

    assert not hasattr(CymatixContextManager, "_cold_tier_peek")


def test_old_store_sema_vectors_still_decode(tmp_path):
    """#593 PR D: a pre-removal store keeps its genes.embedding column and
    the stored vectors still read back onto Gene.embedding (TCM uses them),
    though nothing writes new ones."""
    import json

    from cymatix_context.knowledge_store import KnowledgeStore
    from cymatix_context.schemas import Gene, PromoterTags

    store = KnowledgeStore(path=str(tmp_path / "g.db"))
    try:
        gene = Gene(
            gene_id="g-sema-old",
            content="the splice step compresses each candidate",
            complement="splice", codons=[], promoter=PromoterTags(domains=["splice"]),
        )
        gid = store.upsert_doc(gene)
        assert store.conn.execute(
            "SELECT embedding FROM genes WHERE gene_id=?", (gid,)
        ).fetchone()[0] is None
        vec = [0.05 * i for i in range(20)]
        store.conn.execute(
            "UPDATE genes SET embedding=? WHERE gene_id=?", (json.dumps(vec), gid)
        )
        store.conn.commit()
        got = store.get_doc(gid)
        assert got is not None and got.embedding is not None
        assert [round(x, 6) for x in got.embedding] == [round(x, 6) for x in vec]
    finally:
        store.close()


def test_removed_cover_walk_and_pki_tuning_keys_are_no_longer_config_fields():
    """#593 PR E: the COVER-walk and PKI tuning knobs are deleted outright;
    only the retired switches (cover_walk_enabled, pki_enabled) still parse
    (and warn)."""
    from dataclasses import fields as dc_fields

    from cymatix_context.config import RetrievalConfig

    gone = {"cover_walk_seed_m", "cover_walk_hops", "cover_walk_gamma",
            "cover_walk_degree_cap", "cover_walk_frontier_cap",
            "cover_walk_append_slots", "cover_walk_append_min_mass",
            "cover_walk_band_weight", "pki_weight"}
    present = gone & {f.name for f in dc_fields(RetrievalConfig)}
    assert not present, f"RetrievalConfig still has {sorted(present)}"


def test_store_has_no_cover_walk_or_pki_path(tmp_path):
    """#593 PR E: the store takes no COVER-walk or PKI knobs, and ingest
    writes no path_key_index rows."""
    import inspect

    from cymatix_context import telemetry
    from cymatix_context.knowledge_store import KnowledgeStore
    from cymatix_context.schemas import Gene, PromoterTags
    from cymatix_context.storage import indexes
    from cymatix_context.telemetry import otel

    params = inspect.signature(KnowledgeStore.__init__).parameters
    for gone in ("cover_walk_enabled", "cover_walk_seed_m", "cover_walk_band_weight",
                 "pki_weight", "pki_enabled", "pki_write"):
        assert gone not in params, gone
    assert not hasattr(indexes, "sync_path_key_index")
    for gone in ("pki_candidates_histogram", "pki_pairs_skipped_counter"):
        assert not hasattr(otel, gone), gone
        assert not hasattr(telemetry, gone), gone

    store = KnowledgeStore(path=str(tmp_path / "g.db"))
    try:
        assert not hasattr(store, "last_cover_walk_diag")
        store.upsert_doc(Gene(
            gene_id="g-pki", content="def splice(): pass",
            complement="splice", codons=[],
            promoter=PromoterTags(domains=["splice"],
                                  metadata={"path": "cymatix_context/splice.py"}),
        ))
        n = store.conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='path_key_index'"
        ).fetchone()[0]
        if n:
            assert store.conn.execute(
                "SELECT COUNT(*) FROM path_key_index").fetchone()[0] == 0
    finally:
        store.close()


def test_old_store_path_key_index_rows_are_ignored(tmp_path):
    """#593 PR E: a pre-removal store that still holds path_key_index rows
    opens and queries unchanged; the rows feed no tier."""
    from cymatix_context.knowledge_store import KnowledgeStore
    from cymatix_context.schemas import Gene, PromoterTags

    store = KnowledgeStore(path=str(tmp_path / "g.db"))
    try:
        gid = store.upsert_doc(Gene(
            gene_id="g-old-pki", content="the splice step compresses each candidate",
            complement="splice", codons=[], promoter=PromoterTags(domains=["splice"]),
        ))
        store.conn.execute(
            "CREATE TABLE IF NOT EXISTS path_key_index ("
            "path_token TEXT NOT NULL, kv_key TEXT NOT NULL, gene_id TEXT NOT NULL, "
            "PRIMARY KEY (path_token, kv_key, gene_id))"
        )
        store.conn.execute(
            "INSERT INTO path_key_index VALUES ('splice', 'splice', ?)", (gid,)
        )
        store.conn.commit()
        got = store.query_docs(domains=["splice"], entities=[], max_genes=5)
        assert [g.gene_id for g in got] == [gid]
        assert "pki" not in store.last_signal_timings
        for contrib in store.last_tier_contributions.values():
            assert "pki" not in contrib
    finally:
        store.close()


def test_every_retired_knob_is_removed():
    """#593 PR F is the last removal: no retired knob still takes effect."""
    from cymatix_context.config import _REMOVED_KNOBS, _RETIRED_KNOBS

    assert {k for k, _ in _RETIRED_KNOBS} <= _REMOVED_KNOBS


def test_store_has_no_additive_fusion_or_global_idf_splice():
    """#593 PR F: the store always fuses by RRF; the cross-shard global-IDF
    splice, which needed additive per-shard scores, is gone."""
    import inspect

    from cymatix_context import shard_router
    from cymatix_context.knowledge_store import KnowledgeStore
    from cymatix_context.scoring.blend import VALID_BLEND_MODES
    from cymatix_context.sharding import build_genome_kwargs

    assert "fusion_mode" not in inspect.signature(KnowledgeStore.__init__).parameters
    assert not hasattr(KnowledgeStore, "rescore_lexical_global_idf")
    for gone in ("_compute_global_idf_map", "_warn_global_idf_rrf_suppressed"):
        assert not hasattr(shard_router, gone), gone
    assert not hasattr(shard_router.ShardRouter, "_per_shard_fusion_mode")
    assert VALID_BLEND_MODES == ("scale_relative", "off")
    assert "fusion_mode" not in build_genome_kwargs(CymatixConfig())


def test_additive_and_legacy_configs_serve_the_defaults(tmp_path):
    """#593 PR F: an old config that pins additive fusion and the legacy blend
    loads and serves RRF with the scale_relative blend."""
    from cymatix_context.context_manager import CymatixContextManager
    from cymatix_context.config import GenomeConfig

    path = tmp_path / "cymatix.toml"
    path.write_text(
        '[retrieval]\nfusion_mode = "additive"\nblend_mode = "legacy"\n',
        encoding="utf-8",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        cfg = load_config(str(path))
    cfg.genome = GenomeConfig(path=str(tmp_path / "g.db"))
    mgr = CymatixContextManager(cfg)
    try:
        assert mgr._blend_mode == "scale_relative"
        assert mgr.genome._fusion_mode == "rrf"
    finally:
        mgr.close()


def test_unknown_fusion_mode_fails_at_load(tmp_path):
    path = _write_toml(tmp_path, "retrieval", 'fusion_mode = "bogus"')
    with pytest.raises(ValueError, match="fusion_mode"):
        load_config(str(path))


def test_warns_once_per_key_per_process(tmp_path, caplog):
    path = _write_toml(tmp_path, "ingestion", "splade_enabled = true")
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            load_config(str(path))
            load_config(str(path))
    assert len(_retired_records(caplog)) == 1


def _load_silently(path: str, caplog):
    with caplog.at_level(logging.WARNING, logger="cymatix_context.config"):
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            return load_config(path)


def test_encoder_daemon_url_in_toml_is_supported(tmp_path, caplog):
    """[encoder_daemon] url stays: it points the cross-encoder rerank seam at
    native/rerank-daemon (#602), so it is not a retired knob."""
    path = _write_toml(tmp_path, "encoder_daemon", 'url = "http://127.0.0.1:11438"')
    cfg = _load_silently(str(path), caplog)
    assert cfg.encoder_daemon.url == "http://127.0.0.1:11438"
    assert deprecated_knobs_set(cfg) == []
    assert _retired_records(caplog) == []


def test_env_encoder_url_is_supported(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CYMATIX_ENCODER_URL", "http://127.0.0.1:11438")
    cfg = _load_silently(str(tmp_path / "missing.toml"), caplog)
    assert cfg.encoder_daemon.url == "http://127.0.0.1:11438"
    assert deprecated_knobs_set(cfg) == []
    assert _retired_records(caplog) == []


def test_config_dump_lists_deprecated_knobs():
    from cymatix_context.config import RetrievalConfig
    from tests.conftest import make_client, make_cymatix_config

    cfg = make_cymatix_config(
        server=ServerConfig(upstream="http://localhost:11434", admin_token="tok"),
        retrieval=RetrievalConfig(pki_enabled=True),
    )
    with make_client(cfg) as c:
        body = c.get(
            "/admin/config-dump", headers={"Authorization": "Bearer tok"}
        ).json()
    assert body["deprecated_knobs_set"] == ["retrieval.pki_enabled"]


def test_config_dump_empty_at_defaults():
    from tests.conftest import make_client, make_cymatix_config

    cfg = make_cymatix_config(
        server=ServerConfig(upstream="http://localhost:11434", admin_token="tok"),
    )
    with make_client(cfg) as c:
        body = c.get(
            "/admin/config-dump", headers={"Authorization": "Bearer tok"}
        ).json()
    assert body["deprecated_knobs_set"] == []
