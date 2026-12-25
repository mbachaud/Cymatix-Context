"""KnowBlock confidence calibration — pure-function logistic.

Spec: docs/specs/2026-05-08-stage-6-know-miss-blocks.md §3, §11.

The Stage 6 contract assigns a calibrated probability to every
KnowBlock so frontier agents can branch on a real number rather than
prose health hints. The mapping is a 4-feature logistic regression:

    z = b0
      + b1 * tanh(top_score / s_ref)
      + b2 * tanh(score_gap  / g_ref)
      + b3 * (1.0 if lexical_dense_agree else 0.0)
      + b4 * coordinate_confidence
    confidence = sigmoid(z) = 1 / (1 + exp(-z))

Defaults (pre-calibration, see §3):
    betas      = (-2.0, 2.0, 1.5, 0.7, 1.8)
    s_ref      = 1.0
    g_ref      = 0.5
    emit_floor = 0.55

Calibration is an operator post-merge action via
``scripts/calibrate_know_confidence.py`` against ``located_n1000``. Until
then defaults are the contract; KnowBlock will still emit, but the
operating point may not be precision-95.

2026-06-12 (default-honesty pass): the [know] table is now parsed by the
config system proper (``cymatix_context.config.KnowConfig``) instead of the
shadow loader this module used to carry. ``load_calibration_from_toml``
remains as a thin back-compat shim that delegates to ``load_config`` and
``calibration_from_config``; its soft-fail-to-defaults contract is
unchanged (now enforced inside config.py's [know] section parsing).

# STAGE-7-EXT: this module ships the 4-feature implementation. Stage 7
#  extends the logistic to 5 features (adds freshness_min as the fifth
#  signal with default beta5 = +1.5). Look for `# STAGE-7-EXT` markers
#  to find the exact lines that need to change. The data-class wrapper
#  ``KnowCalibration`` carries the feature count so the call site can
#  do feature-length validation without spreading magic numbers.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Collection, Optional, Sequence

from .. import clock

log = logging.getLogger("cymatix.know_calibration")


# ─────────────────────────────────────────────────────────────────────
# Defaults (Stage 6 ship-time values from §3 of the spec)
# ─────────────────────────────────────────────────────────────────────

# (b0, b1, b2, b3, b4, b5)  ──  intercept + 5 feature coefficients.
# Stage 7 (2026-05-08) appended b5 = +1.5 for freshness_min: a fresh
# top-1 (decay near 1.0) adds ~+1.5 to the logit, a stale top-1
# (decay near 0.0) contributes nothing — pushing borderline-confident
# stale retrievals below ``emit_floor`` so they fall through to
# MissBlock(reason="stale") instead of emitting a soft-known answer
# the agent will treat as authoritative.
DEFAULT_BETAS: tuple[float, ...] = (-2.0, 2.0, 1.5, 0.7, 1.8, 1.5)

# Feature-scale references for tanh-squashing on top_score / score_gap.
DEFAULT_S_REF: float = 1.0
DEFAULT_G_REF: float = 0.5

# Probability floor below which a KnowBlock is not emitted; the
# decision falls through to MissBlock(reason="sparse").
DEFAULT_EMIT_FLOOR: float = 0.55

# Stage 4 (spec §9, issue #63): age in days after which a calibration
# row is considered stale and ``calibration_stale`` flips to True on
# the /context response. The check is strict ``age > threshold`` so a
# row exactly at the boundary still reads as fresh — gives operators
# a one-day window to re-run the calibration script before the warning
# fires.
DEFAULT_STALE_AFTER_DAYS: int = 30

# Number of feature inputs (excluding intercept) the logistic accepts.
# Stage 7: bumped to 5 — added freshness_min as feature index 4.
N_FEATURES: int = 5

# Feature names in beta order (b1..b5), for diagnostics. Every feature is
# oriented so a *larger* value means *stronger* retrieval evidence.
FEATURE_NAMES: tuple[str, ...] = (
    "top_score",
    "score_gap",
    "lexical_dense_agree",
    "coordinate_confidence",
    "freshness_min",
)


def monotonicity_violations(betas: Sequence[float]) -> list[str]:
    """Feature names whose calibration coefficient is negative.

    Every know-feature is oriented so that a larger value means stronger
    retrieval evidence (higher ``top_score``, wider ``score_gap``, tiers
    agree, coordinate-aligned, fresher). Because ``tanh`` and the
    identity/clamp transforms in :func:`compute_confidence` are all
    monotone non-decreasing, the confidence logistic is non-decreasing in
    each feature **iff** that feature's coefficient is ``>= 0``. A negative
    coefficient inverts the feature — e.g. #239's b1 = -1.14 made *better*
    retrieval *lower* confidence, the mechanism behind the ~0.42 ceiling
    that sits below ``emit_floor`` (structural zero recall).

    The intercept (``betas[0]``) is unconstrained. Returns the offending
    feature names in beta order; an empty list means the vector is
    monotone. Tolerant of short (freshness-less) vectors — only the
    coefficients actually present are checked.

    See docs/research/2026-07-08-b1-operating-point-coupling.md.
    """
    violations: list[str] = []
    for i, name in enumerate(FEATURE_NAMES, start=1):
        if i < len(betas) and float(betas[i]) < 0.0:
            violations.append(name)
    return violations


# ─────────────────────────────────────────────────────────────────────
# Data class — bundles betas + scale refs + floor; loaded from cymatix.toml
# ─────────────────────────────────────────────────────────────────────

#: ``(betas, s_ref, g_ref)`` of the built-in defaults and of cymatix.toml.
_SHIPPED = (
    (DEFAULT_BETAS, DEFAULT_S_REF, DEFAULT_G_REF),
    ((-2.1222, -1.1442, 0.8794, 0.9407, 0.2999, 0.7979), 4.2503, 0.4386),
)


@dataclass(frozen=True)
class KnowCalibration:
    """Bundle of calibration parameters for ``compute_confidence``.

    Frozen so callers can pass it across threads without locking.
    """

    betas: tuple[float, ...] = field(default_factory=lambda: DEFAULT_BETAS)
    s_ref: float = DEFAULT_S_REF
    g_ref: float = DEFAULT_G_REF
    emit_floor: float = DEFAULT_EMIT_FLOOR
    calibrated_at: Optional[str] = None
    calibrated_on_n: Optional[int] = None
    # Stage 4 (spec §9, issue #63) — staleness threshold in days. When
    # ``calibrated_at`` is older than this the /context response sets
    # ``agent.calibration_stale = True`` and appends "calibration_stale"
    # to ``agent.warnings``. Operator action: re-run
    # ``scripts/calibrate_know_confidence.py``.
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS
    # #482: value each feature (in feature space, b1..b5 order) takes when
    # its input is UNAVAILABLE -- no dense lane for lexical_dense_agree,
    # nothing delivered for coordinate_confidence, freshness unknown.
    # Normally the feature's mean in the calibration set, written alongside
    # the betas by the fitter. None = legacy behaviour: an unknown input
    # contributes nothing to the logit (identical to a 0.0 / False input).
    neutral: Optional[tuple[float, ...]] = None
    # #482: the inputs (FEATURE_NAMES) that were available when these betas
    # were fit. An input outside this set never contributes its observed
    # value -- its coefficient was not learned from it -- and is treated as
    # unknown. None = fit profile not recorded (legacy): no masking, no
    # profile warning.
    fitted_inputs: Optional[tuple[str, ...]] = None

    def is_shipped(self) -> bool:
        """Whether these are the values every install starts with.

        Those were fitted on score scales that are gone, so they cannot rate a
        match (cymatix.toml ``[know]``). Any other values are a calibration
        somebody made for their store.
        """
        return (tuple(self.betas), self.s_ref, self.g_ref) in _SHIPPED

    def expected_betas_len(self) -> int:
        """Required length of the betas tuple: intercept + N_FEATURES.

        Used by validators and the calibration script.
        """
        return 1 + N_FEATURES


# ─────────────────────────────────────────────────────────────────────
# Staleness helpers (Stage 4 spec §9, issue #63)
# ─────────────────────────────────────────────────────────────────────

def calibration_age_days(
    calibrated_at: Optional[str],
    *,
    now: Optional[float] = None,
) -> Optional[int]:
    """Days since ``calibrated_at`` (an ISO-8601 timestamp), or None.

    Returns ``None`` when ``calibrated_at`` is None or unparseable —
    callers should treat None as "age unknown, do not warn".

    ``now`` is the current wall-clock time in seconds since epoch
    (UTC). Defaults to ``time.time()``; tests pass a fixed value to
    pin the result.

    Soft-fails on unparseable timestamps with a debug log so a bad
    cymatix.toml entry does not break /context.
    """
    if not calibrated_at:
        return None

    from datetime import datetime, timezone

    if now is None:
        now = clock.now()

    raw = str(calibrated_at).strip()
    # tomllib hands us either a string or a datetime; normalize.
    try:
        # Accept trailing 'Z' as UTC, matching ISO-8601 shorthand.
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        # Bare timestamps (no offset) are assumed UTC — same convention
        # used elsewhere for ``last_verified_at``.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_seconds = float(now) - dt.timestamp()
        # Clamp negatives (future-dated timestamps) to 0 — they
        # shouldn't fire a staleness warning, but they're also not a
        # crash-worthy state. A debug log makes the anomaly traceable.
        if age_seconds < 0:
            log.debug(
                "know_calibration: calibrated_at %r is in the future; "
                "treating age as 0",
                calibrated_at,
            )
            return 0
        return int(age_seconds // 86400)
    except (ValueError, TypeError):
        log.debug(
            "know_calibration: could not parse calibrated_at %r",
            calibrated_at,
            exc_info=True,
        )
        return None


def is_calibration_stale(
    age_days: Optional[int],
    stale_after_days: int,
) -> bool:
    """True iff ``age_days`` exceeds ``stale_after_days`` (strict >).

    Strict greater-than (not ``>=``) is deliberate: a row exactly at
    the boundary day reads as fresh so operators get one day of
    notice before the warning surfaces. ``age_days is None`` returns
    False — unknown age is the safe default.
    """
    if age_days is None:
        return False
    return int(age_days) > int(stale_after_days)


# ─────────────────────────────────────────────────────────────────────
# Pure-function logistic
# ─────────────────────────────────────────────────────────────────────

def _sigmoid(z: float) -> float:
    """Numerically-stable logistic.

    For very negative z the naive form ``1 / (1 + exp(-z))`` is fine;
    for very positive z the naive form is also fine. The two-branch
    split is just to avoid overflow warnings in pathological tests.
    """
    if z >= 0:
        ez = math.exp(-z)
        return 1.0 / (1.0 + ez)
    ez = math.exp(z)
    return ez / (1.0 + ez)


def compute_confidence(
    *,
    top_score: float,
    score_gap: float,
    lexical_dense_agree: Optional[bool],
    coordinate_confidence: Optional[float],
    calibration: Optional[KnowCalibration] = None,
    freshness_min: Optional[float] = None,
    live_inputs: Optional[Collection[str]] = None,
) -> float:
    """Map five signals to a calibrated KnowBlock confidence.

    All inputs are clamped/squashed before entering the linear
    combination so out-of-distribution values do not blow up the
    logit. Returns a probability in [0, 1].

    ``None`` means the input is UNAVAILABLE, not negative (#482). An
    unavailable feature contributes ``beta_i * calibration.neutral[i]``
    when the calibration carries a neutral vector, and nothing otherwise
    (the legacy behaviour, identical to passing False / 0.0).

    An input is also treated as unavailable, whatever value was passed,
    when it is outside ``calibration.fitted_inputs`` (its coefficient was
    not learned from it) or outside ``live_inputs`` (the enabled lanes
    cannot produce it -- see ``producible_inputs``). Both default to None,
    meaning no masking, so legacy callers are unchanged.

    Args:
        top_score: raw rank-1 score from the retriever (post-fusion).
        score_gap: top1 - top2 score gap in the same units as top_score.
        lexical_dense_agree: True if the top-K of the lexical and the
            dense rankers intersect. Cheap binary signal. None when no
            dense lane ran (dense retrieval off), so agreement is unknown.
        coordinate_confidence: blend of folder + file-grain path overlap
            in [0, 1] (see context_packet._coordinate_confidence). None
            when nothing was delivered to measure it on.
        calibration: optional override; defaults to ``KnowCalibration()``.
        freshness_min: Stage 7 (spec §10) — minimum decay across the
            retrieved candidates, in [0, 1]. ``None`` is treated as
            "freshness unknown" (no contribution to z) — preserves
            back-compat for legacy rows where ``last_verified_at`` is
            NULL. With the default β5 = +1.5, a fully fresh top-K adds
            ~+1.5 to the logit; a fully stale top-K adds ~0.0,
            shaving ~0.3 off the calibrated probability and pushing
            borderline cases under emit_floor.

    Returns:
        Probability in [0, 1].
    """
    cal = calibration or KnowCalibration()
    betas = cal.betas
    if len(betas) != cal.expected_betas_len():
        log.warning(
            "know_calibration: betas length %d != expected %d; falling "
            "back to defaults",
            len(betas),
            cal.expected_betas_len(),
        )
        betas = DEFAULT_BETAS

    # Squash top_score and score_gap with tanh so saturating outliers
    # cannot dominate the logit. Reference scales come from cymatix.toml
    # so calibration can re-tune them to the current retriever.
    s_ref = cal.s_ref if cal.s_ref > 0 else DEFAULT_S_REF
    g_ref = cal.g_ref if cal.g_ref > 0 else DEFAULT_G_REF

    neutral = cal.neutral if cal.neutral is not None and len(cal.neutral) == N_FEATURES else None

    def _unknown(i: int) -> float:
        # Feature index i (0-based, b1..b5 order). Legacy: no contribution.
        return float(neutral[i]) if neutral is not None else 0.0

    def _usable(name: str) -> bool:
        return ((cal.fitted_inputs is None or name in cal.fitted_inputs)
                and (live_inputs is None or name in live_inputs))

    if not _usable("top_score"):
        top_score = None
    if not _usable("score_gap"):
        score_gap = None
    if not _usable("lexical_dense_agree"):
        lexical_dense_agree = None
    if not _usable("coordinate_confidence"):
        coordinate_confidence = None
    if not _usable("freshness_min"):
        freshness_min = None

    z = float(betas[0])
    z += float(betas[1]) * (_unknown(0) if top_score is None else math.tanh(float(top_score) / s_ref))
    z += float(betas[2]) * (_unknown(1) if score_gap is None else math.tanh(float(score_gap) / g_ref))
    z += float(betas[3]) * (
        _unknown(2) if lexical_dense_agree is None else (1.0 if lexical_dense_agree else 0.0)
    )
    z += float(betas[4]) * (
        _unknown(3) if coordinate_confidence is None
        else max(0.0, min(1.0, float(coordinate_confidence)))
    )
    # Stage 7 — β5 * clamp01(freshness_min). ``None`` is "freshness
    # unknown": the neutral value when calibrated with one, else no
    # contribution (the original Stage 7 semantics).
    if len(betas) >= 6:
        z += float(betas[5]) * (
            _unknown(4) if freshness_min is None
            else max(0.0, min(1.0, float(freshness_min)))
        )

    return _sigmoid(z)


# ─────────────────────────────────────────────────────────────────────
# Config bridge — [know] is owned by cymatix_context.config since the
# 2026-06-12 default-honesty pass (this module used to shadow-parse it)
# ─────────────────────────────────────────────────────────────────────

def calibration_from_config(know_cfg) -> KnowCalibration:
    """Convert a ``config.KnowConfig`` block into a ``KnowCalibration``.

    The canonical consumption path: callers that already hold a loaded
    ``CymatixConfig`` pass ``cfg.know`` here instead of re-reading
    cymatix.toml from disk (see server/helpers.attach_know_or_miss).

    Defensive re-validation of the betas length is kept even though the
    config loader performs the same check — a hand-built ``KnowConfig``
    (tests, programmatic callers) must not be able to crash the logistic.
    """
    try:
        betas = tuple(float(b) for b in know_cfg.betas)
    except (TypeError, ValueError):
        log.warning("know_calibration: malformed betas in config; using defaults")
        betas = DEFAULT_BETAS
    if len(betas) != 1 + N_FEATURES:
        log.warning(
            "know_calibration: betas length %d != expected %d; using defaults",
            len(betas), 1 + N_FEATURES,
        )
        betas = DEFAULT_BETAS
    violations = monotonicity_violations(betas)
    if violations:
        log.warning(
            "know_calibration: non-monotonic betas — coefficient(s) for %s "
            "are negative, so stronger retrieval *lowers* confidence "
            "(#239 B1). The gate cannot be trusted until re-fit with a "
            "monotone-constrained calibration on a delivery-balanced bench.",
            ", ".join(violations),
        )
    neutral = getattr(know_cfg, "neutral", None)
    fitted = getattr(know_cfg, "fitted_inputs", None)
    return KnowCalibration(
        betas=betas,
        s_ref=float(know_cfg.s_ref),
        g_ref=float(know_cfg.g_ref),
        emit_floor=float(know_cfg.emit_floor),
        calibrated_at=know_cfg.calibrated_at,
        calibrated_on_n=know_cfg.calibrated_on_n,
        stale_after_days=int(know_cfg.stale_after_days),
        neutral=tuple(float(v) for v in neutral) if neutral is not None else None,
        fitted_inputs=tuple(str(v) for v in fitted) if fitted is not None else None,
    )


# ─────────────────────────────────────────────────────────────────────
# Input profile (#482): which know inputs the enabled lanes can produce
# ─────────────────────────────────────────────────────────────────────

def producible_inputs(cfg) -> frozenset[str]:
    """Know inputs the live config can produce, derived from its enabled lanes.

    top_score, score_gap, coordinate_confidence and freshness_min come from
    every retrieval. lexical_dense_agree needs a dense-type ranker (one of
    ``know_decision._DENSE_TIERS``). The last ones -- BGE-M3 dense recall,
    SPLADE, the SEMA boost and the SEMA cold tier -- were removed in #593,
    so the agreement input can no longer be produced and their retired
    knobs do not count. A calibration that relied on it is reported as
    mis-specified by ``profile_mismatch``.
    """
    del cfg  # every lane that could add an input is gone (#593)
    return frozenset(set(FEATURE_NAMES) - {"lexical_dense_agree"})


def profile_mismatch(cal: KnowCalibration, live_inputs: Collection[str]) -> list[str]:
    """Inputs fit-but-not-producible or producible-but-not-fit, sorted.

    Empty when the calibration does not record its fit profile (legacy).
    """
    if cal.fitted_inputs is None:
        return []
    return sorted(set(cal.fitted_inputs) ^ set(live_inputs))


def know_profile_warnings(cal: KnowCalibration, live_inputs: Collection[str]) -> list[str]:
    """Agent warnings for the input profile: ``calibration_profile_mismatch``
    when the calibration's fit profile is known and differs from what the
    enabled lanes can produce (re-run the calibration to use the new lanes)."""
    return ["calibration_profile_mismatch"] if profile_mismatch(cal, live_inputs) else []


def load_calibration_and_inputs(
    toml_path: Optional[str | Path] = None,
) -> tuple[KnowCalibration, Optional[frozenset[str]]]:
    """(calibration, producible inputs) for callers without a loaded config.

    The calibration comes through ``load_calibration_from_toml`` (its
    soft-fail behaviour and test seam unchanged); the input profile from the
    same config path. If the profile cannot be read, inputs are ``None`` (no
    masking) -- the loader never breaks retrieval.
    """
    cal = load_calibration_from_toml(toml_path)
    try:
        from ..config import load_config

        cfg = load_config() if toml_path is None else load_config(str(toml_path))
        return cal, producible_inputs(cfg)
    except Exception:  # noqa: BLE001 -- the calibration loader never breaks retrieval
        log.warning("know_calibration: could not read the lane profile; no input masking",
                    exc_info=True)
        return cal, None


def load_calibration_from_toml(
    toml_path: Optional[str | Path] = None,
) -> KnowCalibration:
    """Back-compat shim: load [know] via the config system.

    Historical behavior (kept): a missing file, missing [know] table, or
    malformed entries all soft-fail to defaults with a WARNING — the
    calibration loader can never blow up retrieval. The parsing itself now
    lives in ``config.load_config`` ([know] section) so the keys cannot
    drift from the documented config surface again.

    ``toml_path=None`` resolves like every other config consumer
    (``CYMATIX_CONFIG`` env, then ./cymatix.toml) instead of the old
    hard-coded cwd lookup.
    """
    try:
        from ..config import load_config

        if toml_path is None:
            cfg = load_config()
        else:
            cfg = load_config(str(toml_path))
        return calibration_from_config(cfg.know)
    except Exception:
        log.warning(
            "know_calibration: failed to load %s; using defaults",
            toml_path,
            exc_info=True,
        )
        return KnowCalibration()


# Convenience for downstream callers and tests.
def fit_betas_from_features(
    features: Sequence[Sequence[float]],
    labels: Sequence[int],
    *,
    n_features: int = N_FEATURES,
    lr: float = 0.1,
    epochs: int = 500,
    l2: float = 1e-4,
) -> tuple[float, ...]:
    """Hand-rolled gradient descent for the calibration script.

    ``features[i]`` is the per-row feature vector after the same tanh
    squashing applied at inference time:

        [tanh(top_score/s_ref), tanh(score_gap/g_ref),
         lexical_dense_agree (0/1), coordinate_confidence]

    ``labels[i]`` is 1 for ground-truth retrieval-success (a known-good
    KnowBlock target) and 0 for retrieval-miss.

    Returns ``(b0, b1, ..., b{n_features})``. Tiny implementation so
    sklearn is not a hard dep; the calibration script may swap in
    sklearn's LogisticRegression when available (gives a ~1% AUC bump
    in practice and a much faster convergence on n=800).
    """
    if len(features) != len(labels):
        raise ValueError("features and labels length mismatch")
    if any(len(row) != n_features for row in features):
        raise ValueError(f"features must have length {n_features} per row")

    weights = [0.0] * (1 + n_features)
    for _ in range(epochs):
        grad = [0.0] * (1 + n_features)
        for x, y in zip(features, labels):
            # logit
            z = weights[0] + sum(weights[i + 1] * x[i] for i in range(n_features))
            p = _sigmoid(z)
            err = p - float(y)
            grad[0] += err
            for i in range(n_features):
                grad[i + 1] += err * x[i]
        n = float(len(features)) or 1.0
        for i in range(1 + n_features):
            # L2 on non-intercept terms only
            reg = (l2 * weights[i]) if i > 0 else 0.0
            weights[i] -= lr * (grad[i] / n + reg)
    return tuple(weights)
