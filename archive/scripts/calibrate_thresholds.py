"""Stage 4: calibrate per-classifier confidence floors.

Spec: ``docs/specs/2026-05-08-stage-4-threshold-calibration.md`` §4-§5.

This is the operator artifact that turns a located bench JSON
(``located_n1000.json``) into per-classifier ``abstain_top`` /
``focused_top`` / ``tight_top`` floors, derived from ``p85_miss`` /
``p25_hit`` / ``p60_hit`` of the bench's ``agent.score_top`` distributions,
segmented by re-running each row's ``query`` through ``classify_query``.

The margin-over-random ANN threshold half (and its ``genome_calibration``
write) was removed with BGE-M3 dense retrieval (#593); the last tree with
it is tag ``tombstone/encoders-v0.13.1``.

Outputs:

  - TOML snippet on stdout (or ``--output-toml``) suitable for paste-in to
    ``cymatix.toml`` under ``[abstain.<cls>]``.
  - ``calibration_report.json`` (``--output-report``) — provenance + stats,
    report ``version`` 2.

LLM-free and deterministic.

Usage:
    python scripts/calibrate_thresholds.py \\
        --bench benchmarks/located_n1000.json \\
        --output-report calibration_report.json
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import logging
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("calibrate_thresholds")

# Allow running directly from a source checkout without `pip install -e .`
# (same convention as benchmarks/). The floors path imports
# cymatix_context.retrieval.query_classifier.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


# Classes the rule-based classifier emits (see cymatix_context.query_classifier).
# ``default`` is the catch-all + fallback for missing per-class blocks at runtime.
KNOWN_CLASSES = ("factual", "multi_hop", "arithmetic", "procedural", "default")

# Spec §5: when a class has fewer than this many total bench rows, the
# percentile estimates are degenerate. Fall back to the global default and
# emit a WARNING so the operator knows.
MIN_ROWS_PER_CLASS = 30


# ─── Per-classifier confidence floors ─────────────────────────────────────


@dataclass
class ClassFloors:
    abstain_top: float
    focused_top: float
    tight_top: float
    n_hits: int = 0
    n_misses: int = 0
    n_total: int = 0
    degenerate: bool = False  # n_total < MIN_ROWS_PER_CLASS


@dataclass
class FloorCalibrationResult:
    per_class: Dict[str, ClassFloors] = field(default_factory=dict)
    abstain_pct: float = 85.0
    focused_pct: float = 25.0
    tight_pct: float = 60.0
    bench_path: Optional[str] = None
    n_bench_rows: int = 0
    n_skipped: int = 0


def _percentile(values: List[float], pct: float) -> float:
    """Linear-interpolation percentile (numpy ``method='linear'``).

    Returns ``0.0`` for empty input. ``pct`` ∈ [0, 100].
    """
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    if n == 1:
        return float(s[0])
    rank = (pct / 100.0) * (n - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return float(s[lo])
    frac = rank - lo
    return float(s[lo] * (1.0 - frac) + s[hi] * frac)


def _classify_bench_row(query: str) -> str:
    """Re-run the rule-based classifier against the bench query."""
    from cymatix_context.retrieval.query_classifier import classify_query
    result = classify_query(query)
    return result.cls


def calibrate_floors(
    bench_path: Path,
    *,
    abstain_pct: float = 85.0,
    focused_pct: float = 25.0,
    tight_pct: float = 60.0,
    default_floors: Optional[ClassFloors] = None,
) -> FloorCalibrationResult:
    """Compute per-classifier ``abstain_top`` / ``focused_top`` / ``tight_top``
    from the bench's ``agent.score_top`` distributions.

    Spec §4. Each row is classified into ``(hit, miss)`` by whether
    ``agent.gene_id_top == row.gene_id`` (true) or not. We split scores by
    classifier class (re-derived from the row's ``query``) and compute:

        abstain_top = p_abstain over MISS scores  (default p85)
        focused_top = p_focused over HIT scores   (default p25)
        tight_top   = p_tight over HIT scores     (default p60)

    Falls back to ``default_floors`` for any class with ``n_total < 30``
    (spec §5).
    """
    with open(bench_path, "r", encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list):
        raise ValueError(f"{bench_path} is not a JSON list of rows")

    # Group: cls -> {"hits": [score], "misses": [score]}
    groups: Dict[str, Dict[str, List[float]]] = {
        cls: {"hits": [], "misses": []} for cls in KNOWN_CLASSES
    }
    n_skipped = 0
    n_bench_rows = 0

    for row in rows:
        if not isinstance(row, dict):
            n_skipped += 1
            continue
        query = row.get("query")
        agent = row.get("agent") or {}
        score_top = agent.get("score_top")
        gene_id_top = agent.get("gene_id_top")
        gene_id_truth = row.get("gene_id")
        if query is None or score_top is None:
            n_skipped += 1
            continue
        try:
            score_f = float(score_top)
        except (TypeError, ValueError):
            n_skipped += 1
            continue

        n_bench_rows += 1
        cls = _classify_bench_row(query)
        if cls not in groups:
            cls = "default"

        is_hit = (
            gene_id_top is not None
            and gene_id_truth is not None
            and gene_id_top == gene_id_truth
        )
        bucket = "hits" if is_hit else "misses"
        groups[cls][bucket].append(score_f)

    # Per-class floors.
    per_class: Dict[str, ClassFloors] = {}
    for cls, buckets in groups.items():
        hits = buckets["hits"]
        misses = buckets["misses"]
        n_total = len(hits) + len(misses)
        degenerate = n_total < MIN_ROWS_PER_CLASS
        if degenerate and default_floors is not None:
            floors = ClassFloors(
                abstain_top=default_floors.abstain_top,
                focused_top=default_floors.focused_top,
                tight_top=default_floors.tight_top,
                n_hits=len(hits),
                n_misses=len(misses),
                n_total=n_total,
                degenerate=True,
            )
        else:
            floors = ClassFloors(
                abstain_top=_percentile(misses, abstain_pct) if misses else 0.0,
                focused_top=_percentile(hits, focused_pct) if hits else 0.0,
                tight_top=_percentile(hits, tight_pct) if hits else 0.0,
                n_hits=len(hits),
                n_misses=len(misses),
                n_total=n_total,
                degenerate=degenerate,
            )
        per_class[cls] = floors

    return FloorCalibrationResult(
        per_class=per_class,
        abstain_pct=abstain_pct,
        focused_pct=focused_pct,
        tight_pct=tight_pct,
        bench_path=str(bench_path),
        n_bench_rows=n_bench_rows,
        n_skipped=n_skipped,
    )


# ─── Output emission (TOML snippet + JSON report) ────────────────────────


_CALIBRATION_REPORT_SCHEMA_URI = (
    "https://cymatix-context.dev/schemas/calibration_report.v1.json"
)


def emit_toml_snippet(floors: FloorCalibrationResult) -> str:
    """Render the TOML snippet per spec §5 (floors only since #593)."""
    lines: List[str] = []
    lines.append("# Generated by scripts/calibrate_thresholds.py — DO NOT HAND-EDIT")
    lines.append(f"# Computed at {_now_iso()}")
    lines.append("")
    lines.append("[abstain]")
    lines.append('mode = "per_classifier"')
    for cls in KNOWN_CLASSES:
        f = floors.per_class.get(cls)
        if f is None:
            continue
        lines.append("")
        lines.append(f"[abstain.{cls}]")
        lines.append(f"abstain_top = {f.abstain_top:.4f}")
        lines.append(f"focused_top = {f.focused_top:.4f}")
        lines.append(f"tight_top   = {f.tight_top:.4f}")
        if f.degenerate:
            lines.append(
                f"# WARNING: only {f.n_total} rows for cls={cls!r} (n_hits={f.n_hits},"
                f" n_misses={f.n_misses}); using default floors."
            )
        else:
            lines.append(
                f"# n_hits={f.n_hits} n_misses={f.n_misses} (total={f.n_total})"
            )
    return "\n".join(lines) + "\n"


def emit_report(
    floors: FloorCalibrationResult,
    *,
    genome_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Render the calibration report JSON document per spec §5.

    Version 2 (#593): the ``ann_threshold`` block and the genome's
    ``gene_count`` / ``dim`` (which came from the dense vectors) are gone
    with BGE-M3. ``genome`` is recorded only when a path was given, for
    provenance.
    """
    report: Dict[str, Any] = {
        "$schema": _CALIBRATION_REPORT_SCHEMA_URI,
        "version": 2,
        "computed_at": _now_iso(),
    }
    if genome_path is not None:
        report["genome"] = {"path": str(genome_path)}
    report["floors"] = {
        "abstain_pct": floors.abstain_pct,
        "focused_pct": floors.focused_pct,
        "tight_pct": floors.tight_pct,
        "bench_path": floors.bench_path,
        "n_bench_rows": floors.n_bench_rows,
        "n_skipped": floors.n_skipped,
        "per_class": {
            cls: {
                "abstain_top": f.abstain_top,
                "focused_top": f.focused_top,
                "tight_top": f.tight_top,
                "n_hits": f.n_hits,
                "n_misses": f.n_misses,
                "n_total": f.n_total,
                "degenerate": f.degenerate,
            }
            for cls, f in floors.per_class.items()
        },
    }
    return report


def _now_iso() -> str:
    """ISO-8601 UTC timestamp (seconds precision)."""
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ─── CLI ─────────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="calibrate_thresholds",
        description="Calibrate per-classifier confidence floors.",
    )
    p.add_argument("--bench", required=True, type=Path)
    p.add_argument(
        "--genome", type=Path, default=None,
        help="Optional: recorded in the report for provenance only.",
    )
    p.add_argument("--output-toml", type=Path, default=None)
    p.add_argument(
        "--output-report",
        type=Path,
        default=Path("calibration_report.json"),
    )
    p.add_argument("--abstain-pct", type=float, default=85.0)
    p.add_argument("--focused-pct", type=float, default=25.0)
    p.add_argument("--tight-pct", type=float, default=60.0)
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    if not args.bench.exists():
        log.error("bench path does not exist: %s", args.bench)
        return 2

    log.info("Calibrating per-classifier floors")
    floors = calibrate_floors(
        args.bench,
        abstain_pct=args.abstain_pct,
        focused_pct=args.focused_pct,
        tight_pct=args.tight_pct,
        default_floors=ClassFloors(
            abstain_top=2.5, focused_top=2.5, tight_top=5.0,
        ),
    )
    for cls, f in floors.per_class.items():
        flag = " [DEGENERATE]" if f.degenerate else ""
        log.info(
            "  cls=%s n_hits=%d n_misses=%d -> abstain=%.4f focused=%.4f tight=%.4f%s",
            cls, f.n_hits, f.n_misses,
            f.abstain_top, f.focused_top, f.tight_top, flag,
        )

    snippet = emit_toml_snippet(floors)
    if args.output_toml is not None:
        args.output_toml.parent.mkdir(parents=True, exist_ok=True)
        args.output_toml.write_text(snippet, encoding="utf-8")
        log.info("Wrote TOML snippet -> %s", args.output_toml)
    else:
        sys.stdout.write(snippet)

    report = emit_report(floors, genome_path=args.genome)
    if args.output_report is not None:
        args.output_report.parent.mkdir(parents=True, exist_ok=True)
        args.output_report.write_text(
            json.dumps(report, indent=2) + "\n",
            encoding="utf-8",
        )
        log.info("Wrote report -> %s", args.output_report)

    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
