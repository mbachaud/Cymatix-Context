"""#219 slice 2 — lazy encoder loading (council Option-A rider).

A serving process at 829K genes measured 20.3 GB RSS because the encoder
stack loaded eagerly at manager init; every process (tray backend, bench
server, build workers) paid the full stack whether or not the workload
touched it — the #176/#191 3-CUDA-context incident class. This suite
verifies the fix WITHOUT any real models: constructors are monkeypatched
with counting (or raising) fakes.

Covered:
- CymatixContextManager init constructs NO encoder (spacy / deberta
  untouched; SEMA, SPLADE and BGE-M3 were removed in #593);
- first use constructs exactly once; later uses reuse the instance;
- [hardware] lazy_encoders = false restores eager construction at init;
- GET /admin/components reports loaded-ness without forcing a load;
- DeBERTa factory failure falls back to the disabled ribosome (the old
  eager except-branch end state).
"""

from __future__ import annotations

import sys
import types

import pytest

from cymatix_context.config import (
    GenomeConfig,
    Hardware,
    CymatixConfig,
    RibosomeConfig,
    ServerConfig,
    load_config,
)
from cymatix_context.context_manager import CymatixContextManager, LazyRibosome

from tests.conftest import make_cymatix_config


# ── test isolation: pristine view of the process-lifetime singletons ──
#
# The encoder cache these tests assert on (spaCy in ``tagger._nlp``) is a
# DELIBERATE
# process-lifetime singletons — first use loads them once and every later
# caller in the process reuses them. That is correct production behaviour
# and must NOT change.
#
# But it makes these init-state tests order-dependent: any earlier test in
# the full suite that exercises the real encoders (e.g.
# ``tests/test_build_fixture_matrix.py::TestParallel`` tags real files and
# drains genes) leaves those module globals populated, so
# ``test_manager_init_constructs_no_encoders`` /
# ``test_admin_components_reports_unloaded_without_loading`` then observe a
# loaded encoder and fail — while passing in isolation.
#
# This autouse fixture snapshots-and-nulls those globals via monkeypatch so
# every test in this file starts from a pristine (unloaded) view, and
# monkeypatch auto-restores the originals on teardown so a real polluter's
# singletons — and real users' process-lifetime caching — are untouched.
# None of the tests here load the real models (they inject counting/raising
# fakes), so the unloaded baseline is exactly what they already assume.
@pytest.fixture(autouse=True)
def _pristine_encoder_singletons(monkeypatch):
    import cymatix_context.tagger as tagger_mod

    monkeypatch.setattr(tagger_mod, "_nlp", None, raising=False)


# ── fakes ────────────────────────────────────────────────────────────


@pytest.fixture
def fake_deberta(monkeypatch):
    """Inject a fake deberta_backend module (real one imports torch)."""

    mod = types.ModuleType("cymatix_context.backends.deberta_backend")

    class FakeDeBERTaRibosome:
        constructions = 0

        def __init__(self, **kwargs):
            type(self).constructions += 1
            self.kwargs = kwargs

        def re_rank(self, query, candidates, k: int = 5):
            return list(candidates)[:k]

        def classify_relations(self, candidates):
            return {}

    mod.DeBERTaRibosome = FakeDeBERTaRibosome
    monkeypatch.setitem(
        sys.modules, "cymatix_context.backends.deberta_backend", mod
    )
    return FakeDeBERTaRibosome


def _config(tmp_path, **hardware_kwargs) -> CymatixConfig:
    # Shares conftest's CymatixConfig shape (genome/server sections); this
    # file's own genome path (a real tmp file, not ":memory:") and the
    # [hardware] override are passed explicitly since the lazy-encoder
    # suite needs per-test hardware knobs make_cymatix_config doesn't cover.
    return make_cymatix_config(
        genome=GenomeConfig(path=str(tmp_path / "genome.db"), cold_start_threshold=5),
        server=ServerConfig(upstream="http://localhost:11434"),
        hardware=Hardware(**hardware_kwargs),
    )


def _deberta_config(tmp_path, lazy: bool = True) -> CymatixConfig:
    return make_cymatix_config(
        genome=GenomeConfig(path=str(tmp_path / "genome.db"), cold_start_threshold=5),
        server=ServerConfig(upstream="http://localhost:11434"),
        ribosome=RibosomeConfig(
            enabled=True, backend="deberta", model="mock", warmup=False, timeout=2,
        ),
        hardware=Hardware(lazy_encoders=lazy),
    )


# ── init must not construct anything ─────────────────────────────────


def test_manager_init_constructs_no_encoders(tmp_path, monkeypatch):
    # spaCy: explode if anything tries to load it during init.
    fake_spacy = types.ModuleType("spacy")

    def _no_load(*args, **kwargs):
        raise AssertionError("spacy.load called during manager init")

    fake_spacy.load = _no_load
    monkeypatch.setitem(sys.modules, "spacy", fake_spacy)

    import cymatix_context.tagger as tagger_mod

    mgr = CymatixContextManager(_config(tmp_path))

    # Already-lazy components stayed unloaded.
    assert getattr(tagger_mod, "_nlp", None) is None
    # BGE-M3 and SEMA are gone (#593): no codec slot on either holder.
    for slot in ("_dense_codec", "_sema_codec"):
        assert not hasattr(mgr, slot)
        assert not hasattr(mgr.genome, slot)


# ── the [hardware] lazy_encoders knob ────────────────────────────────


def test_lazy_encoders_knob_parses_from_toml(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text("[hardware]\nlazy_encoders = false\n", encoding="utf-8")
    cfg = load_config(str(p))
    assert cfg.hardware.lazy_encoders is False
    # Default stays true (lazy).
    assert CymatixConfig().hardware.lazy_encoders is True
    p2 = tmp_path / "cymatix2.toml"
    p2.write_text("[hardware]\ndevice = \"cpu\"\n", encoding="utf-8")
    assert load_config(str(p2)).hardware.lazy_encoders is True


# ── DeBERTa ribosome ─────────────────────────────────────────────────


def test_deberta_lazy_until_first_use(tmp_path, fake_deberta):
    mgr = CymatixContextManager(_deberta_config(tmp_path))
    assert fake_deberta.constructions == 0
    assert isinstance(mgr.ribosome, LazyRibosome)
    assert mgr.ribosome.loaded is False
    assert mgr.ribosome.peek() is None
    assert mgr.ribosome.label == "deberta"

    out = mgr.ribosome.re_rank("q", [], k=3)
    assert out == []
    assert fake_deberta.constructions == 1
    assert mgr.ribosome.loaded is True

    mgr.ribosome.re_rank("q2", [], k=3)
    assert mgr.ribosome.classify_relations([]) == {}
    assert fake_deberta.constructions == 1
    # Exact construction args preserved from config.
    built = mgr.ribosome.peek()
    assert built.kwargs["rerank_model_path"] == "training/models/rerank"
    assert built.kwargs["splice_threshold"] == 0.5


def test_deberta_eager_when_knob_off(tmp_path, fake_deberta):
    mgr = CymatixContextManager(_deberta_config(tmp_path, lazy=False))
    assert fake_deberta.constructions == 1
    assert type(mgr.ribosome).__name__ == "FakeDeBERTaRibosome"


def test_deberta_load_failure_falls_back_to_disabled(tmp_path, monkeypatch):
    mod = types.ModuleType("cymatix_context.backends.deberta_backend")

    class _Boom:
        def __init__(self, **kwargs):
            raise RuntimeError("no models on disk")

    mod.DeBERTaRibosome = _Boom
    monkeypatch.setitem(
        sys.modules, "cymatix_context.backends.deberta_backend", mod
    )
    mgr = CymatixContextManager(_deberta_config(tmp_path))
    rib = mgr.ribosome
    assert rib.loaded is False
    # First use: factory raises -> permanent fallback to disabled ribosome.
    assert getattr(rib.backend, "is_disabled_backend", False) is True
    assert rib.loaded is True  # fallback is resident now
    # hasattr probe used by Step 3.5 sees no classify_relations on fallback.
    assert not hasattr(rib, "classify_relations")


def test_lazy_ribosome_private_lookup_never_loads(tmp_path, fake_deberta):
    mgr = CymatixContextManager(_deberta_config(tmp_path))
    rib = mgr.ribosome
    # Introspection on private/dunder names must not materialize models.
    assert not hasattr(rib, "_nli")
    assert not hasattr(rib, "__wrapped__")
    assert fake_deberta.constructions == 0
    assert rib.loaded is False


# ── /admin/components reports without forcing loads ──────────────────


def test_admin_components_reports_unloaded_without_loading(tmp_path):
    from fastapi.testclient import TestClient

    from cymatix_context.server import create_app

    app = create_app(_config(tmp_path))
    client = TestClient(app)

    resp = client.get("/admin/components")
    assert resp.status_code == 200
    data = resp.json()
    by_name = {c["name"]: c for c in data["components"]}

    # SEMA was removed (#593): no component row for it.
    assert "sema" not in by_name

    # cpu_tagger configured (default backend "cpu") but spaCy not resident.
    if "cpu_tagger" in by_name:
        assert by_name["cpu_tagger"]["loaded"] is False
        assert by_name["cpu_tagger"]["status"] == "idle (not loaded)"

    # Default ribosome is disabled -> omitted, exactly as before.
    assert "ribosome" not in by_name


def test_admin_components_lazy_deberta_listed_unloaded(tmp_path, fake_deberta):
    from fastapi.testclient import TestClient

    from cymatix_context.server import create_app

    app = create_app(_deberta_config(tmp_path))
    client = TestClient(app)
    resp = client.get("/admin/components")
    assert resp.status_code == 200
    by_name = {c["name"]: c for c in resp.json()["components"]}
    # Configured-but-unloaded deberta ribosome is listed (it is neither
    # paused nor disabled) and reports its unloaded state.
    assert "ribosome" in by_name
    assert by_name["ribosome"]["loaded"] is False
    assert by_name["ribosome"]["status"] == "idle (not loaded)"
    assert by_name["ribosome"]["backend"] == "deberta"
    # And the panel did not force the DeBERTa load.
    assert fake_deberta.constructions == 0
