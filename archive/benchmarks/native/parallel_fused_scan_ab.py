"""A/B benchmark for parallel + fused Rust authority_scan (#552).

Compares four arms on the same store and candidate pool (with exact output
identity assertions on both authority and access_rate boosts, including dict
insertion order):

* ``python``          : pure Python authority + Python index-only access_rate
* ``serial_split``    : Rust authority_scan (workers=1) + separate Python access_rate
* ``serial_fused``    : Rust authority_scan (workers=1, fused access_rate)
* ``parallel_fused``  : Rust authority_scan (workers=N, fused access_rate)

Supports either an existing bed (``--db <path>``) or a disposable synthetic
store (``--synthetic <rows>``, default 200000) so it can be run anywhere.

Usage::

    python benchmarks/native/parallel_fused_scan_ab.py --db <bed> --out <receipt.json>
    python benchmarks/native/parallel_fused_scan_ab.py --synthetic 200000 --pool 100000
"""
from __future__ import annotations

import os

os.environ["CYMATIX_COVER_INDEX_AUTOBUILD"] = "0"  # bench-pin: cover-index autobuild

import argparse  # noqa: E402
import json  # noqa: E402
import platform  # noqa: E402
import random  # noqa: E402
import sqlite3  # noqa: E402
import statistics  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
NOW = 1_800_000_000.0


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
    except Exception:
        return ""


def _rss_mb() -> float | None:
    try:
        import psutil
        return round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:
        return None


def _make_synthetic_db(path: Path, n_rows: int, seed: int) -> None:
    from cymatix_context.knowledge_store import KnowledgeStore
    from cymatix_context.schemas import DocumentSignals, DocumentTags
    from cymatix_context.storage import ddl

    KnowledgeStore(str(path), cover_index_autobuild=False).close()
    rng = random.Random(seed)
    now = 1_800_000_000.0
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=OFF")
    domains_pool = ["energy", "pipeline", "contract", "enron", "meeting", "gas", "price", "other", "misc", "alpha"]
    rows = []
    for i in range(n_rows):
        gid = f"g{i:07d}"
        d1 = domains_pool[i % len(domains_pool)]
        d2 = domains_pool[(i * 7 + 3) % len(domains_pool)]
        src = f"corpus/folder_{i % 200}/{d1}_{i}.txt"
        prom = DocumentTags(domains=[d1, d2, "general"]).model_dump_json()
        # ~0.5% with recent_accesses to exercise both empty and non-empty paths
        recent = [now - 60.0] if (i % 200 == 1) else []
        created = now - (rng.randint(1, 30) * 3600.0 if i % 50 == 0 else 200 * 3600.0)
        epi = DocumentSignals(created_at=created, last_accessed=created, recent_accesses=recent).model_dump_json()
        rows.append((gid, src, prom, epi, ""))
    con.executemany(
        "INSERT INTO genes (gene_id, source_id, promoter, epigenetics, codons) VALUES (?,?,?,?,?)",
        rows,
    )
    con.execute(ddl.GENES_AUTHORITY_INDEX_SQL)
    con.commit()
    con.close()


def _run_arm(store, gene_ids, terms, arm: str, workers: int):
    from cymatix_context import native

    scores = {g: 1.0 for g in gene_ids}
    add, contrib, by_class = {}, {}, {}
    cur = store.read_conn.cursor()

    saved_scan = native.authority_scan
    saved_boosts = native.authority_boosts
    saved_env = os.environ.get("CYMATIX_NATIVE_SCAN_WORKERS")
    saved_time = time.time
    try:
        time.time = lambda: NOW
        if arm == "python":
            native.authority_scan = lambda *a, **k: None
            native.authority_boosts = lambda *a, **k: None
            fused = False
        elif arm == "serial_split":
            os.environ["CYMATIX_NATIVE_SCAN_WORKERS"] = "1"
            fused = False
        elif arm == "serial_fused":
            os.environ["CYMATIX_NATIVE_SCAN_WORKERS"] = "1"
            fused = True
        elif arm == "parallel_fused":
            os.environ["CYMATIX_NATIVE_SCAN_WORKERS"] = str(workers)
            fused = True
        else:
            raise ValueError(arm)

        t0 = time.perf_counter()
        prefetched = store._apply_authority_boosts(
            cur, scores, terms,
            rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class,
            return_access_maybe=fused,
        )
        t1 = time.perf_counter()
        store._apply_access_rate_boosts(
            cur, scores, contrib, add, by_class,
            prefetched_access_maybe=prefetched if fused else None,
        )
        t2 = time.perf_counter()
    finally:
        time.time = saved_time
        native.authority_scan = saved_scan
        native.authority_boosts = saved_boosts
        if saved_env is None:
            os.environ.pop("CYMATIX_NATIVE_SCAN_WORKERS", None)
        else:
            os.environ["CYMATIX_NATIVE_SCAN_WORKERS"] = saved_env

    ordered = (
        list(scores.items()),
        [(k, list(v.items())) for k, v in contrib.items()],
        list(add.items()),
        [(k, list(v.items())) for k, v in by_class.items()],
    )
    return t1 - t0, t2 - t1, t2 - t0, ordered


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=str, default=None)
    ap.add_argument("--synthetic", type=int, default=200_000)
    ap.add_argument("--pool", type=int, default=172_000)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--terms", nargs="+", default=["pipeline", "contract"])
    ap.add_argument("--out", type=str, default=None)
    args = ap.parse_args()

    from cymatix_context import native
    from cymatix_context.knowledge_store import KnowledgeStore

    assert native.AVAILABLE, f"cymatix_native not loaded: {native.status()}"

    tmp_dir = None
    if args.db:
        db_path = Path(args.db)
    else:
        tmp_dir = tempfile.TemporaryDirectory(prefix="cymatix_par_scan_")
        db_path = Path(tmp_dir.name) / "synth.db"
        _make_synthetic_db(db_path, args.synthetic, args.seed)

    store = KnowledgeStore(str(db_path), read_only=True, cover_index_autobuild=False)
    try:
        all_ids = [r[0] for r in store.read_conn.execute("SELECT gene_id FROM genes")]
        rng = random.Random(args.seed)
        pool_n = min(args.pool, len(all_ids))
        gene_ids = rng.sample(all_ids, pool_n)

        arms = ["python", "serial_split", "serial_fused", "parallel_fused"]
        # Warm every arm once (also warms SQLite page caches & Rust pool).
        ref_out = None
        for arm in arms:
            _, _, _, out = _run_arm(store, gene_ids, args.terms, arm, args.workers)
            if ref_out is None:
                ref_out = out
            else:
                assert out == ref_out, f"output mismatch in arm={arm}"

        timings = {a: {"auth": [], "ar": [], "total": []} for a in arms}
        for rep in range(args.reps):
            order = arms if rep % 2 == 0 else list(reversed(arms))
            for arm in order:
                ta, tar, tt, out = _run_arm(store, gene_ids, args.terms, arm, args.workers)
                assert out == ref_out, f"output mismatch rep={rep} arm={arm}"
                timings[arm]["auth"].append(round(ta, 4))
                timings[arm]["ar"].append(round(tar, 4))
                timings[arm]["total"].append(round(tt, 4))

        summary = {
            arm: {
                "auth_median_s": round(statistics.median(v["auth"]), 4),
                "access_rate_median_s": round(statistics.median(v["ar"]), 4),
                "total_median_s": round(statistics.median(v["total"]), 4),
            }
            for arm, v in timings.items()
        }
        receipt = {
            "what": "parallel + fused Rust authority_scan A/B (#552)",
            "commit": _git("rev-parse", "HEAD"),
            "dirty": bool(_git("status", "--porcelain")),
            "db": str(db_path),
            "bed_bytes": db_path.stat().st_size,
            "total_genes": len(all_ids),
            "pool": pool_n,
            "workers": args.workers,
            "reps": args.reps,
            "terms": args.terms,
            "native_status": native.status(),
            "rss_mb_end": _rss_mb(),
            "python": sys.version,
            "platform": platform.platform(),
            "outputs_identical_incl_order": True,
            "summary": summary,
            "timings": timings,
        }
        print(json.dumps(receipt, indent=2))
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    finally:
        store.close()
        if tmp_dir is not None:
            tmp_dir.cleanup()


if __name__ == "__main__":
    main()
