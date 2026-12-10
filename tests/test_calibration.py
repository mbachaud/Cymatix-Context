"""Stage 4 (2026-05-08): threshold calibration tests.

Spec: ``docs/specs/2026-05-08-stage-4-threshold-calibration.md`` §10.

The margin-over-random ANN threshold half (and its genome_calibration
round-trip tests) was removed with BGE-M3 dense retrieval (#593). What
remains:

- test_per_classifier_abstain_factual_tighter_than_multi_hop
  — Synthetic bench with factual hits at score 0.7, multi_hop at 0.4.
  Assert floors.factual.tight_top > floors.multi_hop.tight_top.
- test_calibration_report_jsonschema_validates / test_calibration_script_smoke
  — emit_report() v2 shape and the floors-only CLI end to end.
- test_global_mode_preserves_legacy_behavior
  — mode='global' uses 5.0/2.5/2.5 floors regardless of cls. With
  top_score=4.9, ratio=2.5 we land in 'focused' (matches pre-Stage-4 path).
- test_floor_lookup_falls_back_to_default_when_cls_missing
  — per_classifier mode with only a 'default' block. floors_for('arithmetic')
  returns the default floors.
- the KnowBlock calibration staleness helpers (issue #63).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# Make sure we can import scripts/ as well as cymatix_context.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from cymatix_context.config import (
    AbstainClassFloors, AbstainConfig, CymatixConfig, load_config,
)
from cymatix_context.exceptions import ConfigError


# ─── Fixtures ────────────────────────────────────────────────────────────


def _bench_row(query, gene_id_truth, gene_id_top, score_top):
    return {
        "query": query,
        "gene_id": gene_id_truth,
        "agent": {
            "gene_id_top": gene_id_top,
            "score_top": score_top,
        },
    }


# ─── 2. per-classifier abstain ───────────────────────────────────────────


def test_per_classifier_abstain_factual_tighter_than_multi_hop(tmp_path):
    """Spec §4: factual hits are stronger than multi_hop hits, so
    factual.tight_top should be higher than multi_hop.tight_top.
    """
    from scripts.calibrate_thresholds import calibrate_floors
    bench = []
    # 30 factual hits at score 0.7, 30 misses at 0.1.
    for i in range(30):
        bench.append(_bench_row("Who is the CEO?", f"g{i}", f"g{i}", 0.7))
        bench.append(_bench_row("What is the date?", f"g{i}", f"other", 0.1))
    # 30 multi_hop hits at score 0.4, 30 misses at 0.05.
    for i in range(30):
        bench.append(_bench_row(
            "Compare X and then Y", f"m{i}", f"m{i}", 0.4))
        bench.append(_bench_row(
            "Compare A vs B because Z", f"m{i}", "other", 0.05))
    bench_path = tmp_path / "bench.json"
    bench_path.write_text(json.dumps(bench), encoding="utf-8")

    floors = calibrate_floors(bench_path)
    assert "factual" in floors.per_class
    assert "multi_hop" in floors.per_class
    f = floors.per_class["factual"]
    m = floors.per_class["multi_hop"]
    assert f.tight_top > m.tight_top, (
        f"factual.tight_top={f.tight_top} should exceed multi_hop.tight_top={m.tight_top}"
    )


# ─── 3. JSON report schema ───────────────────────────────────────────────


def test_calibration_report_jsonschema_validates(tmp_path):
    """Spec §5: report.json carries $schema, version, computed_at and the
    floors block. v2 (#593): the ANN-threshold block went with BGE-M3."""
    from scripts.calibrate_thresholds import calibrate_floors, emit_report

    bench_path = tmp_path / "bench.json"
    bench_path.write_text("[]", encoding="utf-8")
    floors = calibrate_floors(bench_path)

    report = emit_report(floors, genome_path=tmp_path / "genome.db")
    for key in ("$schema", "version", "computed_at", "genome", "floors"):
        assert key in report, f"missing top-level key {key!r}"
    assert report["version"] == 2
    assert "ann_threshold" not in report
    assert report["genome"] == {"path": str(tmp_path / "genome.db")}
    assert "per_class" in report["floors"]


def test_calibration_script_smoke(tmp_path):
    """End-to-end smoke: the floors-only CLI over a synthetic 50-row bench
    (10 per class) writes a TOML snippet and a v2 report, and no longer emits
    any [retrieval] ANN keys or touches a genome."""
    from scripts.calibrate_thresholds import main as calib_main

    queries_by_cls = {
        "factual": "Who is the leader of the team?",
        "multi_hop": "Compare A vs B and then summarize",
        "arithmetic": "Calculate the total of 5 + 3 + 2",
        "procedural": "How do I configure the server",
        "default": "Tell me about the system",
    }
    bench = []
    for _cls, q in queries_by_cls.items():
        for i in range(10):
            score = 0.7 if i < 6 else 0.1
            top = f"g{i:04d}" if i < 6 else "miss"
            bench.append(_bench_row(q, f"g{i:04d}", top, score))
    bench_path = tmp_path / "bench.json"
    bench_path.write_text(json.dumps(bench), encoding="utf-8")
    report_path = tmp_path / "calibration_report.json"
    toml_path = tmp_path / "out.toml"

    rc = calib_main([
        "--bench", str(bench_path),
        "--output-toml", str(toml_path),
        "--output-report", str(report_path),
    ])
    assert rc == 0
    snippet = toml_path.read_text(encoding="utf-8")
    assert "[abstain]" in snippet
    assert "[retrieval]" not in snippet and "ann_threshold" not in snippet
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["version"] == 2
    assert "ann_threshold" not in report
    assert "genome" not in report  # --genome not given


# ─── 4. mode='global' preserves legacy behavior ──────────────────────────


def _make_fake_cm(cfg):
    """Build a stub that has the attributes ContextManager._floors_for /
    ._alpha_for_cls touch — namely, the class-level _GLOBAL_* constants
    and the bound config. Avoids a full CymatixContextManager.__init__
    (which loads ribosome + genome).
    """
    from cymatix_context.context_manager import CymatixContextManager
    from types import SimpleNamespace
    return SimpleNamespace(
        config=cfg,
        _GLOBAL_TIGHT_FLOOR=CymatixContextManager._GLOBAL_TIGHT_FLOOR,
        _GLOBAL_FOCUSED_FLOOR=CymatixContextManager._GLOBAL_FOCUSED_FLOOR,
        _GLOBAL_ABSTAIN_FLOOR=CymatixContextManager._GLOBAL_ABSTAIN_FLOOR,
    )


def test_global_mode_preserves_legacy_behavior():
    """Spec §11: mode='global' must keep the hard-coded 5.0/2.5/2.5 floors.

    Verifies the contract directly: ``_floors_for(...)`` returns 5.0/2.5/2.5
    when ``config.abstain.mode == "global"``, regardless of cls. The full
    1000-row pipeline regression is in ``test_global_mode_regression_diff``.
    """
    from cymatix_context.context_manager import CymatixContextManager as ContextManager
    cfg = CymatixConfig()  # default: abstain.mode = "global"
    assert cfg.abstain.mode == "global"
    fake_self = _make_fake_cm(cfg)
    floors = ContextManager._floors_for(fake_self, "factual")
    assert floors.tight_top == 5.0
    assert floors.focused_top == 2.5
    assert floors.abstain_top == 2.5
    # Same answer regardless of cls.
    floors_default = ContextManager._floors_for(fake_self, None)
    assert floors_default.tight_top == 5.0


def test_global_mode_regression_diff():
    """Spec §11 acceptance: mode='global' diff <= +/-1 row out of 1000 on
    a snapshot test.

    Concretely: under mode='global', _floors_for returns identity floors
    for every classifier class. The legacy code path used FOCUSED=2.5 /
    TIGHT=5.0 / abstain=2.5. Sample 1000 (top_score, ratio) pairs, run
    them through both the legacy logic and the new ``_floors_for``-driven
    logic, and assert zero divergence.
    """
    import random as _random
    rng = _random.Random(20260508)
    cfg = CymatixConfig()  # default mode='global'
    from cymatix_context.context_manager import CymatixContextManager as ContextManager
    fake_self = _make_fake_cm(cfg)

    diff_count = 0
    for _ in range(1000):
        top = rng.uniform(0.0, 12.0)
        ratio = rng.uniform(0.5, 6.0)
        # Legacy path:
        if top < 2.5 and ratio < 1.8:
            legacy_tier = "abstain"
        elif ratio >= 3.0 and top >= 5.0:
            legacy_tier = "tight"
        elif ratio >= 1.8 and top >= 2.5:
            legacy_tier = "focused"
        else:
            legacy_tier = "broad"
        # New path (mode='global' -> identity floors):
        f = ContextManager._floors_for(fake_self, "factual")
        if top < f.abstain_top and ratio < 1.8:
            new_tier = "abstain"
        elif ratio >= 3.0 and top >= f.tight_top:
            new_tier = "tight"
        elif ratio >= 1.8 and top >= f.focused_top:
            new_tier = "focused"
        else:
            new_tier = "broad"
        if legacy_tier != new_tier:
            diff_count += 1
    # Spec allows <= +/-1; we expect 0.
    assert diff_count <= 1, (
        f"mode='global' diverged on {diff_count}/1000 rows from legacy"
    )


# ─── 6. floor lookup fallback to default ─────────────────────────────────


def test_floor_lookup_falls_back_to_default_when_cls_missing():
    """Spec §6: per_classifier mode with only [abstain.default] should
    work for any cls — runtime falls back to default.
    """
    cfg = CymatixConfig()
    cfg.abstain = AbstainConfig(
        mode="per_classifier",
        per_class={
            "default": AbstainClassFloors(
                abstain_top=0.4, focused_top=0.65, tight_top=1.10,
                foveated_alpha=1.0,
            ),
        },
    )
    floors = cfg.abstain.floors_for("arithmetic")
    assert floors.tight_top == 1.10
    assert floors.abstain_top == 0.4
    floors_unknown = cfg.abstain.floors_for("nonexistent_class")
    assert floors_unknown.tight_top == 1.10


def test_per_classifier_mode_requires_default_block(tmp_path):
    """Spec §6: ConfigError if mode='per_classifier' without [abstain.default]."""
    cfg_path = tmp_path / "cymatix.toml"
    cfg_path.write_text(
        "[abstain]\nmode = \"per_classifier\"\n\n"
        "[abstain.factual]\n"
        "abstain_top = 0.4\nfocused_top = 0.7\ntight_top = 1.2\n"
        "foveated_alpha = 1.4\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(str(cfg_path))


# ─── Stage 4 §9 (issue #63): calibration staleness surface ───────────────
#
# Three caller-facing fields on the /context ``agent`` block:
#   - calibration_age_days : int|None
#   - calibration_stale    : bool
#   - warnings             : list[str] (always present; appends
#                            "calibration_stale" when threshold trips)
#
# These tests exercise the underlying helpers in
# ``cymatix_context.know_calibration`` so the contract is enforced without
# spinning up FastAPI for every assertion.


from datetime import datetime, timedelta, timezone

from cymatix_context.scoring.know_calibration import (
    DEFAULT_STALE_AFTER_DAYS,
    KnowCalibration,
    calibration_age_days,
    is_calibration_stale,
    load_calibration_from_toml,
)


def _iso_days_ago(days: int, now: float) -> str:
    """ISO-8601 timestamp ``days`` days before ``now`` (UTC, with Z)."""
    dt = datetime.fromtimestamp(now, tz=timezone.utc) - timedelta(days=days)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_calibration_age_fresh_returns_zero():
    """Fresh calibration (just now) reports age 0, not stale, no warning."""
    now = 1_750_000_000.0  # fixed epoch second so the test is deterministic
    cal_at = _iso_days_ago(0, now)
    age = calibration_age_days(cal_at, now=now)
    assert age == 0
    assert is_calibration_stale(age, DEFAULT_STALE_AFTER_DAYS) is False


def test_calibration_age_stale_trips_warning():
    """A 2025-01-01 calibration vs 2026-05-11 evaluation is stale."""
    # 2026-05-11 evaluation point — well past the 30-day threshold from
    # a 2025-01-01 calibration (~495 days old).
    now = datetime(2026, 5, 11, tzinfo=timezone.utc).timestamp()
    age = calibration_age_days("2025-01-01T00:00:00Z", now=now)
    assert age is not None and age > DEFAULT_STALE_AFTER_DAYS
    assert is_calibration_stale(age, DEFAULT_STALE_AFTER_DAYS) is True


def test_calibration_age_none_when_calibrated_at_missing():
    """Missing calibrated_at → age=None, stale=False (safe default)."""
    assert calibration_age_days(None) is None
    assert calibration_age_days("") is None
    assert is_calibration_stale(None, DEFAULT_STALE_AFTER_DAYS) is False


def test_calibration_stale_strict_greater_than_at_boundary():
    """Age exactly at threshold is NOT stale — strict ``>`` per spec §9.

    The boundary day reads as fresh so operators get one day of
    notice before the warning fires.
    """
    threshold = DEFAULT_STALE_AFTER_DAYS
    # exactly threshold days old → not stale
    assert is_calibration_stale(threshold, threshold) is False
    # one day past threshold → stale
    assert is_calibration_stale(threshold + 1, threshold) is True


def test_calibration_age_unparseable_returns_none():
    """Garbage in calibrated_at degrades silently to age=None."""
    assert calibration_age_days("not-a-timestamp") is None
    assert calibration_age_days("2026-13-99") is None


def test_calibration_age_future_dated_clamps_to_zero():
    """A calibrated_at in the future clamps to age=0, not negative."""
    now = 1_750_000_000.0
    future_iso = (
        datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=5)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert calibration_age_days(future_iso, now=now) == 0


def test_load_calibration_from_toml_reads_stale_after_days(tmp_path):
    """Loader picks up stale_after_days from [know] table."""
    toml = tmp_path / "cymatix.toml"
    toml.write_text(
        "[know]\n"
        "emit_floor = 0.55\n"
        "s_ref = 1.0\n"
        "g_ref = 0.5\n"
        "betas = [-2.0, 2.0, 1.5, 0.7, 1.8, 1.5]\n"
        "stale_after_days = 7\n",
        encoding="utf-8",
    )
    cal = load_calibration_from_toml(toml)
    assert cal.stale_after_days == 7


def test_load_calibration_from_toml_defaults_stale_after_days(tmp_path):
    """Missing stale_after_days → DEFAULT_STALE_AFTER_DAYS (30)."""
    toml = tmp_path / "cymatix.toml"
    toml.write_text(
        "[know]\n"
        "emit_floor = 0.55\n"
        "betas = [-2.0, 2.0, 1.5, 0.7, 1.8, 1.5]\n",
        encoding="utf-8",
    )
    cal = load_calibration_from_toml(toml)
    assert cal.stale_after_days == DEFAULT_STALE_AFTER_DAYS


def test_load_calibration_from_toml_rejects_negative_stale_days(tmp_path):
    """Negative stale_after_days falls back to default with a warning."""
    toml = tmp_path / "cymatix.toml"
    toml.write_text(
        "[know]\n"
        "betas = [-2.0, 2.0, 1.5, 0.7, 1.8, 1.5]\n"
        "stale_after_days = -3\n",
        encoding="utf-8",
    )
    cal = load_calibration_from_toml(toml)
    assert cal.stale_after_days == DEFAULT_STALE_AFTER_DAYS


def test_know_calibration_default_stale_after_days_is_thirty():
    """The bare KnowCalibration() ships with the documented default."""
    assert KnowCalibration().stale_after_days == DEFAULT_STALE_AFTER_DAYS
