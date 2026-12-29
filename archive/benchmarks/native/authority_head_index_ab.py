"""A/B receipt for the authority head index (#552 follow-up).

Runs on a bed that already has ``idx_genes_authority`` (build it on a COPY
with ``scripts/migrate_genes_cover_index.py``). Opens the bed through a
read-only ``KnowledgeStore`` so the connection carries the production
cache/mmap settings, then times three arms over the same random pool:

* ``legacy``: the pre-index computation (full rows, reference boost per row),
  reproduced here verbatim from the old ``_apply_authority_boosts``;
* ``head_no_index``: the real ``_apply_authority_boosts`` with the index hint
  turned off (heads computed from the full rows);
* ``head_index``: the real ``_apply_authority_boosts`` as shipped.

Every rep asserts all four outputs, including dict insertion order, are
identical across arms. The native kernel is reported as loaded at runtime;
it does not change outputs (tests/test_native_authority.py).

Usage::

    python benchmarks/native/authority_head_index_ab.py \
        --db F:/tmp/authority-index-probe/erb_blob_v09x.db \
        --out benchmarks/native/receipts/<name>.json
"""
from __future__ import annotations

import os

os.environ["CYMATIX_COVER_INDEX_AUTOBUILD"] = "0"  # bench-pin: cover-index autobuild

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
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

from cymatix_context import knowledge_store as ks  # noqa: E402
from cymatix_context import native  # noqa: E402
from cymatix_context.storage import ddl  # noqa: E402

TERM_SETS = [
    ["energy"],
    ["pipeline", "contract"],
    ["enron", "meeting", "gas", "price"],
    ["zzqx"],
]
ARMS = ("legacy", "head_no_index", "head_index")


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _legacy(cur, gene_scores, query_terms, rerank_additive, tier_contrib, rerank_by_class):
    """The old _apply_authority_boosts body (selectivity off)."""
    now = time.time()
    recency_window = 48 * 3600
    lower_terms = [t.lower() for t in query_terms]
    rows = []
    for ph, b in ks._iter_in_batches(list(gene_scores.keys())):
        rows.extend(cur.execute(
            f"SELECT gene_id, source_id, promoter, epigenetics FROM genes WHERE gene_id IN ({ph})",
            b).fetchall())
    for r in rows:
        boost = ks._authority_row_boost(
            r["source_id"], r["promoter"], r["epigenetics"], lower_terms, now, recency_window)
        if boost > 0:
            gid = r["gene_id"]
            gene_scores[gid] += boost
            rerank_additive[gid] = rerank_additive.get(gid, 0.0) + boost
            a = rerank_by_class.setdefault("authority", {})
            a[gid] = a.get(gid, 0.0) + boost
            tier_contrib.setdefault(gid, {})["authority"] = (
                tier_contrib.get(gid, {}).get("authority", 0.0) + boost)


def _run(store, pool, terms, arm, now):
    real_time, real_select = time.time, ks._authority_head_select
    time.time = lambda: now  # identical recency cut-off across arms
    if arm == "head_no_index":
        ks._authority_head_select = lambda use_index: real_select(False)
    try:
        scores = dict.fromkeys(pool, 1.0)
        add, contrib, by_class = {}, {}, {}
        cur = store.read_conn.cursor()
        t0 = time.perf_counter()
        if arm == "legacy":
            _legacy(cur, scores, terms, add, contrib, by_class)
        else:
            store._apply_authority_boosts(
                cur, scores, terms,
                rerank_additive=add, tier_contrib=contrib, rerank_by_class=by_class)
        dt = time.perf_counter() - t0
    finally:
        time.time, ks._authority_head_select = real_time, real_select
    ordered = (list(scores.items()), list(add.items()),
               [(k, list(v.items())) for k, v in contrib.items()],
               [(k, list(v.items())) for k, v in by_class.items()])
    return dt, ordered, sum(1 for v in add.values() if v > 0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--pool", type=int, default=172_000)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    probe = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    have_index = probe.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
        (ddl.GENES_AUTHORITY_INDEX,)).fetchone() is not None
    index_sql = probe.execute(
        "SELECT sql FROM sqlite_master WHERE name=?", (ddl.GENES_AUTHORITY_INDEX,)).fetchone()
    probe.close()
    if not have_index:
        print(f"{ddl.GENES_AUTHORITY_INDEX} missing on {a.db}; build it on a copy first",
              file=sys.stderr)
        return 2

    store = ks.KnowledgeStore(a.db, read_only=True)
    con = store.read_conn
    runtime = {
        "native_status": native.status(),
        "sqlite_version": sqlite3.sqlite_version,
        "read_conn_cache_size": con.execute("PRAGMA cache_size").fetchone()[0],
        "read_conn_mmap_size": con.execute("PRAGMA mmap_size").fetchone()[0],
        "index_sql_on_bed": index_sql[0] if index_sql else None,
        "head_plan": [r[3] for r in con.execute(
            "EXPLAIN QUERY PLAN " + ks._authority_head_select(True) + "?,?)", ("a", "b"))],
    }
    print("runtime (read after load):", json.dumps(runtime))

    ids = sorted(r[0] for r in con.execute("SELECT gene_id FROM genes"))
    id_sha = hashlib.sha256("\n".join(ids).encode()).hexdigest()
    random.seed(a.seed)
    pool = random.sample(ids, a.pool)
    now = time.time()

    for arm in ARMS:  # warm the page cache for every access path
        _run(store, pool, TERM_SETS[0], arm, now)

    cells = []
    for terms in TERM_SETS:
        times = {arm: [] for arm in ARMS}
        for rep in range(a.reps):
            arms = ARMS if rep % 2 == 0 else tuple(reversed(ARMS))
            outs = {}
            for arm in arms:
                dt, out, boosted = _run(store, pool, terms, arm, now)
                times[arm].append(dt)
                outs[arm] = out
            assert outs["head_index"] == outs["legacy"], f"head_index differs: {terms}"
            assert outs["head_no_index"] == outs["legacy"], f"head_no_index differs: {terms}"
        med = {arm: statistics.median(times[arm]) for arm in ARMS}
        cell = {
            "terms": terms,
            "boosted": boosted,
            **{f"call_s_{arm}": [round(x, 4) for x in times[arm]] for arm in ARMS},
            "median_delta_s_index_vs_legacy": round(med["legacy"] - med["head_index"], 4),
            "median_delta_s_no_index_vs_legacy": round(med["legacy"] - med["head_no_index"], 4),
            "outputs_identical_incl_order": True,
        }
        print(json.dumps(cell))
        cells.append(cell)
    store.close()

    receipt = {
        "what": "authority head index A/B (#552 follow-up)",
        "commit": _git("rev-parse", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "behind_origin_beta": int(_git("rev-list", "--count", "HEAD..origin/beta")),
        "bed": {"path": a.db, "total_genes": len(ids), "gene_id_set_sha256": id_sha},
        "pool": a.pool, "seed": a.seed, "reps": a.reps,
        "runtime": runtime,
        "python": sys.version, "platform": platform.platform(),
        "cells": cells,
    }
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
