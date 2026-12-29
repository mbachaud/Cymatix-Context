"""40-needle 947k ERB A/B receipt for Rust ABI v4 (tag scans + fused/parallel authority + lex_anchor batching, #552).

Uses the exact same 40 ERB needles as ``tier_sql_overlap_ab_erb947k_2026-11-30.json``
(every 11th needle from ``needles_resolved_v09x_full.json``).

Compares 3 arms on the same disposable snapshot (all with ``tier_sql_overlap=True``):
* ``python``           : pure Python (overlap + batched ``lex_anchor``, native off)
* ``native_v4_serial`` : Rust ABI v4 default (``tag_postings_scan`` + ``tag_prefix_scan``
                         + ``authority_scan`` workers=1 + fused ``access_rate`` + 0-SQL ``lex_anchor``)
* ``native_v4_par4``   : Rust ABI v4 with ``CYMATIX_NATIVE_SCAN_WORKERS=4`` (split cache budget)

Asserts exact output identity (``ids``, ``scores``, ``tier_contrib`` values and dict
insertion order) on every needle across all 3 arms. Always deletes the temp snapshot
in ``finally``.
"""
from __future__ import annotations

import os

os.environ["CYMATIX_COVER_INDEX_AUTOBUILD"] = "0"  # bench-pin: cover-index autobuild

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import platform  # noqa: E402
import shutil  # noqa: E402
import sqlite3  # noqa: E402
import statistics  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
NEEDLES = ROOT / "benchmarks/dogfood/erb/needles_resolved_v09x_full.json"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _rss_mb() -> float | None:
    try:
        import psutil
        return round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:
        return None


def _sig(store, docs) -> str:
    payload = {
        "ids": [d.gene_id for d in docs],
        "scores": [[g, repr(v)] for g, v in store.last_query_scores.items()],
        "contrib": [
            [g, [[k, repr(v)] for k, v in c.items()]]
            for g, c in store.last_tier_contributions.items()
        ],
    }
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _make_snapshot(src_db: Path, snap_db: Path) -> None:
    from cymatix_context.storage import ddl

    snap_db.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    print(f"snapshotting {src_db} -> {snap_db} ...", flush=True)
    src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    dst = sqlite3.connect(str(snap_db))
    try:
        src.backup(dst)
    finally:
        src.close()
    has_idx = dst.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
        (ddl.GENES_AUTHORITY_INDEX,),
    ).fetchone() is not None
    if not has_idx:
        print(f"building {ddl.GENES_AUTHORITY_INDEX} on snapshot ...", flush=True)
        dst.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
        dst.commit()
    dst.close()
    print(f"snapshot ready in {time.perf_counter() - t0:.1f}s ({snap_db.stat().st_size} bytes)", flush=True)


def _capture(mgr, needles):
    from cymatix_context.knowledge_store import KnowledgeStore

    calls = []
    orig_q = KnowledgeStore.query_docs

    def q(self, *args, **kw):
        calls.append((list(args), dict(kw)))
        return orig_q(self, *args, **kw)

    KnowledgeStore.query_docs = q
    try:
        t0 = time.perf_counter()
        for n in needles:
            mgr.build_context(n["query"], read_only=True, ignore_delivered=True, max_genes=12)
        wall = time.perf_counter() - t0
    finally:
        KnowledgeStore.query_docs = orig_q
    assert len(calls) == len(needles), (len(calls), len(needles))
    return calls, wall


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-db", required=True)
    ap.add_argument("--snapshot-dir", default=r"F:\tmp\native-v4-40n-snap")
    ap.add_argument("--config", default=str(ROOT / "cymatix.toml"))
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    from cymatix_context import native
    from cymatix_context.config import load_config
    from cymatix_context.context_manager import CymatixContextManager

    assert native.AVAILABLE and native.ABI_VERSION >= 4, f"native ABI >= 4 required: {native.status()}"

    snap_dir = Path(args.snapshot_dir)
    snap_db = snap_dir / "erb_snapshot.db"
    headroom_dir = tempfile.TemporaryDirectory(prefix="cymatix_hr_iso_")
    os.environ["HEADROOM_STATE_DIR"] = headroom_dir.name
    os.environ["CYMATIX_DISABLE_LEARN"] = "1"

    try:
        _make_snapshot(Path(args.source_db), snap_db)
        bank = json.loads(NEEDLES.read_text(encoding="utf-8"))["needles"]
        needles = bank[::max(1, len(bank) // args.n)][:args.n]

        cfg = load_config(args.config)
        cfg.genome.path = str(snap_db)
        mgr = CymatixContextManager(cfg)
        store = mgr.genome
        store._tier_sql_overlap = True

        runtime = {
            "native_status": native.status(),
            "sqlite_version_python": sqlite3.sqlite_version,
            "tier_sql_overlap_loaded": store._tier_sql_overlap,
            "fusion_mode": store._fusion_mode,
            "reader_cache_status": store.reader_cache_status(),
            "env": {
                k: os.environ.get(k)
                for k in ("CYMATIX_SQLITE_CACHE_SIZE", "CYMATIX_NATIVE", "CYMATIX_NATIVE_SCAN_WORKERS", "CYMATIX_TIER_SQL_OVERLAP")
            },
        }
        print("runtime:", json.dumps(runtime, default=str), flush=True)

        calls, cap_wall = _capture(mgr, needles)
        print(f"captured {len(calls)} calls in {cap_wall:.1f}s", flush=True)

        arms = ("python", "native_v4_serial", "native_v4_par4")
        orig_mod = native._mod
        fixed_now = time.time()
        orig_time = time.time

        def run_arm(arm: str, call_args, call_kw):
            if arm == "python":
                native._mod = None
                os.environ["CYMATIX_NATIVE_SCAN_WORKERS"] = "1"
            elif arm == "native_v4_serial":
                native._mod = orig_mod
                os.environ["CYMATIX_NATIVE_SCAN_WORKERS"] = "1"
            elif arm == "native_v4_par4":
                native._mod = orig_mod
                os.environ["CYMATIX_NATIVE_SCAN_WORKERS"] = "4"
            time.time = lambda: fixed_now
            try:
                t0 = time.perf_counter()
                docs = store.query_docs(*call_args, **call_kw)
                dt = time.perf_counter() - t0
                return dt, _sig(store, docs), dict(store.last_signal_timings)
            finally:
                time.time = orig_time
                native._mod = orig_mod

        # Warm each arm on needle 0 so caches/pools are warm before timing.
        for arm in arms:
            run_arm(arm, *calls[0])

        per_needle = []
        arm_walls = {a: [] for a in arms}
        arm_stages = {a: {} for a in arms}

        for idx, (n, (c_args, c_kw)) in enumerate(zip(needles, calls)):
            order = arms if idx % 2 == 0 else tuple(reversed(arms))
            sigs = set()
            row = {"needle": n["name"], "wall_s": {}, "signal_ms": {}}
            for arm in order:
                dt, sig, st = run_arm(arm, c_args, c_kw)
                sigs.add(sig)
                row["wall_s"][arm] = round(dt, 4)
                row["signal_ms"][arm] = {k: round(v, 1) for k, v in st.items()}
                arm_walls[arm].append(dt)
                for k, v in st.items():
                    arm_stages[arm].setdefault(k, []).append(v)
            assert len(sigs) == 1, f"OUTPUT MISMATCH on {n['name']}: {sigs}"
            row["output_sha256"] = next(iter(sigs))[:16]
            print(json.dumps({"i": idx + 1, "needle": n["name"], **row["wall_s"]}), flush=True)
            per_needle.append(row)

        summary = {}
        for arm in arms:
            ws = arm_walls[arm]
            summary[arm] = {
                "median_wall_s": round(statistics.median(ws), 3),
                "mean_wall_s": round(statistics.mean(ws), 3),
                "p95_wall_s": round(sorted(ws)[max(0, int(0.95 * len(ws)) - 1)], 3),
                "sum_wall_s": round(sum(ws), 2),
                "stage_median_ms": {
                    k: round(statistics.median(vals), 1)
                    for k, vals in sorted(arm_stages[arm].items())
                },
            }

        gene_n = store.read_conn.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
        rss = _rss_mb()
        mgr_close = getattr(mgr, "close", None)
        if callable(mgr_close):
            mgr_close()
        else:
            store.close()

        receipt = {
            "what": "40-needle 947k ERB A/B: Rust ABI v4 (tag scans + fused/parallel authority + lex_anchor batching, #552)",
            "commit": _git("rev-parse", "HEAD"),
            "dirty": bool(_git("status", "--porcelain")),
            "behind_origin_beta": int(_git("rev-list", "--count", "HEAD..origin/beta")),
            "source_bed": {
                "path": args.source_db,
                "bytes": Path(args.source_db).stat().st_size,
            },
            "snapshot_bed": {
                "total_genes": gene_n,
                "bytes": snap_db.stat().st_size,
            },
            "config": args.config,
            "needles_file": str(NEEDLES.relative_to(ROOT)),
            "n_needles": len(needles),
            "needles": [n["name"] for n in needles],
            "capture_wall_s": round(cap_wall, 1),
            "runtime": runtime,
            "rss_mb_end": rss,
            "python": sys.version,
            "platform": platform.platform(),
            "outputs_identical_incl_order": True,
            "summary": summary,
            "per_needle": per_needle,
        }
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(receipt, indent=1, default=str), encoding="utf-8")
        print("SUMMARY:", json.dumps(summary, indent=2), flush=True)
        print("wrote", out_path, flush=True)
        return 0
    finally:
        headroom_dir.cleanup()
        if snap_dir.exists():
            shutil.rmtree(snap_dir, ignore_errors=True)
            print("cleaned snapshot dir:", snap_dir, flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
