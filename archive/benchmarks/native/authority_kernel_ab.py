"""A/B receipt for the native authority kernel (#552 P1).

Runs the real ``KnowledgeStore._apply_authority_boosts`` over a random
candidate pool from a bed (opened read-only), once with the native kernel
and once with it forced off, for several query-term sets. Each round
asserts all four outputs (gene_scores, rerank_additive, tier_contrib,
rerank_by_class) are identical, then reports timings.

The SQL fetch is identical in both arms. The kernel replaces only the
per-row scoring loop, so the receipt reports the whole call plus the
loop-only share.

Usage::

    python benchmarks/native/authority_kernel_ab.py --db F:/tmp/erb_blob_v09x.db \
        --pool 172000 --reps 3 --out benchmarks/native/receipts/<name>.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import random
import sqlite3
import statistics
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cymatix_context import native  # noqa: E402
from cymatix_context.knowledge_store import KnowledgeStore  # noqa: E402

# Term sets: a frequent domain word, a rare one, a path-ish token, and a
# multi-term query. Lowercased inside the call, as in production.
TERM_SETS = [
    ["energy"],
    ["pipeline", "contract"],
    ["enron", "meeting", "gas", "price"],
    ["zzqx"],
]


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _run(con, pool, terms, use_native: bool):
    real = native.authority_boosts
    if not use_native:
        native.authority_boosts = lambda *a, **k: None  # type: ignore[assignment]
    try:
        scores = dict.fromkeys(pool, 1.0)
        add, contrib, by_class = {}, {}, {}
        fake = SimpleNamespace(_authority_path_selectivity=False, read_conn=con)
        t0 = time.perf_counter()
        KnowledgeStore._apply_authority_boosts(
            fake, con.cursor(), scores, terms,
            rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class,
        )
        dt = time.perf_counter() - t0
    finally:
        native.authority_boosts = real  # type: ignore[assignment]
    return dt, (scores, add, contrib, by_class)


def _loop_only(con, pool, terms):
    """Time just the scoring loop, both ways, on pre-fetched rows."""
    from cymatix_context.knowledge_store import _authority_row_boost, _iter_in_batches

    rows = []
    for ph, b in _iter_in_batches(pool):
        rows.extend(con.execute(
            f"SELECT gene_id, source_id, promoter, epigenetics FROM genes WHERE gene_id IN ({ph})", b
        ).fetchall())
    lower = [t.lower() for t in terms]
    now, win = time.time(), 48 * 3600.0
    t0 = time.perf_counter()
    py = [_authority_row_boost(r["source_id"], r["promoter"], r["epigenetics"], lower, now, win)
          for r in rows]
    t1 = time.perf_counter()
    nb = native.authority_boosts(rows, lower, now, win)
    t2 = time.perf_counter()
    undecided = sum(b is None for b in nb)
    return t1 - t0, t2 - t1, undecided, len(rows), py == [p if b is None else b for p, b in zip(py, nb)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--pool", type=int, default=172_000)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    st = native.status()
    print("native status (loaded at runtime):", st)
    if not st["available"]:
        print("native not available; nothing to compare", file=sys.stderr)
        return 2

    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    ids = sorted(r[0] for r in con.execute("SELECT gene_id FROM genes"))
    id_sha = hashlib.sha256("\n".join(ids).encode()).hexdigest()
    random.seed(a.seed)
    pool = random.sample(ids, a.pool)

    # Warm the page cache so arm order does not bias the fetch time.
    _run(con, pool, TERM_SETS[0], True)

    cells = []
    for terms in TERM_SETS:
        on_t, off_t = [], []
        for _ in range(a.reps):
            for use in (True, False):  # alternate arms each rep
                dt, out = _run(con, pool, terms, use)
                (on_t if use else off_t).append(dt)
                if use:
                    on_out = out
                else:
                    off_out = out
            assert on_out == off_out, f"outputs differ for terms={terms}"
        py_loop, nat_loop, undecided, n, loop_eq = _loop_only(con, pool, terms)
        assert loop_eq, f"loop outputs differ for terms={terms}"
        cell = {
            "terms": terms,
            "boosted": sum(1 for v in on_out[1].values() if v > 0),
            "call_s_native": [round(x, 4) for x in on_t],
            "call_s_python": [round(x, 4) for x in off_t],
            "call_median_delta_s": round(statistics.median(off_t) - statistics.median(on_t), 4),
            "loop_s_python": round(py_loop, 4),
            "loop_s_native": round(nat_loop, 4),
            "loop_speedup": round(py_loop / nat_loop, 1) if nat_loop else None,
            "rows": n,
            "native_undecided_rows": undecided,
            "outputs_identical": True,
        }
        print(json.dumps(cell))
        cells.append(cell)

    receipt = {
        "what": "native authority kernel A/B (#552 P1)",
        "commit": _git("rev-parse", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "behind_origin_beta": int(_git("rev-list", "--count", "HEAD..origin/beta")),
        "bed": {"path": a.db, "total_genes": len(ids), "gene_id_set_sha256": id_sha},
        "pool": a.pool, "seed": a.seed, "reps": a.reps,
        "native_status": st,
        "python": sys.version, "platform": platform.platform(),
        "cells": cells,
    }
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
