"""EXPERIMENTAL: lexical vs semantic packet complementarity on ERB (no API calls).

Lexical packet = ``delivered_gene_ids`` per needle from an ablation-ladder receipt
(v0.14 release board, shipped defaults). Semantic packet = exact cosine top-k over
EmbeddingGemma 2 sidecar vectors from ``embed_bed.py``. Needles, gold and the
ladder receipt must be the same bank: checked by needle name AND by the receipt's
own gold-hit vector agreeing with the gold file (a cross-bank join would not).

Gate from the design: semantic-only gold at k=12 >= 15 needles to go on to the
System One (Snap / Jev) judging step.

Usage:
  python -I complementarity.py --vectors VEC_DIR --ladder RECEIPT.json \
      --needles needles_resolved_v09x_full.json --gold gold_by_needle_v09x.json \
      --bed BED.db --out OUT_DIR [--wait-for-lock VEC_DIR/run.lock]
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
KS = (12, 24, 50, 100)
GATE_K, GATE_MIN = 12, 15


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def lock_held(lock: Path) -> bool:
    if not lock.exists():
        return False
    try:
        pid = int(json.loads(lock.read_text(encoding="utf-8"))["pid"])
    except (ValueError, KeyError, OSError):
        return True
    r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True,
                       text=True, timeout=20, creationflags=NO_WINDOW)
    return str(pid) in r.stdout


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vectors", required=True)
    ap.add_argument("--ladder", required=True)
    ap.add_argument("--needles", required=True)
    ap.add_argument("--gold", required=True)
    ap.add_argument("--bed", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dims", default="768,256", help="Matryoshka views to score")
    ap.add_argument("--allow-partial", action="store_true", help="smoke: run on unfinished shards")
    ap.add_argument("--wait-for-lock", default=None)
    a = ap.parse_args()

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    if a.wait_for_lock:
        while lock_held(Path(a.wait_for_lock)):
            time.sleep(60)
        print(f"{time.strftime('%H:%M:%S')} lock released, starting", flush=True)

    import numpy as np
    import torch
    from sentence_transformers import SentenceTransformer

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    vec_dir = Path(a.vectors)
    shards = sorted((vec_dir / "shards").glob("*.npz"), key=lambda p: int(p.stem.split(".")[0]))
    shards = [p for p in shards if ".tmp" not in p.name]
    con = sqlite3.connect(f"file:{Path(a.bed).as_posix()}?mode=ro", uri=True)
    n_bed = con.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
    ids, vecs = [], []
    for p in shards:
        d = np.load(p)
        ids.extend(d["gene_ids"].tolist())
        vecs.append(d["vectors"])
    V = torch.from_numpy(np.concatenate(vecs)).to("cuda")  # float16, unit norm at 768
    complete = len(ids) == n_bed
    print(f"vectors: {len(ids)} rows from {len(shards)} shards; bed genes {n_bed}; complete={complete}",
          flush=True)
    if not complete and not a.allow_partial:
        print("ERROR: vectors incomplete (pass --allow-partial for a smoke)", file=sys.stderr)
        return 2
    id_index = {g: i for i, g in enumerate(ids)}

    needles = json.load(open(a.needles, encoding="utf-8"))["needles"]
    gold = json.load(open(a.gold, encoding="utf-8"))
    ladder = json.load(open(a.ladder, encoding="utf-8"))
    arm = ladder["arms"][0]
    pq = {r["needle"]: r for r in arm["per_query"]}

    # Same-bank checks: names agree, and the receipt's delivered_gold agrees with the gold file.
    names = [n["name"] for n in needles]
    assert set(names) == set(pq) == set(gold), "needle names differ across needles/gold/ladder"
    disagree = [nm for nm in names
                if bool(set(pq[nm].get("delivered_gene_ids") or []) & set(gold[nm]))
                != bool(pq[nm].get("delivered_gold"))]
    assert not disagree, f"ladder delivered_gold disagrees with gold file on {len(disagree)}: {disagree[:5]}"
    gold_missing = sum(1 for nm in names for g in gold[nm] if g not in id_index)

    model = SentenceTransformer("google/embeddinggemma-2", device="cuda",
                                model_kwargs={"dtype": torch.bfloat16})
    model.max_seq_length = 512
    Q = model.encode([n["query"] for n in needles], prompt_name="query", batch_size=32,
                     normalize_embeddings=True, convert_to_tensor=True).to(torch.float16)

    dims = [int(x) for x in a.dims.split(",")]
    kmax = max(KS)
    per_dim = {}
    for dim in dims:
        Vd = torch.nn.functional.normalize(V[:, :dim].float(), dim=1).half() if dim < V.shape[1] else V
        Qd = torch.nn.functional.normalize(Q[:, :dim].float(), dim=1).half() if dim < Q.shape[1] else Q
        rows = []
        for i, n in enumerate(needles):
            s = (Vd @ Qd[i]).float()
            top = torch.topk(s, kmax).indices.tolist()
            top_ids = [ids[j] for j in top]
            g = set(gold[n["name"]])
            gidx = [id_index[x] for x in g if x in id_index]
            if gidx:
                gs = s[gidx].max()
                sem_rank = int((s > gs).sum().item()) + 1
            else:
                sem_rank = None
            lex = pq[n["name"]].get("delivered_gene_ids") or []
            rows.append({
                "needle": n["name"], "question_type": n.get("question_type"),
                "lex_hit": bool(set(lex) & g), "lex_delivered": len(lex),
                "sem_first_gold_rank": sem_rank,
                **{f"sem_hit@{k}": bool(set(top_ids[:k]) & g) for k in KS},
                "packet_overlap@12": len(set(lex) & set(top_ids[:12])),
                "sem_top12": top_ids[:12],
            })
        per_dim[dim] = rows
        del Vd

    def table(rows, k):
        c = collections.Counter((r["lex_hit"], r[f"sem_hit@{k}"]) for r in rows)
        return {"both": c[(True, True)], "lex_only": c[(True, False)],
                "sem_only": c[(False, True)], "neither": c[(False, False)],
                "lex_total": c[(True, True)] + c[(True, False)],
                "sem_total": c[(True, True)] + c[(False, True)],
                "union": len(rows) - c[(False, False)]}

    summary = {}
    for dim, rows in per_dim.items():
        by_type = collections.defaultdict(list)
        for r in rows:
            by_type[r["question_type"]].append(r)
        ranks = sorted(r["sem_first_gold_rank"] for r in rows if r["sem_first_gold_rank"])
        summary[dim] = {
            "n": len(rows),
            "by_k": {k: table(rows, k) for k in KS},
            "by_type_k12": {t: {"n": len(rs), **table(rs, 12)} for t, rs in sorted(by_type.items())},
            "sem_gold_rank_median": ranks[len(ranks) // 2] if ranks else None,
            "mean_packet_overlap@12": round(sum(r["packet_overlap@12"] for r in rows) / len(rows), 2),
        }
    gate_dim = dims[0]
    sem_only = summary[gate_dim]["by_k"][GATE_K]["sem_only"]
    receipt = {
        "experimental": True,
        "tool": "benchmarks/dogfood/semsplit/complementarity.py",
        "git_head": subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"],
                                   capture_output=True, text=True, timeout=20,
                                   creationflags=NO_WINDOW).stdout.strip(),
        "stamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "bed": a.bed, "bed_genes": n_bed, "vectors": str(vec_dir), "vector_rows": len(ids),
        "vectors_complete": complete,
        "vector_manifests": sorted(p.name for p in vec_dir.glob("manifest_*.json")),
        "ladder": a.ladder, "ladder_git_sha": ladder.get("git_sha"), "ladder_config": ladder.get("config"),
        "ladder_needles_file": ladder.get("needles_file"), "ladder_gold_file": ladder.get("gold_file"),
        "needles": a.needles, "needles_sha256": sha256(Path(a.needles)),
        "gold": a.gold, "gold_sha256": sha256(Path(a.gold)),
        "bank_checks": {"names_equal": True, "delivered_gold_agrees": True,
                        "gold_ids_missing_from_vectors": gold_missing},
        "query_prompt": model.prompts["query"], "dims": dims, "ks": list(KS),
        "gate": {"k": GATE_K, "dim": gate_dim, "min_sem_only": GATE_MIN, "sem_only": sem_only,
                 "pass": sem_only >= GATE_MIN},
        "summary": summary,
        "per_needle": per_dim,
    }
    tag = "full" if complete else "PARTIAL"
    path = out / f"complementarity_{tag}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    for dim in dims:
        print(f"dim={dim}: k12 {summary[dim]['by_k'][12]}  sem median gold rank "
              f"{summary[dim]['sem_gold_rank_median']}  overlap@12 {summary[dim]['mean_packet_overlap@12']}")
        for k in KS[1:]:
            print(f"   k={k}: {summary[dim]['by_k'][k]}")
    print(f"GATE sem_only@{GATE_K} (dim {gate_dim}) = {sem_only} -> "
          f"{'PASS' if sem_only >= GATE_MIN else 'STOP'}; wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
