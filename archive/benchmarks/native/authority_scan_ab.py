"""A/B receipt for the native authority scan (#552 prototype).

Three arms through the real ``KnowledgeStore._apply_authority_boosts`` on a
read-only store over a bed that has ``idx_genes_authority``:

* ``python`` : no native code (authority_scan and authority_boosts off)
* ``kernel`` : Python reads the heads, the Rust kernel scores them (#553)
* ``scan``   : Rust reads and scores (authority_scan), Python sees only the
               rows that matter

Part 1 (one process): per call wall, process CPU, and peak Python heap
(tracemalloc, separate run) for several term sets; every rep asserts the
three arms' outputs (values and insertion order) are identical.
Part 2 (worker processes): 1 and 8 workers per arm; throughput, per-call
wall and CPU, private memory (USS) per worker; output hashes must agree.

Usage::

    python benchmarks/native/authority_scan_ab.py --db <bed> --out <receipt.json>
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
import tracemalloc  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

TERM_SETS = [["energy"], ["pipeline", "contract"], ["enron", "meeting", "gas", "price"], ["zzqx"]]
ARMS = ("python", "kernel", "scan")


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


class _Arm:
    """Switch native entry points for one arm, restore on exit."""

    def __init__(self, arm):
        from cymatix_context import native
        self.n, self.arm = native, arm
        self.saved = (native.authority_scan, native.authority_boosts)

    def __enter__(self):
        if self.arm in ("python", "kernel"):
            self.n.authority_scan = lambda *a, **k: None
        if self.arm == "python":
            self.n.authority_boosts = lambda *a, **k: None
        return self

    def __exit__(self, *exc):
        self.n.authority_scan, self.n.authority_boosts = self.saved


def _call(store, pool, terms, now):
    real = time.time
    time.time = lambda: now
    try:
        scores = dict.fromkeys(pool, 1.0)
        add, contrib, by_class = {}, {}, {}
        store._apply_authority_boosts(store.read_conn.cursor(), scores, terms,
                                      rerank_additive=add, tier_contrib=contrib,
                                      rerank_by_class=by_class)
    finally:
        time.time = real
    return (list(scores.items()), list(add.items()),
            [(k, list(v.items())) for k, v in contrib.items()],
            [(k, list(v.items())) for k, v in by_class.items()])


def _digest(out):
    return hashlib.sha256(json.dumps(out).encode()).hexdigest()


def _pool(ids, n, seed):
    random.seed(seed)
    return random.sample(ids, n)


def part1(store, ids, a, now):
    pool = _pool(ids, a.pool, a.seed)
    for arm in ARMS:  # warm each access path
        with _Arm(arm):
            _call(store, pool, TERM_SETS[0], now)
    cells = []
    for terms in TERM_SETS:
        t = {arm: [] for arm in ARMS}
        cpu = {arm: [] for arm in ARMS}
        for rep in range(a.reps):
            order = ARMS if rep % 2 == 0 else tuple(reversed(ARMS))
            outs = {}
            for arm in order:
                with _Arm(arm):
                    w0, c0 = time.perf_counter(), time.process_time()
                    outs[arm] = _call(store, pool, terms, now)
                    t[arm].append(time.perf_counter() - w0)
                    cpu[arm].append(time.process_time() - c0)
            assert outs["python"] == outs["kernel"] == outs["scan"], f"outputs differ {terms}"
        heap = {}
        for arm in ARMS:
            with _Arm(arm):
                tracemalloc.start()
                _call(store, pool, terms, now)
                heap[arm] = round(tracemalloc.get_traced_memory()[1] / 1e6, 1)
                tracemalloc.stop()
        cell = {"terms": terms,
                "boosted": sum(1 for _, v in outs["scan"][1] if v > 0),
                **{f"wall_s_{arm}": [round(x, 4) for x in t[arm]] for arm in ARMS},
                **{f"cpu_s_median_{arm}": round(statistics.median(cpu[arm]), 4) for arm in ARMS},
                **{f"py_heap_peak_mb_{arm}": heap[arm] for arm in ARMS},
                "outputs_identical_incl_order": True}
        print(json.dumps(cell), flush=True)
        cells.append(cell)
    return cells


def _worker(db, arm, pool_n, seed, calls, now, barrier, q):
    import psutil

    from cymatix_context.knowledge_store import KnowledgeStore

    store = KnowledgeStore(db, read_only=True)
    ids = sorted(r[0] for r in store.read_conn.execute("SELECT gene_id FROM genes"))
    pool = _pool(ids, pool_n, seed)
    terms = ["pipeline", "contract"]
    with _Arm(arm):
        _call(store, pool, terms, now)
        _call(store, pool, terms, now)
        barrier.wait()
        res, digests = [], set()
        for _ in range(calls):
            w0, c0 = time.perf_counter(), time.process_time()
            digests.add(_digest(_call(store, pool, terms, now)))
            res.append((time.perf_counter() - w0, time.process_time() - c0))
    q.put({"calls": res, "digests": sorted(digests),
           "uss_mb": psutil.Process().memory_full_info().uss / 1e6})
    store.close()


def part2(db, a, now):
    cells = []
    for n in (1, 8):
        for arm in ("python", "scan"):
            ctx = mp.get_context("spawn")
            barrier, q = ctx.Barrier(n + 1), ctx.Queue()
            ps = [ctx.Process(target=_worker,
                              args=(db, arm, a.pool, a.seed, a.calls, now, barrier, q))
                  for _ in range(n)]
            for p in ps:
                p.start()
            barrier.wait()
            t0 = time.perf_counter()
            got = [q.get() for _ in range(n)]
            total = time.perf_counter() - t0
            for p in ps:
                p.join()
            calls = [c for g in got for c in g["calls"]]
            cell = {"arm": arm, "workers": n,
                    "throughput_calls_per_s": round(len(calls) / total, 3),
                    "wall_per_call_s": round(statistics.median(c[0] for c in calls), 3),
                    "cpu_per_call_s": round(statistics.median(c[1] for c in calls), 3),
                    "uss_mb_per_worker": round(statistics.median(g["uss_mb"] for g in got)),
                    "output_digests": sorted({d for g in got for d in g["digests"]})}
            print(json.dumps(cell), flush=True)
            cells.append(cell)
    digests = {d for c in cells for d in c["output_digests"]}
    assert len(digests) == 1, f"worker outputs differ: {digests}"
    return cells


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--pool", type=int, default=172_000)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--calls", type=int, default=3)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    from cymatix_context import native
    from cymatix_context.knowledge_store import KnowledgeStore

    if not native.AVAILABLE:
        print(f"native unavailable: {native.status()}", file=sys.stderr)
        return 2
    store = KnowledgeStore(a.db, read_only=True)
    con = store.read_conn
    ids = sorted(r[0] for r in con.execute("SELECT gene_id FROM genes"))
    runtime = {"native_status": native.status(), "sqlite_version_python": sqlite3.sqlite_version,
               "reader_cache_status": store.reader_cache_status(),
               "read_conn_mmap_size": con.execute("PRAGMA mmap_size").fetchone()[0]}
    print("runtime:", json.dumps(runtime), flush=True)
    now = time.time()
    p1 = part1(store, ids, a, now)
    store.close()
    native.clear_scan_pool()
    p2 = part2(a.db, a, now)

    receipt = {
        "what": "native authority_scan A/B (#552 prototype)",
        "commit": _git("rev-parse", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "behind_origin_beta": int(_git("rev-list", "--count", "HEAD..origin/beta")),
        "bed": {"path": a.db, "total_genes": len(ids),
                "gene_id_set_sha256": hashlib.sha256("\n".join(ids).encode()).hexdigest()},
        "pool": a.pool, "seed": a.seed, "reps": a.reps, "calls_per_worker": a.calls,
        "runtime": runtime, "python": sys.version, "platform": platform.platform(),
        "part1_single_process": p1, "part2_workers": p2,
    }
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
