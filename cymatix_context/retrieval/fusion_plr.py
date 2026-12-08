"""Stacked PLR fuser — query-quality confidence head.

Loads the GradientBoostingClassifier trained by `scripts/pwpc/sprint3.py`
(stored as plain tree arrays since schema v2, scored by `PortableGBDT`) and
exposes a single scoring API: given the per-query tier totals + window
correlations + cos(query, top_candidate) that /context already computes, return
the log-odds that the user will re-query within 60s (bucket B) under the
current labelling discipline.

## Scope — read before wiring

STATISTICAL_FUSION.md §C3 describes a **per-(query, document) stacked fuser** that
replaces the additive document ranker. The CWoLa logger shipped since Sprint 1 has
been query-level, not per-document: `cwola_log.tier_features` holds the *sum* of
tier contributions across all documents in the retrieval (see
`server.py::log_query` call site near line 900). The trained artifact is
therefore a **query-quality head**, not a ranker — every candidate in a given
query has the same feature vector, so the classifier can't order them.

Option B (per-(q,g) refactor): change `cwola.log_query()` to emit one row per
top-K candidate with per-document tier scores, reset the ~2K-row label corpus,
re-accumulate. Not rejected — may be necessary if the additive `lex_anchor +291`
problem needs the spec's original per-document fuser. For now we ship A and treat
B as a considered follow-up.

## How to use

Config: `[plr] enabled = true`, `model_path = "training/models/stacked_plr.joblib"`.

The /context packet path calls `StackedPLRFuser.query_confidence()` with the
same aggregates already computed for CWoLa logging, attaches the log-odds to
the response as `plr_confidence`, and leaves document ranking untouched.
"""

from __future__ import annotations

import hashlib
import logging
import math
from pathlib import Path
from typing import Any, Optional

import joblib
import numpy as np

log = logging.getLogger("cymatix.fusion_plr")

# Must match `scripts/pwpc/sprint3.py::MODEL_SCHEMA_VERSION`. Bumping the
# trainer schema rejects older artifacts at load time instead of silently
# scoring against the wrong feature layout.
#
# v1 pickled the fitted sklearn GradientBoostingClassifier itself, which ties
# the artifact to the scikit-learn release that wrote it (the shipped v1 file,
# written under 1.8.0, raised `No module named '_loss'` on 1.9.0). v2 stores
# the fitted trees as plain Python lists/floats under "model" (see
# `gbdt_to_portable`) and scores them with `PortableGBDT` here, so loading
# needs neither scikit-learn nor any pickled class.
EXPECTED_SCHEMA_VERSION = 2

PORTABLE_MODEL_KIND = "sklearn_gbdt_binary_logloss"

# Keep in sync with the trainer. Tier keys first (9), then any window
# correlation keys the artifact provides, then cos_q_c as the last column.
TIER_KEYS = [
    "fts5", "splade", "sema_boost", "lex_anchor",
    "tag_exact", "tag_prefix", "pki", "harmonic", "sr",
]


class PLRLoadError(RuntimeError):
    """Raised when a model artifact cannot be loaded or trusted."""


def gbdt_to_portable(clf: Any) -> dict:
    """Convert a fitted binary sklearn GradientBoostingClassifier to plain data.

    The result holds only builtin types (str/int/float/list), so pickling it
    references no scikit-learn or numpy class. `PortableGBDT` reproduces the
    classifier's `predict_proba` from it. Needs scikit-learn only here, at
    export time.
    """
    if getattr(clf, "_loss", None) is None or type(clf._loss).__name__ != "HalfBinomialLoss":
        raise ValueError("only binary log_loss GradientBoostingClassifier is supported")
    if list(clf.classes_) != [0, 1]:
        raise ValueError(f"expected classes [0, 1], got {list(clf.classes_)}")
    n_features = int(clf.n_features_in_)
    # The init estimator's raw score is constant over X; take it from sklearn
    # so the prior-to-logit conversion is exactly the one predict_proba uses.
    init_raw = float(clf._raw_predict_init(np.zeros((1, n_features)))[0, 0])
    trees = []
    for est in clf.estimators_[:, 0]:
        t = est.tree_
        trees.append({
            "left": [int(v) for v in t.children_left],
            "right": [int(v) for v in t.children_right],
            "feature": [int(v) for v in t.feature],
            "threshold": [float(v) for v in t.threshold],
            "value": [float(v) for v in t.value[:, 0, 0]],
        })
    return {
        "kind": PORTABLE_MODEL_KIND,
        "n_features": n_features,
        "init_raw": init_raw,
        "learning_rate": float(clf.learning_rate),
        "trees": trees,
    }


class PortableGBDT:
    """Scores a `gbdt_to_portable` dict the way sklearn's predict_proba does.

    Matches sklearn's arithmetic: X is cast to float32 before the
    `x <= threshold` split test (sklearn trees predict on float32), stage
    values accumulate in tree order as `raw += learning_rate * leaf_value`
    starting from `init_raw`, and non-finite input raises ValueError as
    GradientBoostingClassifier's input validation does.
    """

    __slots__ = ("n_features", "_init_raw", "_lr", "_trees")

    def __init__(self, model: dict) -> None:
        if not isinstance(model, dict) or model.get("kind") != PORTABLE_MODEL_KIND:
            raise PLRLoadError(
                f"model kind {model.get('kind') if isinstance(model, dict) else None!r} "
                f"is not {PORTABLE_MODEL_KIND!r}"
            )
        try:
            self.n_features = int(model["n_features"])
            self._init_raw = float(model["init_raw"])
            self._lr = float(model["learning_rate"])
            trees = []
            for t in model["trees"]:
                arrs = (
                    np.asarray(t["left"], dtype=np.int64),
                    np.asarray(t["right"], dtype=np.int64),
                    np.asarray(t["feature"], dtype=np.int64),
                    np.asarray(t["threshold"], dtype=np.float64),
                    np.asarray(t["value"], dtype=np.float64),
                )
                n = len(arrs[0])
                if n == 0 or any(len(a) != n for a in arrs):
                    raise ValueError("tree arrays empty or of unequal length")
                internal = arrs[0] >= 0
                if np.any(arrs[2][internal] >= self.n_features) or np.any(arrs[2][internal] < 0):
                    raise ValueError("split feature index out of range")
                if np.any(arrs[0][internal] >= n) or np.any(arrs[1][internal] >= n):
                    raise ValueError("child index out of range")
                trees.append(arrs)
        except (KeyError, TypeError, ValueError) as exc:
            raise PLRLoadError(f"malformed portable model: {exc}") from exc
        if not trees:
            raise PLRLoadError("portable model has no trees")
        self._trees = tuple(trees)

    def _leaf_value(self, tree: tuple, x32: np.ndarray) -> float:
        left, right, feature, threshold, value = tree
        node = 0
        while left[node] >= 0:
            if float(x32[feature[node]]) <= threshold[node]:
                node = left[node]
            else:
                node = right[node]
        return float(value[node])

    def decision_function(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=np.float64)
        if X.ndim != 2 or X.shape[1] != self.n_features:
            raise ValueError(f"expected shape (n, {self.n_features}), got {X.shape}")
        X32 = X.astype(np.float32)
        if not np.all(np.isfinite(X32)):
            raise ValueError("Input X contains NaN or infinity")
        out = np.empty(X.shape[0], dtype=np.float64)
        for i in range(X.shape[0]):
            raw = self._init_raw
            for tree in self._trees:
                raw += self._lr * self._leaf_value(tree, X32[i])
            out[i] = raw
        return out

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        raw = self.decision_function(X)
        with np.errstate(over="ignore"):
            p1 = 1.0 / (1.0 + np.exp(-raw))
        return np.column_stack([1.0 - p1, p1])


class StackedPLRFuser:
    """Wraps the trained classifier + feature-layout contract.

    The fuser is immutable after construction: the feature-name list, schema
    version, and classifier are frozen at load time. The scoring path only
    reads them.
    """

    __slots__ = ("_clf", "_feat_names", "_feat_index", "_meta")

    def __init__(
        self,
        classifier: Any,
        feat_names: list[str],
        meta: Optional[dict] = None,
    ) -> None:
        if not feat_names:
            raise PLRLoadError("feat_names empty — refusing to construct fuser")
        self._clf = classifier
        self._feat_names = list(feat_names)
        self._feat_index = {name: i for i, name in enumerate(feat_names)}
        self._meta = dict(meta or {})

    # ── Construction ──────────────────────────────────────────────────

    @classmethod
    def load(cls, path: str | Path, expected_sha256: Optional[str] = None) -> "StackedPLRFuser":
        """Load from a joblib artifact produced by `scripts/pwpc/sprint3.py`.

        If `expected_sha256` is given (or a sidecar .sha256 file exists next to
        the artifact), verify it matches before loading.

        Raises `PLRLoadError` when the artifact is missing, malformed,
        schema-mismatched, or hash-mismatched. The caller is expected to
        catch this and leave `plr_confidence` off the packet.
        """
        p = Path(path)
        if not p.is_file():
            raise PLRLoadError(f"model artifact not found: {p}")

        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        sidecar = p.with_suffix(p.suffix + ".sha256")
        if expected_sha256 is None and sidecar.is_file():
            # Accept the first token of the sidecar (standard sha256sum layout).
            expected_sha256 = sidecar.read_text(encoding="utf-8").strip().split()[0]
        if expected_sha256 and expected_sha256 != digest:
            raise PLRLoadError(
                f"sha256 mismatch for {p.name}: expected {expected_sha256}, "
                f"got {digest}"
            )

        try:
            # First-party trust: the bytes were just checked against the
            # sidecar / [plr] expected_sha256 pin, and a v2 payload holds
            # builtin types only (no class is pickled).
            payload = joblib.load(p)
        except Exception as exc:
            raise PLRLoadError(f"joblib.load failed for {p}: {exc}") from exc

        if not isinstance(payload, dict):
            raise PLRLoadError(f"artifact {p} is not a dict payload")
        schema = payload.get("schema_version")
        if schema != EXPECTED_SCHEMA_VERSION:
            raise PLRLoadError(
                f"schema_version mismatch: artifact={schema}, expected={EXPECTED_SCHEMA_VERSION}"
            )
        model = payload.get("model")
        feat_names = payload.get("feat_names")
        if model is None or not feat_names:
            raise PLRLoadError(f"artifact {p} missing model or feat_names")
        clf = PortableGBDT(model)
        if clf.n_features != len(feat_names):
            raise PLRLoadError(
                f"artifact {p}: model has {clf.n_features} features, "
                f"feat_names has {len(feat_names)}"
            )
        meta = {
            k: payload.get(k) for k in (
                "label_set", "cos_threshold", "auc_mean", "auc_std",
                "n_A", "n_B", "source_export", "trained_at",
            )
        }
        log.info(
            "StackedPLRFuser loaded from %s — label_set=%s AUC=%.3f±%.3f "
            "(n_A=%s n_B=%s, trained_at=%s)",
            p, meta["label_set"], meta.get("auc_mean") or 0.0,
            meta.get("auc_std") or 0.0, meta["n_A"], meta["n_B"], meta["trained_at"],
        )
        return cls(clf, feat_names, meta=meta)

    # ── Properties ────────────────────────────────────────────────────

    @property
    def meta(self) -> dict:
        """Read-only copy of the artifact's metadata block."""
        return dict(self._meta)

    @property
    def feat_names(self) -> list[str]:
        return list(self._feat_names)

    # ── Scoring ───────────────────────────────────────────────────────

    def _assemble_vector(
        self,
        tier_totals: dict[str, float] | None,
        window_features: dict[str, float] | None,
        cos_qc: Optional[float],
    ) -> np.ndarray:
        """Build a single feature vector matching the artifact's layout.

        Missing features fill to 0 — matches training where tiers that didn't
        fire were left at 0, and the aggregate over documents sums to 0 when no
        document contributed a score for that tier.
        """
        x = np.zeros(len(self._feat_names), dtype=float)
        tt = tier_totals or {}
        wf = window_features or {}
        for k, v in tt.items():
            idx = self._feat_index.get(k)
            if idx is not None and v is not None:
                try:
                    x[idx] = float(v)
                except (TypeError, ValueError):
                    pass
        for k, v in wf.items():
            idx = self._feat_index.get(k)
            if idx is not None and v is not None:
                try:
                    x[idx] = float(v)
                except (TypeError, ValueError):
                    pass
        cos_idx = self._feat_index.get("cos_q_c")
        if cos_idx is not None and cos_qc is not None:
            try:
                x[cos_idx] = float(cos_qc)
            except (TypeError, ValueError):
                pass
        return x.reshape(1, -1)

    def query_confidence(
        self,
        tier_totals: dict[str, float] | None,
        window_features: dict[str, float] | None = None,
        cos_qc: Optional[float] = None,
    ) -> dict[str, float]:
        """Score one query. Returns {'logit', 'prob_B', 'score_A'}.

        - `prob_B` — P(bucket=B | features) — predicted re-query probability
          under the trained artifact's labelling discipline (cos threshold +
          60s window). Clipped away from {0, 1} so the logit stays finite.
        - `logit` — log(prob_B / (1 - prob_B)) — the scale-free fused
          statistic from STATISTICAL_FUSION.md §C3. Higher = more likely to
          trigger a re-query = lower confidence in the current retrieval.
        - `score_A` — 1 - prob_B. Packet-friendly confidence (higher = better).
        """
        x = self._assemble_vector(tier_totals, window_features, cos_qc)
        try:
            p = float(self._clf.predict_proba(x)[0, 1])
        except Exception:
            log.warning("PLR predict_proba failed", exc_info=True)
            # Neutral: 0.5 → logit 0. Caller can detect via score_A == 0.5.
            return {"prob_B": 0.5, "logit": 0.0, "score_A": 0.5}
        p_clipped = max(min(p, 1.0 - 1e-3), 1e-3)
        return {
            "prob_B": p,
            "logit": math.log(p_clipped / (1.0 - p_clipped)),
            "score_A": 1.0 - p,
        }


# ──────────────────────────────────────────────────────────────────────
# Module-level singleton (lazy-loaded from config)
# ──────────────────────────────────────────────────────────────────────

_fuser: Optional[StackedPLRFuser] = None
_load_attempted: bool = False
_load_error: Optional[str] = None


def get_fuser(
    model_path: str | Path,
    *,
    expected_sha256: Optional[str] = None,
    force_reload: bool = False,
) -> Optional[StackedPLRFuser]:
    """Return the process-wide PLR fuser, loading on first call.

    Returns None when loading fails — callers treat that as "PLR unavailable"
    and skip attaching `plr_confidence`. The failure is cached in
    `_load_error` so we don't thrash the disk on every request.

    `expected_sha256` threads `[plr] expected_sha256` through to
    `StackedPLRFuser.load` (#219 slice 5 — the knob was parsed but never
    passed, so operator-level hash pinning silently did nothing). Empty or
    None falls back to the sidecar `.sha256` path, byte-identical to the
    pre-wiring behavior at the shipped default "".
    """
    global _fuser, _load_attempted, _load_error
    if force_reload:
        _fuser = None
        _load_attempted = False
        _load_error = None
    if _load_attempted:
        return _fuser
    _load_attempted = True
    try:
        _fuser = StackedPLRFuser.load(model_path, expected_sha256=expected_sha256 or None)
        _load_error = None
    except PLRLoadError as exc:
        _load_error = str(exc)
        log.warning("PLR fuser unavailable: %s", exc)
        _fuser = None
    return _fuser


def last_load_error() -> Optional[str]:
    """Diagnostic for /health and tests."""
    return _load_error
