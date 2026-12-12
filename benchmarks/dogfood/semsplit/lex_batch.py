"""EXPERIMENTAL: batch lexical packets, the same way the ablation ladder builds them.

Reads ``[{"id": ..., "query": ...}]`` and writes ``{id: delivered_gene_ids}`` from
``CymatixContextManager.build_context(query, read_only=True, ignore_delivered=True,
max_genes=k)`` -> ``window.expressed_gene_ids``. Launch it with the board's
environment (see run_lex.ps1): PYTHONPATH = native site + engine tree,
CYMATIX_GENOME_PATH = bed, PYTHONHASHSEED=0, learn/headroom off, encoder daemon off.

Usage: python lex_batch.py --config ARM.toml --queries Q.json --out OUT.json [--k 12]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--queries", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--k", type=int, default=12)
    a = ap.parse_args()
    if os.environ.get("PYTHONHASHSEED") != "0":
        print("ERROR: PYTHONHASHSEED must be 0", file=sys.stderr)
        return 2

    from cymatix_context.config import load_config
    from cymatix_context.context_manager import CymatixContextManager

    cfg = load_config(a.config)
    queries = json.load(open(a.queries, encoding="utf-8"))
    mgr = CymatixContextManager(cfg)
    if queries:  # untimed warmup, ladder convention
        mgr.build_context(queries[0]["query"], read_only=True, ignore_delivered=True, max_genes=a.k)
    out, errors = {}, {}
    t0 = time.perf_counter()
    for q in queries:
        try:
            w = mgr.build_context(q["query"], read_only=True, ignore_delivered=True, max_genes=a.k)
            out[q["id"]] = list(getattr(w, "expressed_gene_ids", None) or ())
        except Exception as exc:  # noqa: BLE001 - recorded per query, never silent
            errors[q["id"]] = f"{type(exc).__name__}: {exc}"
            out[q["id"]] = []
    receipt = {
        "config": a.config, "genome_path": cfg.genome.path if hasattr(cfg, "genome") else None,
        "env": {k: os.environ.get(k) for k in ("CYMATIX_GENOME_PATH", "CYMATIX_DISABLE_LEARN",
                                                "CYMATIX_DISABLE_HEADROOM", "CYMATIX_ENCODER_URL",
                                                "CYMATIX_TANTIVY", "PYTHONHASHSEED")},
        "k": a.k, "n": len(queries), "wall_s": round(time.perf_counter() - t0, 1),
        "errors": errors, "delivered": out,
    }
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(receipt, f)
    os.replace(tmp, a.out)
    print(f"lex_batch: {len(queries)} queries, {len(errors)} errors, {receipt['wall_s']} s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
