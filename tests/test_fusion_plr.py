"""Tests for the Stacked PLR query-confidence head.

These tests exercise StackedPLRFuser's load/score contracts without touching
the real trained artifact — they synthesize a tiny GradientBoostingClassifier
on the fly so CI doesn't depend on the 2026-04-15 export's training run.
"""

import hashlib
import json
from pathlib import Path

import pytest

pytest.importorskip("numpy", reason="fusion_plr stacked head needs numpy")
pytest.importorskip("sklearn", reason="fusion_plr stacked head needs scikit-learn")
pytest.importorskip("joblib", reason="fusion_plr stacked head needs joblib")

import joblib  # noqa: E402
import numpy as np  # noqa: E402
from sklearn.ensemble import GradientBoostingClassifier  # noqa: E402

from cymatix_context.retrieval import fusion_plr
from cymatix_context.retrieval.fusion_plr import (
    EXPECTED_SCHEMA_VERSION,
    PLRLoadError,
    StackedPLRFuser,
)


# ──────────────────────────────────────────────────────────────────────
# Fixtures
# ──────────────────────────────────────────────────────────────────────

FEAT_NAMES = [
    "fts5", "splade", "sema_boost", "lex_anchor",
    "tag_exact", "tag_prefix", "pki", "harmonic", "sr",
    "fts5__splade", "splade__sema_boost",  # pretend window correlations
    "cos_q_c",
]


def _toy_classifier(seed: int = 0) -> GradientBoostingClassifier:
    """Fit a shallow classifier on a separable 2D toy — we only need
    `predict_proba` to return sensible values."""
    rng = np.random.default_rng(seed)
    n = 50
    X_zero = rng.normal(loc=0.0, scale=0.5, size=(n, len(FEAT_NAMES)))
    X_one = rng.normal(loc=1.5, scale=0.5, size=(n, len(FEAT_NAMES)))
    X = np.vstack([X_zero, X_one])
    y = np.array([0] * n + [1] * n)
    clf = GradientBoostingClassifier(
        max_depth=2, n_estimators=20, random_state=seed,
    )
    clf.fit(X, y)
    return clf


@pytest.fixture
def trained_artifact(tmp_path: Path) -> Path:
    clf = _toy_classifier()
    payload = {
        "schema_version": EXPECTED_SCHEMA_VERSION,
        "feat_names": list(FEAT_NAMES),
        "model": fusion_plr.gbdt_to_portable(clf),
        "label_set": "test",
        "cos_threshold": 0.7,
        "auc_mean": 0.99,
        "auc_std": 0.01,
        "n_A": 50,
        "n_B": 50,
        "source_export": "synthetic.json",
        "trained_at": "2026-04-21T00:00:00+00:00",
    }
    out = tmp_path / "plr.joblib"
    joblib.dump(payload, out)
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    (out.with_suffix(out.suffix + ".sha256")).write_text(
        f"{digest}  {out.name}\n", encoding="utf-8",
    )
    return out


@pytest.fixture(autouse=True)
def _reset_singleton():
    """Isolate the module-level fuser between tests."""
    fusion_plr._fuser = None
    fusion_plr._load_attempted = False
    fusion_plr._load_error = None
    yield
    fusion_plr._fuser = None
    fusion_plr._load_attempted = False
    fusion_plr._load_error = None


# ──────────────────────────────────────────────────────────────────────
# Load
# ──────────────────────────────────────────────────────────────────────

def test_load_succeeds_on_valid_artifact(trained_artifact: Path):
    fuser = StackedPLRFuser.load(trained_artifact)
    assert fuser.feat_names == FEAT_NAMES
    assert fuser.meta["label_set"] == "test"
    assert fuser.meta["n_A"] == 50


def test_load_raises_when_file_missing(tmp_path: Path):
    with pytest.raises(PLRLoadError, match="not found"):
        StackedPLRFuser.load(tmp_path / "nope.joblib")


def test_load_raises_on_schema_mismatch(tmp_path: Path):
    """Bump the payload's schema_version so load should reject."""
    clf = _toy_classifier()
    path = tmp_path / "plr.joblib"
    joblib.dump({
        "schema_version": EXPECTED_SCHEMA_VERSION + 999,
        "feat_names": list(FEAT_NAMES),
        "model": fusion_plr.gbdt_to_portable(clf),
    }, path)
    with pytest.raises(PLRLoadError, match="schema_version mismatch"):
        StackedPLRFuser.load(path)


def test_load_rejects_v1_pickled_estimator(tmp_path: Path):
    """A v1 payload (sklearn estimator pickled under "classifier") is refused
    by the schema check rather than scored."""
    path = tmp_path / "plr.joblib"
    joblib.dump({
        "schema_version": 1,
        "feat_names": list(FEAT_NAMES),
        "classifier": _toy_classifier(),
    }, path)
    with pytest.raises(PLRLoadError, match="schema_version mismatch"):
        StackedPLRFuser.load(path)


def test_load_rejects_feature_count_mismatch(tmp_path: Path):
    path = tmp_path / "plr.joblib"
    joblib.dump({
        "schema_version": EXPECTED_SCHEMA_VERSION,
        "feat_names": list(FEAT_NAMES[:-1]),
        "model": fusion_plr.gbdt_to_portable(_toy_classifier()),
    }, path)
    with pytest.raises(PLRLoadError, match="features"):
        StackedPLRFuser.load(path)


def test_load_rejects_malformed_model(tmp_path: Path):
    model = fusion_plr.gbdt_to_portable(_toy_classifier())
    model["trees"][0]["feature"][0] = 10_000  # split on a nonexistent column
    path = tmp_path / "plr.joblib"
    joblib.dump({
        "schema_version": EXPECTED_SCHEMA_VERSION,
        "feat_names": list(FEAT_NAMES),
        "model": model,
    }, path)
    with pytest.raises(PLRLoadError, match="malformed portable model"):
        StackedPLRFuser.load(path)


def test_portable_model_matches_sklearn_predict_proba():
    """gbdt_to_portable + PortableGBDT reproduce the installed sklearn's raw
    score exactly and its predict_proba to within float rounding, and reject
    non-finite input as sklearn does (which query_confidence turns into the
    neutral 0.5).

    The raw score is bit-exact. The probability goes through exp(), whose last
    bit differs between scipy's expit and numpy/libm on some platforms (CI
    Linux showed 1.4e-17 on 4 of 600 values), so it is compared at rtol 1e-14.
    """
    clf = _toy_classifier()
    port = fusion_plr.PortableGBDT(fusion_plr.gbdt_to_portable(clf))
    rng = np.random.default_rng(1)
    X = rng.normal(loc=0.75, scale=1.0, size=(300, len(FEAT_NAMES)))
    np.testing.assert_array_equal(port.decision_function(X), clf.decision_function(X))
    np.testing.assert_allclose(
        port.predict_proba(X), clf.predict_proba(X), rtol=1e-14, atol=0,
    )

    X[0, 3] = np.nan
    with pytest.raises(ValueError):
        clf.predict_proba(X[:1])
    with pytest.raises(ValueError):
        port.predict_proba(X[:1])
    fuser = StackedPLRFuser(port, FEAT_NAMES)
    out = fuser.query_confidence({"fts5": float("nan")})
    assert out == {"prob_B": 0.5, "logit": 0.0, "score_A": 0.5}


def test_load_raises_on_sha256_mismatch(trained_artifact: Path):
    # Corrupt the sidecar so load refuses
    (trained_artifact.with_suffix(trained_artifact.suffix + ".sha256")).write_text(
        "0000000000000000000000000000000000000000000000000000000000000000  x\n",
        encoding="utf-8",
    )
    with pytest.raises(PLRLoadError, match="sha256 mismatch"):
        StackedPLRFuser.load(trained_artifact)


def test_load_accepts_explicit_sha256(trained_artifact: Path):
    digest = hashlib.sha256(trained_artifact.read_bytes()).hexdigest()
    fuser = StackedPLRFuser.load(trained_artifact, expected_sha256=digest)
    assert fuser is not None


def test_load_raises_on_bad_payload_shape(tmp_path: Path):
    path = tmp_path / "plr.joblib"
    joblib.dump("not a dict", path)
    with pytest.raises(PLRLoadError, match="not a dict"):
        StackedPLRFuser.load(path)


# ──────────────────────────────────────────────────────────────────────
# Scoring
# ──────────────────────────────────────────────────────────────────────

def test_query_confidence_returns_expected_keys(trained_artifact: Path):
    fuser = StackedPLRFuser.load(trained_artifact)
    out = fuser.query_confidence(
        tier_totals={"fts5": 1.0, "splade": 0.5},
        window_features={"fts5__splade": 0.3},
        cos_qc=0.6,
    )
    assert set(out.keys()) == {"prob_B", "logit", "score_A"}
    assert 0.0 < out["prob_B"] < 1.0
    assert out["score_A"] == pytest.approx(1.0 - out["prob_B"])


def test_query_confidence_logit_matches_prob(trained_artifact: Path):
    """Clipped logit should be log(p/(1-p)) for the clipped prob."""
    import math

    fuser = StackedPLRFuser.load(trained_artifact)
    out = fuser.query_confidence(
        tier_totals={"fts5": 2.0, "splade": 2.0, "lex_anchor": 2.0},
        cos_qc=0.9,
    )
    p = out["prob_B"]
    p_clip = max(min(p, 1 - 1e-3), 1e-3)
    assert out["logit"] == pytest.approx(math.log(p_clip / (1 - p_clip)))


def test_query_confidence_tolerates_missing_features(trained_artifact: Path):
    """Unknown feature keys must not blow up the assembler."""
    fuser = StackedPLRFuser.load(trained_artifact)
    out = fuser.query_confidence(
        tier_totals={"fts5": 1.0, "made_up_tier": 42.0},
        window_features={"unknown__pair": 0.5},
        cos_qc=None,
    )
    assert 0.0 < out["prob_B"] < 1.0


def test_query_confidence_none_inputs_yield_zero_vector(trained_artifact: Path):
    """All-None inputs should still score (zero-vector, not crash)."""
    fuser = StackedPLRFuser.load(trained_artifact)
    out = fuser.query_confidence(None, None, None)
    assert 0.0 <= out["prob_B"] <= 1.0


def test_query_confidence_distinguishes_cold_from_hot(trained_artifact: Path):
    """Toy classifier was trained with B clustered at loc=1.5 — a vector
    with big tier_totals should score higher prob_B than all zeros."""
    fuser = StackedPLRFuser.load(trained_artifact)
    cold = fuser.query_confidence(
        tier_totals={k: 0.0 for k in FEAT_NAMES[:9]},
        window_features={k: 0.0 for k in FEAT_NAMES[9:11]},
        cos_qc=0.0,
    )
    hot = fuser.query_confidence(
        tier_totals={k: 2.0 for k in FEAT_NAMES[:9]},
        window_features={k: 2.0 for k in FEAT_NAMES[9:11]},
        cos_qc=2.0,
    )
    assert hot["prob_B"] > cold["prob_B"]


# ──────────────────────────────────────────────────────────────────────
# Module-level singleton
# ──────────────────────────────────────────────────────────────────────

def test_get_fuser_caches_result(trained_artifact: Path):
    first = fusion_plr.get_fuser(trained_artifact)
    second = fusion_plr.get_fuser(trained_artifact)
    assert first is second


def test_get_fuser_returns_none_on_missing_file(tmp_path: Path):
    assert fusion_plr.get_fuser(tmp_path / "missing.joblib") is None
    # Repeat call must also return None, and must not re-attempt load
    assert fusion_plr.get_fuser(tmp_path / "missing.joblib") is None
    assert fusion_plr.last_load_error() is not None
    assert "not found" in fusion_plr.last_load_error()


def test_get_fuser_force_reload_clears_error(tmp_path: Path, trained_artifact: Path):
    # First call misses; second (force_reload) succeeds on a real path.
    assert fusion_plr.get_fuser(tmp_path / "missing.joblib") is None
    assert fusion_plr.last_load_error() is not None
    fuser = fusion_plr.get_fuser(trained_artifact, force_reload=True)
    assert fuser is not None
    assert fusion_plr.last_load_error() is None


# ──────────────────────────────────────────────────────────────────────
# [plr] expected_sha256 wiring (#219 slice 5)
# ──────────────────────────────────────────────────────────────────────

def test_get_fuser_rejects_mismatched_expected_sha256(trained_artifact: Path):
    """A configured pin that doesn't match the artifact must refuse to load,
    even when a VALID sidecar .sha256 sits next to the artifact (the explicit
    pin outranks the sidecar) — this is the operator-level guarantee that
    was silently unenforced before the #219 slice-5 wiring."""
    bad = "0" * 64
    assert fusion_plr.get_fuser(trained_artifact, expected_sha256=bad) is None
    assert fusion_plr.last_load_error() is not None
    assert "sha256 mismatch" in fusion_plr.last_load_error()


def test_get_fuser_accepts_matching_expected_sha256(trained_artifact: Path):
    digest = hashlib.sha256(trained_artifact.read_bytes()).hexdigest()
    fuser = fusion_plr.get_fuser(trained_artifact, expected_sha256=digest)
    assert fuser is not None
    assert fusion_plr.last_load_error() is None


def test_get_fuser_empty_sha256_keeps_sidecar_path(trained_artifact: Path):
    """The shipped default `expected_sha256 = ""` must stay byte-identical to
    the pre-wiring behavior: empty means "trust the sidecar", so a corrupted
    sidecar still rejects the load (i.e. "" is normalized to None rather than
    disabling verification)."""
    # Baseline: "" with a valid sidecar loads fine.
    assert fusion_plr.get_fuser(trained_artifact, expected_sha256="") is not None

    # Corrupt the sidecar: "" must still consult it and refuse.
    (trained_artifact.with_suffix(trained_artifact.suffix + ".sha256")).write_text(
        "1111111111111111111111111111111111111111111111111111111111111111  x\n",
        encoding="utf-8",
    )
    assert (
        fusion_plr.get_fuser(trained_artifact, expected_sha256="", force_reload=True)
        is None
    )
    assert "sha256 mismatch" in fusion_plr.last_load_error()


def test_compute_plr_confidence_threads_config_pin(trained_artifact: Path, monkeypatch):
    """The server helper must pass [plr] expected_sha256 into get_fuser —
    the production call site that #219 slice 5 wired. A mismatched pin means
    no fuser, so the helper returns None (packet ships without
    plr_confidence)."""
    from cymatix_context.config import CymatixConfig
    from cymatix_context.server import helpers as server_helpers

    cfg = CymatixConfig()
    cfg.plr.model_path = str(trained_artifact)
    cfg.plr.expected_sha256 = "f" * 64  # deliberately wrong

    seen: dict = {}
    real_get_fuser = fusion_plr.get_fuser

    def spy(model_path, *, expected_sha256=None, force_reload=False):
        seen["expected_sha256"] = expected_sha256
        return real_get_fuser(
            model_path, expected_sha256=expected_sha256, force_reload=force_reload
        )

    monkeypatch.setattr(fusion_plr, "get_fuser", spy)

    class _StubManager:  # minimal surface _compute_plr_confidence touches
        genome = type("G", (), {"last_tier_contributions": {}})()

    out = server_helpers._compute_plr_confidence(_StubManager(), cfg, "q")
    assert seen["expected_sha256"] == "f" * 64
    assert out is None
    assert "sha256 mismatch" in fusion_plr.last_load_error()
