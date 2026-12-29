"""A/B receipt for the reader cache fit (#552 follow-up).

Each worker is its own process with its own read-only ``KnowledgeStore`` on
the same bed (which must already have ``idx_genes_authority``). Arm ``fit``
uses the shipped behaviour; arm ``off`` sets
``CYMATIX_SQLITE_READER_CACHE_FIT=0``. Workers warm their connection with two
calls, wait on a shared barrier, then time ``--calls`` authority calls each.
Every call's four outputs are hashed (insertion order included); the receipt
asserts both arms produced the same hashes.

Usage::

    python benchmarks/native/reader_cache_fit_ab.py --db <bed with the index> \
        --out benchmarks/native/receipts/<name>.json
"""
from __future__ import annotations

import os

os.environ["CYMATIX_COVER_INDEX_AUTOBUILD"] = "0"  # bench-pin: cover-index autobuild

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import multiprocessing as mp  # noqa: E402
import platform  # noqa: E402
import random  # noqa: E402
import sqlite3  # noqa: E402
import statistics  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

TERMS = ["pipeline", "contract"]
FIT_ENV = "CYMATIX_SQLITE_READER_CACHE_FIT"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _call(store, pool, now):
    real = time.time
    time.time = lambda: now
    try:
        scores = dict.fromkeys(pool, 1.0)
        add, contrib, by_class = {}, {}, {}
        store._apply_authority_boosts(
            store.read_conn.cursor(), scores, TERMS,
            rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class)
    finally:
        time.time = real
    blob = json.dumps([list(scores.items()), list(add.items()),
                       [(k, list(v.items())) for k, v in contrib.items()],
                       [(k, list(v.items())) for k, v in by_class.items()]])
    return hashlib.sha256(blob.encode()).hexdigest()


def _worker(db, pool_n, seed, calls, now, barrier, q):
    import psutil

    from cymatix_context.knowledge_store import KnowledgeStore

    store = KnowledgeStore(db, read_only=True)
    ids = sorted(r[0] for r in store.read_conn.execute("SELECT gene_id FROM genes"))
    random.seed(seed)
    pool = random.sample(ids, pool_n)
    _call(store, pool, now)
    _call(store, pool, now)
    status = store.reader_cache_status()
    cache = store.read_conn.execute("PRAGMA cache_size").fetchone()[0]
    barrier.wait()
    lat, hashes = [], set()
    for _ in range(calls):
        t0 = time.perf_counter()
        hashes.add(_call(store, pool, now))
        lat.append(time.perf_counter() - t0)
    q.put({"lat": lat, "hashes": sorted(hashes), "status": status, "cache_size": cache,
           "uss_mb": psutil.Process().memory_full_info().uss / 1e6})
    store.close()


def _cell(db, arm, n, a, now):
    if arm == "off":
        os.environ[FIT_ENV] = "0"
    else:
        os.environ.pop(FIT_ENV, None)
    ctx = mp.get_context("spawn")
    barrier, q = ctx.Barrier(n + 1), ctx.Queue()
    procs = [ctx.Process(target=_worker, args=(db, a.pool, a.seed, a.calls, now, barrier, q))
             for _ in range(n)]
    for p in procs:
        p.start()
    barrier.wait()
    t0 = time.perf_counter()
    res = [q.get() for _ in range(n)]
    total = time.perf_counter() - t0
    for p in procs:
        p.join()
    os.environ.pop(FIT_ENV, None)
    lat = [x for r in res for x in r["lat"]]
    hashes = sorted({h for r in res for h in r["hashes"]})
    cell = {
        "arm": arm, "workers": n, "calls": n * a.calls,
        "throughput_calls_per_s": round(n * a.calls / total, 3),
        "median_latency_s": round(statistics.median(lat), 3),
        "max_latency_s": round(max(lat), 3),
        "uss_mb_per_worker_median": round(statistics.median(r["uss_mb"] for r in res)),
        "reader_cache_size": sorted({r["cache_size"] for r in res}),
        "reader_cache_status": res[0]["status"],
        "output_hashes": hashes,
    }
    print(json.dumps(cell), flush=True)
    return cell


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--pool", type=int, default=172_000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--calls", type=int, default=3)
    ap.add_argument("--workers", default="1,4,8")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    from cymatix_context import native
    from cymatix_context.hardware import sqlite_memory_budget
    from cymatix_context.storage import ddl

    probe = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    if probe.execute("SELECT 1 FROM sqlite_master WHERE name=?",
                     (ddl.GENES_AUTHORITY_INDEX,)).fetchone() is None:
        print(f"{ddl.GENES_AUTHORITY_INDEX} missing on {a.db}", file=sys.stderr)
        return 2
    ids = sorted(r[0] for r in probe.execute("SELECT gene_id FROM genes"))
    probe.close()
    import psutil

    now = time.time()
    cells = []
    for n in [int(x) for x in a.workers.split(",")]:
        for arm in ("off", "fit"):
            cells.append(_cell(a.db, arm, n, a, now))
    hashes = {h for c in cells for h in c["output_hashes"]}
    assert len(hashes) == 1, f"outputs differ across arms/workers: {hashes}"

    receipt = {
        "what": "reader cache fit A/B (#552 follow-up)",
        "commit": _git("rev-parse", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "behind_origin_beta": int(_git("rev-list", "--count", "HEAD..origin/beta")),
        "bed": {"path": a.db, "total_genes": len(ids),
                "gene_id_set_sha256": hashlib.sha256("\n".join(ids).encode()).hexdigest()},
        "pool": a.pool, "seed": a.seed, "calls_per_worker": a.calls, "terms": TERMS,
        "runtime": {
            "native_status": native.status(),
            "sqlite_version": sqlite3.sqlite_version,
            "plan_reader_cache_size": sqlite_memory_budget(1).reader_cache_size,
            "host_ram_gb": round(psutil.virtual_memory().total / 1e9, 1),
            "available_ram_gb_at_start": round(psutil.virtual_memory().available / 1e9, 1),
            "cpu": platform.processor(), "logical_cpus": os.cpu_count(),
        },
        "outputs_identical_all_cells": True,
        "python": sys.version, "platform": platform.platform(),
        "cells": cells,
    }
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
