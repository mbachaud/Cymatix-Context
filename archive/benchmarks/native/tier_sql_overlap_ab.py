"""A/B receipt for the Tier-2/3 SQL overlap (#552 tag-search).

1. capture: N ERB needles (every len/N-th, so question types are spread) go
   through ``build_context`` (shipped cymatix.toml, read_only,
   ignore_delivered, k=12). The exact ``query_docs`` call and the
   ``_tag_postings`` arguments it makes are recorded.
2. split: per needle, on a fresh mode=ro reader with the store's pragmas, the
   SQLite-only cost of each lexical fetch (``SELECT COUNT(*) FROM (<sql>)``)
   next to the same fetch building Python rows, plus the Tier-2 merge loop.
3. single: each captured ``query_docs`` call replayed with overlap off/on in
   ABBA order after one warm call per arm; the returned ids, scores and
   tier contributions (values and dict insertion order) must be identical.
4. threads: T threads replay the whole needle list concurrently, per arm;
   throughput and output identity.

Usage::

    python benchmarks/native/tier_sql_overlap_ab.py --db <bed> --out <receipt.json>
"""
from __future__ import annotations

import os

os.environ["CYMATIX_COVER_INDEX_AUTOBUILD"] = "0"  # bench-pin: cover-index autobuild

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import platform  # noqa: E402
import sqlite3  # noqa: E402
import statistics  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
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


def capture(mgr, needles):
    from cymatix_context.knowledge_store import KnowledgeStore

    calls, posts = [], []
    orig_q, orig_p = KnowledgeStore.query_docs, KnowledgeStore._tag_postings

    def q(self, *args, **kw):
        calls.append((list(args), dict(kw)))
        return orig_q(self, *args, **kw)

    def p(self, cur, terms, pf="", pp=(), pc="", pcp=()):
        posts.append((list(terms), pf, list(pp), pc, list(pcp)))
        return orig_p(self, cur, terms, pf, pp, pc, pcp)

    KnowledgeStore.query_docs = q
    KnowledgeStore._tag_postings = p
    try:
        t0 = time.perf_counter()
        for n in needles:
            mgr.build_context(n["query"], read_only=True, ignore_delivered=True, max_genes=12)
        wall = time.perf_counter() - t0
    finally:
        KnowledgeStore.query_docs = orig_q
        KnowledgeStore._tag_postings = orig_p
    assert len(calls) == len(needles) == len(posts), (len(calls), len(needles), len(posts))
    return calls, posts, wall


def _t(fn):
    t = time.perf_counter()
    out = fn()
    return time.perf_counter() - t, out


def split(store, posts, fts_depth):
    from cymatix_context.knowledge_store import _fts_match_sql

    c = store._open_reader_conn()
    cells = []
    for terms, pf, pp, pc, pcp in posts:
        uniq = sorted(set(terms))
        (rows_sql, valid_sql), (rp, vp) = store._tag_postings_sql(uniq, pf, tuple(pp), pc, tuple(pcp))
        tp_sql, tp_params = store._tag_prefix_sql(terms, pf, tuple(pp), pc, tuple(pcp))
        fq = " OR ".join(f'"{t}"' for t in terms if len(t) > 2)
        fts_sql = _fts_match_sql(pc.replace("g.gene_id", "gene_id"))
        fts_params = (fq, *pcp, fts_depth)
        for _ in range(2):  # second round is the warm one we keep
            cell = {"n_terms": len(terms)}
            cell["post_valid_sql_s"], _ = _t(lambda: c.execute(f"SELECT COUNT(*) FROM ({valid_sql})", vp).fetchone())
            cell["post_valid_py_s"], valid = _t(lambda: {r[0] for r in c.execute(valid_sql, vp)})
            cell["post_rows_sql_s"], n = _t(lambda: c.execute(f"SELECT COUNT(*) FROM ({rows_sql})", rp).fetchone()[0])

            def rows_loop():
                out = {}
                for tv, gid in c.execute(rows_sql, rp):
                    if gid in valid:
                        out.setdefault(tv, []).append(gid)
                for lst in out.values():
                    lst.sort()
                return out
            cell["post_rows_py_s"], _ = _t(rows_loop)
            cell["post_rows"] = n
            cell["prefix_sql_s"], _ = _t(lambda: c.execute(f"SELECT COUNT(*) FROM ({tp_sql})", tp_params).fetchone())
            cell["prefix_py_s"], rows = _t(lambda: c.execute(tp_sql, tp_params).fetchall())

            def merge():
                gs, tc, ranked = {}, {}, []
                for r in rows:
                    gid = r["gene_id"]
                    s = r["match_count"] * 1.5
                    gs[gid] = gs.get(gid, 0) + s
                    tc.setdefault(gid, {})["tag_prefix"] = s
                    ranked.append((gid, s))
            cell["prefix_merge_s"], _ = _t(merge)
            cell["prefix_rows"] = len(rows)
            if fq:
                cell["fts_py_s"], fr = _t(lambda: c.execute(fts_sql, fts_params).fetchall())
                cell["fts_rows"] = len(fr)
        cells.append(cell)
    c.close()
    keys = [k for k in cells[0] if k.endswith("_s")]
    med = {k: round(statistics.median(x[k] for x in cells if k in x) * 1000, 1) for k in keys}
    return {"median_ms": med, "per_needle": cells}


def _sig(store, docs):
    return json.dumps([
        [d.gene_id for d in docs],
        [[g, repr(v)] for g, v in store.last_query_scores.items()],
        [[g, [[k, repr(v)] for k, v in c.items()]] for g, c in store.last_tier_contributions.items()],
    ])


def single(store, calls, needles):
    cells = []
    for (args, kw), n in zip(calls, needles):
        walls, sigs = {False: [], True: []}, set()
        for arm in (False, True):  # warm, untimed
            store._tier_sql_overlap = arm
            sigs.add(_sig(store, store.query_docs(*args, **kw)))
        for arm in (False, True, True, False):
            store._tier_sql_overlap = arm
            w, docs = _t(lambda: store.query_docs(*args, **kw))
            walls[arm].append(w)
            if arm:
                timings = dict(store.last_signal_timings)
            sigs.add(_sig(store, docs))
        assert len(sigs) == 1, f"outputs differ on {n['name']}"
        cell = {"needle": n["name"], "wall_s_off": [round(x, 4) for x in walls[False]],
                "wall_s_on": [round(x, 4) for x in walls[True]],
                "signal_ms_last_on": {k: round(v, 1) for k, v in timings.items()},
                "output_sha256": hashlib.sha256(next(iter(sigs)).encode()).hexdigest()[:16]}
        print(json.dumps({k: cell[k] for k in ("needle", "wall_s_off", "wall_s_on")}), flush=True)
        cells.append(cell)
    off = [min(c["wall_s_off"]) for c in cells]
    on = [min(c["wall_s_on"]) for c in cells]
    return {"median_wall_s_off": round(statistics.median(off), 3),
            "median_wall_s_on": round(statistics.median(on), 3),
            "sum_wall_s_off": round(sum(off), 2), "sum_wall_s_on": round(sum(on), 2),
            "median_paired_saving_s": round(statistics.median(a - b for a, b in zip(off, on)), 3),
            "needles_faster_on": sum(1 for a, b in zip(off, on) if b < a),
            "outputs_identical_incl_order": True, "per_needle": cells}


def threads(store, calls, n_threads):
    out = {}
    for arm in (False, True, False, True):
        store._tier_sql_overlap = arm
        ids, errs = {}, []

        def run(tid):
            try:
                for i, (args, kw) in enumerate(calls[tid::n_threads]):
                    docs = store.query_docs(*args, **kw)
                    ids[(tid, i)] = [d.gene_id for d in docs]
            except Exception as exc:  # surfaced in the receipt
                errs.append(repr(exc))

        ths = [threading.Thread(target=run, args=(t,)) for t in range(n_threads)]
        wall, _ = _t(lambda: ([t.start() for t in ths], [t.join() for t in ths]))
        assert not errs, errs
        key = "on" if arm else "off"
        out.setdefault(key, []).append({"wall_s": round(wall, 2),
                                        "queries_per_s": round(len(calls) / wall, 3),
                                        "ids_sha256": hashlib.sha256(
                                            json.dumps(sorted(ids.items())).encode()).hexdigest()[:16]})
        print(key, out[key][-1], flush=True)
    shas = {r["ids_sha256"] for v in out.values() for r in v}
    assert len(shas) == 1, f"threaded outputs differ: {shas}"
    return {"threads": n_threads, **out, "outputs_identical": True}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--config", default=str(ROOT / "cymatix.toml"))
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    from cymatix_context import native
    from cymatix_context.config import load_config
    from cymatix_context.context_manager import CymatixContextManager

    bank = json.loads(NEEDLES.read_text(encoding="utf-8"))["needles"]
    needles = bank[::max(1, len(bank) // a.n)][:a.n]
    cfg = load_config(a.config)
    cfg.genome.path = a.db
    mgr = CymatixContextManager(cfg)
    store = mgr.genome
    fts_depth = getattr(store, "_fts5_candidate_depth", 0) or 12 * 2 * 2
    runtime = {
        "native_status": native.status(), "sqlite_version_python": sqlite3.sqlite_version,
        "tier_sql_overlap_loaded": store._tier_sql_overlap,
        "tier_pool_workers": __import__("cymatix_context.knowledge_store",
                                        fromlist=["_TIER_POOL_WORKERS"])._TIER_POOL_WORKERS,
        "fts5_candidate_depth": fts_depth, "fusion_mode": store._fusion_mode,
        "reader_cache_status": store.reader_cache_status(),
        "env": {k: os.environ.get(k) for k in ("CYMATIX_SQLITE_CACHE_SIZE", "CYMATIX_NATIVE",
                                                "CYMATIX_TIER_SQL_OVERLAP")},
    }
    print("runtime:", json.dumps(runtime, default=str), flush=True)
    calls, posts, cap_wall = capture(mgr, needles)
    print(f"captured {len(calls)} calls in {cap_wall:.0f}s", flush=True)
    sp = split(store, posts, fts_depth)
    print("split median ms:", json.dumps(sp["median_ms"]), flush=True)
    s1 = single(store, calls, needles)
    print("single:", {k: v for k, v in s1.items() if k != "per_needle"}, flush=True)
    th = threads(store, calls, a.threads)
    gene_n = store.read_conn.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
    receipt = {
        "what": "Tier-2/3 SQL overlap A/B (#552 tag-search)",
        "commit": _git("rev-parse", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "behind_origin_beta": int(_git("rev-list", "--count", "HEAD..origin/beta")),
        "bed": {"path": a.db, "total_genes": gene_n, "bytes": Path(a.db).stat().st_size},
        "config": a.config, "needles_file": str(NEEDLES.relative_to(ROOT)),
        "needles": [n["name"] for n in needles], "capture_wall_s": round(cap_wall, 1),
        "runtime": runtime, "python": sys.version, "platform": platform.platform(),
        "split": sp, "single_thread": s1, "threaded": th,
    }
    mgr_close = getattr(mgr, "close", None)
    if callable(mgr_close):
        mgr_close()
    else:
        store.close()
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(receipt, indent=1, default=str), encoding="utf-8")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
