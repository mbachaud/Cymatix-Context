"""A/B receipt for the index-only access-rate tiebreaker (#552 follow-up).

Runs on a bed that has ``idx_genes_authority`` (current DDL, including the
empty-accesses column), through a read-only ``KnowledgeStore`` (production
cache/mmap settings). Each rep draws a fresh random pool (seed + rep) shared
by both arms, and runs the step the way a query does: the authority boost
first, then the access-rate tiebreaker.

* ``legacy``: the pre-index access-rate block (full-row LIKE filter),
  reproduced verbatim;
* ``index``: ``KnowledgeStore._apply_access_rate_boosts`` as shipped.

Asserts identical outputs (values and dict insertion order) every rep.

Usage::

    python benchmarks/native/access_rate_index_ab.py --db <bed> --out <receipt.json>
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

TERMS = ["pipeline", "contract"]


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _legacy(cur, gene_scores, tier_contrib, rerank_additive, rerank_by_class):
    from cymatix_context.knowledge_store import _iter_in_batches, parse_epigenetics

    epi_rows = []
    for ph, b in _iter_in_batches(list(gene_scores.keys())):
        epi_rows.extend(cur.execute(
            f"SELECT gene_id, epigenetics FROM genes "
            f"WHERE gene_id IN ({ph}) AND epigenetics IS NOT NULL "
            f"AND epigenetics NOT LIKE '%\"recent_accesses\":[]%'", b).fetchall())
    for er in epi_rows:
        try:
            epi = parse_epigenetics(er["epigenetics"])
            rate = epi.access_rate(3600.0)
            if rate > 0:
                bonus = 0.05 * min(rate * 3600.0, 5.0)
                gid = er["gene_id"]
                gene_scores[gid] += bonus
                tier_contrib.setdefault(gid, {})["access_rate"] = bonus
                rerank_additive[gid] = rerank_additive.get(gid, 0.0) + bonus
                c = rerank_by_class.setdefault("access_rate", {})
                c[gid] = c.get(gid, 0.0) + bonus
        except Exception:
            continue
    return len(epi_rows)


def _query_step(store, pool, arm, now):
    real = time.time
    time.time = lambda: now
    try:
        cur = store.read_conn.cursor()
        scores = dict.fromkeys(pool, 1.0)
        contrib, add, by_class = {}, {}, {}
        t0 = time.perf_counter()
        store._apply_authority_boosts(cur, scores, TERMS, rerank_additive=add,
                                      tier_contrib=contrib, rerank_by_class=by_class)
        t1 = time.perf_counter()
        if arm == "legacy":
            _legacy(cur, scores, contrib, add, by_class)
        else:
            store._apply_access_rate_boosts(cur, scores, contrib, add, by_class)
        t2 = time.perf_counter()
    finally:
        time.time = real
    out = (list(scores.items()), [(k, list(v.items())) for k, v in contrib.items()],
           list(add.items()), [(k, list(v.items())) for k, v in by_class.items()])
    return t1 - t0, t2 - t1, out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--pool", type=int, default=172_000)
    ap.add_argument("--reps", type=int, default=6)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    from cymatix_context import native
    from cymatix_context.knowledge_store import KnowledgeStore, _access_rate_index_select
    from cymatix_context.storage import ddl

    store = KnowledgeStore(a.db, read_only=True)
    con = store.read_conn
    index_sql = con.execute("SELECT sql FROM sqlite_master WHERE name=?",
                            (ddl.GENES_AUTHORITY_INDEX,)).fetchone()
    if not index_sql or ddl.AUTHORITY_EMPTY_ACCESSES_SQL not in index_sql[0]:
        print("bed lacks the current idx_genes_authority", file=sys.stderr)
        return 2
    runtime = {
        "native_status": native.status(), "sqlite_version": sqlite3.sqlite_version,
        "read_conn_cache_size": con.execute("PRAGMA cache_size").fetchone()[0],
        "read_conn_mmap_size": con.execute("PRAGMA mmap_size").fetchone()[0],
        "reader_cache_status": store.reader_cache_status(),
        "index_sql_on_bed": index_sql[0],
        "index_step_plan": [r[3] for r in con.execute(
            "EXPLAIN QUERY PLAN " + _access_rate_index_select() + "?,?)", ("a", "b"))],
    }
    print("runtime:", json.dumps(runtime), flush=True)
    ids = sorted(r[0] for r in con.execute("SELECT gene_id FROM genes"))
    id_sha = hashlib.sha256("\n".join(ids).encode()).hexdigest()
    now = time.time()

    reps = []
    for rep in range(a.reps):
        random.seed(a.seed + rep)
        pool = random.sample(ids, a.pool)
        arms = ("legacy", "index") if rep % 2 == 0 else ("index", "legacy")
        cell, outs = {"rep": rep, "first_arm": arms[0]}, {}
        for arm in arms:
            auth_s, ar_s, out = _query_step(store, pool, arm, now)
            cell[f"authority_s_{arm}"] = round(auth_s, 4)
            cell[f"access_rate_s_{arm}"] = round(ar_s, 4)
            outs[arm] = out
        assert outs["legacy"] == outs["index"], f"outputs differ at rep {rep}"
        cell["access_rate_bonused"] = sum(1 for _, v in outs["index"][1] if "access_rate" in v)
        print(json.dumps(cell), flush=True)
        reps.append(cell)
    store.close()

    def med(key):
        return round(statistics.median(r[key] for r in reps), 4)

    receipt = {
        "what": "index-only access-rate tiebreaker A/B (#552 follow-up)",
        "commit": _git("rev-parse", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "behind_origin_beta": int(_git("rev-list", "--count", "HEAD..origin/beta")),
        "bed": {"path": a.db, "total_genes": len(ids), "gene_id_set_sha256": id_sha},
        "pool": a.pool, "seed": a.seed, "reps": a.reps, "terms": TERMS,
        "runtime": runtime,
        "summary": {
            "access_rate_s_median": {"legacy": med("access_rate_s_legacy"),
                                     "index": med("access_rate_s_index")},
            "authority_s_median": {"before_legacy": med("authority_s_legacy"),
                                   "before_index": med("authority_s_index")},
            "outputs_identical_incl_order": True,
        },
        "python": sys.version, "platform": platform.platform(),
        "reps_detail": reps,
    }
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
