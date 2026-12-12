"""EXPERIMENTAL: System One packet judge over the lexical and semantic packets (ERB).

For each needle: one question-type call, then one ``packet_answers`` call per
packet (lex@12, sem@12, sem@24 by default), using the shipped
``cymatix_context.backends.system_one_backend`` question sheet and item view
(no cymatix rankings sent; items shuffled per packet with a fixed seed so the
judge cannot tell lexical from semantic order). Truth labels are computed
locally and never sent.

Resumable: one unit = one needle, saved atomically to ``<out>/questions/<needle>.json``
and skipped on rerun. ``<out>/run.lock`` claims the output dir. Every provider
response (usage included) is kept. ``--summarize`` rebuilds the summary only.

Usage:
  python -I judge_packets.py --complementarity RECEIPT.json --bed BED.db --out OUT \
      --url https://api.subq.ai/v1/systemone --model subq-snap-1.3 \
      --key-env SUBQUADRATIC_API_KEY [--limit 5]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

from cymatix_context.backends.system_one_backend import (  # noqa: E402
    SystemOneClient, SystemOneError, _packet_questions, _qtype_questions, _view)

SEED = 20261211
THRESHOLDS = (0.5, 0.7)


def key_from_env(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v and sys.platform == "win32":
        import winreg
        for hive, path in ((winreg.HKEY_CURRENT_USER, "Environment"),
                           (winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(hive, path) as k:
                    v = str(winreg.QueryValueEx(k, name)[0]).strip()
            except OSError:
                v = ""
            if v:
                break
    return v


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


def auroc(pos: list, neg: list):
    if not pos or not neg:
        return None
    wins = sum((p > n) + 0.5 * (p == n) for p in pos for n in neg)
    return round(wins / (len(pos) * len(neg)), 4)


def summarize(out: Path, packets: list) -> dict:
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((out / "questions").glob("*.json"))]
    s = {"n": len(recs), "per_packet": {}, "gate": {}}
    for name in packets:
        pos = [r["packets"][name]["p"] for r in recs if r["packets"][name]["truth"]]
        neg = [r["packets"][name]["p"] for r in recs if not r["packets"][name]["truth"]]
        row = {"truth_know": len(pos), "truth_miss": len(neg), "auroc": auroc(pos, neg)}
        for t in THRESHOLDS:
            tp = sum(p >= t for p in pos)
            fp = sum(p >= t for p in neg)
            row[f"at_{t}"] = {"tp": tp, "fp": fp, "fn": len(pos) - tp, "tn": len(neg) - fp,
                              "precision": round(tp / (tp + fp), 3) if tp + fp else None}
        s["per_packet"][name] = row
    # Gate outcomes for the lex@12 + one semantic packet design.
    for sem in [p for p in packets if p.startswith("sem")]:
        for t in THRESHOLDS:
            c = {"both_know": 0, "lex_only_know": 0, "sem_only_know": 0, "idk": 0,
                 "delivered_with_gold": 0, "delivered_without_gold": 0,
                 "idk_correct": 0, "idk_wrong": 0}
            for r in recs:
                L, S = r["packets"]["lex12"], r["packets"][sem]
                kl, ks = L["p"] >= t, S["p"] >= t
                if kl and ks:
                    c["both_know"] += 1
                    hit = L["truth"] or S["truth"]
                elif kl:
                    c["lex_only_know"] += 1
                    hit = L["truth"]
                elif ks:
                    c["sem_only_know"] += 1
                    hit = S["truth"]
                else:
                    c["idk"] += 1
                    c["idk_correct" if not (L["truth"] or S["truth"]) else "idk_wrong"] += 1
                    continue
                c["delivered_with_gold" if hit else "delivered_without_gold"] += 1
            lex_alone = sum(1 for r in recs if r["packets"]["lex12"]["p"] >= t and r["packets"]["lex12"]["truth"])
            c["lex_alone_gate_delivered_with_gold"] = lex_alone
            c["gain_vs_lex_alone_gate"] = c["delivered_with_gold"] - lex_alone
            s["gate"][f"lex12+{sem}@{t}"] = c
    s["usage_input_tokens"] = sum(r.get("input_tokens", 0) for r in recs)
    s["models"] = sorted({m for r in recs for m in r.get("models", []) if m})
    return s


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--complementarity", required=True)
    ap.add_argument("--bed", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--key-env", required=True)
    ap.add_argument("--packets", default="lex12,sem12,sem24")
    ap.add_argument("--dim", default="768")
    ap.add_argument("--max-item-chars", type=int, default=8000)
    ap.add_argument("--min-interval-s", type=float, default=0.3)
    ap.add_argument("--timeout-s", type=float, default=120.0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--summarize", action="store_true")
    a = ap.parse_args()

    out = Path(a.out)
    (out / "questions").mkdir(parents=True, exist_ok=True)
    packets = a.packets.split(",")
    if a.summarize:
        s = summarize(out, packets)
        (out / "summary.json").write_text(json.dumps(s, indent=1), encoding="utf-8")
        print(json.dumps(s, indent=1))
        return 0

    lock = out / "run.lock"
    if lock_held(lock):
        print(f"ERROR: {lock} held by a live process", file=sys.stderr)
        return 3
    lock.write_text(json.dumps({"pid": os.getpid(), "started": time.time()}), encoding="utf-8")
    try:
        return run(a, out, packets)
    finally:
        lock.unlink(missing_ok=True)


def run(a, out: Path, packets: list) -> int:
    comp = json.load(open(a.complementarity, encoding="utf-8"))
    ladder = json.load(open(comp["ladder"], encoding="utf-8"))
    lex = {r["needle"]: r["delivered_gene_ids"] for r in ladder["arms"][0]["per_query"]}
    needles = {n["name"]: n for n in json.load(open(comp["needles"], encoding="utf-8"))["needles"]}
    gold = json.load(open(comp["gold"], encoding="utf-8"))
    sem_rows = {r["needle"]: r for r in comp["per_needle"][a.dim]}
    key = key_from_env(a.key_env)
    if not key:
        print(f"ERROR: {a.key_env} not set", file=sys.stderr)
        return 2
    client = SystemOneClient(a.url, a.model, key, timeout_s=a.timeout_s,
                             min_interval_s=a.min_interval_s, max_retries=6)
    con = sqlite3.connect(f"file:{Path(a.bed).as_posix()}?mode=ro", uri=True)

    def fetch(ids):
        rows = {}
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            q = ",".join("?" * len(chunk))
            for gid, sid, content in con.execute(
                    f"SELECT gene_id, source_id, content FROM genes WHERE gene_id IN ({q})", chunk):
                rows[gid] = {"gene_id": gid, "source_id": sid, "content": content}
        return [rows[g] for g in ids if g in rows]

    # sem@24 needs top-24; the complementarity receipt keeps top-12, so rebuild 24 lazily.
    sem24 = None
    if any(p == "sem24" for p in packets):
        cache = out / "sem24.json"
        if cache.exists():
            sem24 = json.loads(cache.read_text(encoding="utf-8"))
        else:
            sem24 = load_sem24(comp, a.dim)
            cache.write_text(json.dumps(sem24), encoding="utf-8")

    manifest = {
        "experimental": True, "tool": "benchmarks/dogfood/semsplit/judge_packets.py",
        "git_head": subprocess.run(["git", "-C", str(HERE), "rev-parse", "HEAD"], capture_output=True,
                                   text=True, timeout=20, creationflags=NO_WINDOW).stdout.strip(),
        "complementarity": a.complementarity, "bed": a.bed, "url": a.url, "model_requested": a.model,
        "key_env": a.key_env, "packets": packets, "dim": a.dim, "max_item_chars": a.max_item_chars,
        "min_interval_s": a.min_interval_s, "shuffle_seed": SEED,
        "questions": {"qtype": _qtype_questions(), "packet": _packet_questions()},
        "rankings_sent": False, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (out / f"manifest_{time.strftime('%Y%m%d_%H%M%S')}.json").write_text(json.dumps(manifest, indent=1),
                                                                         encoding="utf-8")
    order = [n for n in needles if not (out / "questions" / f"{n}.json").exists()]
    if a.limit:
        order = order[: a.limit]
    t0 = time.perf_counter()
    for i, name in enumerate(order, 1):
        q = needles[name]["query"]
        g = set(gold[name])
        ids_by_packet = {"lex12": lex[name][:12], "sem12": sem_rows[name]["sem_top12"],
                         "sem24": sem24[name] if sem24 else None}
        rec = {"needle": name, "question_type_erb": needles[name].get("question_type"),
               "packets": {}, "raw": [], "models": [], "input_tokens": 0}
        try:
            r = client.ask({"question": q}, _qtype_questions())
            rec["raw"].append(r)
            qtype = r["answers"]["qtype"]["choice"]
            rec["qtype"] = qtype
            for pname in packets:
                ids = ids_by_packet[pname]
                items = fetch(ids)
                h = int(hashlib.sha256(f"{SEED}:{name}:{pname}".encode()).hexdigest()[:8], 16)
                shuffled = items[:]
                random.Random(h).shuffle(shuffled)
                r = client.ask({"question": q, "question_type": qtype,
                                "packet": [_view(it, a.max_item_chars) for it in shuffled]},
                               _packet_questions())
                rec["raw"].append(r)
                rec["packets"][pname] = {"ids": ids, "n_items": len(items),
                                         "truth": bool(set(ids) & g),
                                         "p": float(r["answers"]["packet_answers"]["noul"])}
        except (SystemOneError, KeyError, TypeError, ValueError) as exc:
            msg = str(exc).replace(key, "[REDACTED]")[:400]
            print(f"{time.strftime('%H:%M:%S')} ERROR {name}: {msg}", flush=True)
            with open(out / "errors.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {name} {msg}\n")
            continue
        for r in rec["raw"]:
            rec["models"].append(r.get("model"))
            u = r.get("usage") or {}
            rec["input_tokens"] += int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
        tmp = out / "questions" / f"{name}.tmp"
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        os.replace(tmp, out / "questions" / f"{name}.json")
        dt = time.perf_counter() - t0
        done = len(list((out / "questions").glob("*.json")))
        ps = " ".join(f"{p}={rec['packets'][p]['p']:.2f}{'*' if rec['packets'][p]['truth'] else ''}"
                      for p in packets)
        print(f"{time.strftime('%H:%M:%S')} [{done}/{len(needles)}] {name} {ps} "
              f"{dt / i:.1f} s/needle", flush=True)
    s = summarize(out, packets)
    (out / "summary.json").write_text(json.dumps(s, indent=1), encoding="utf-8")
    print("SUMMARY", json.dumps(s["per_packet"]), flush=True)
    return 0


def load_sem24(comp: dict, dim: str) -> dict:
    """Recompute semantic top-24 from the vectors (same query prompt as the receipt)."""
    import numpy as np
    import torch
    from sentence_transformers import SentenceTransformer

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    vec_dir = Path(comp["vectors"])
    shards = sorted((p for p in (vec_dir / "shards").glob("*.npz") if ".tmp" not in p.name),
                    key=lambda p: int(p.stem))
    ids, vecs = [], []
    for p in shards:
        d = np.load(p)
        ids.extend(d["gene_ids"].tolist())
        vecs.append(d["vectors"])
    V = torch.from_numpy(np.concatenate(vecs)).to("cuda")
    d = int(dim)
    if d < V.shape[1]:
        V = torch.nn.functional.normalize(V[:, :d].float(), dim=1).half()
    needles = json.load(open(comp["needles"], encoding="utf-8"))["needles"]
    m = SentenceTransformer("google/embeddinggemma-2", device="cuda", model_kwargs={"dtype": torch.bfloat16})
    m.max_seq_length = 512
    Q = m.encode([n["query"] for n in needles], prompt_name="query", batch_size=32,
                 normalize_embeddings=True, convert_to_tensor=True)
    if d < Q.shape[1]:
        Q = torch.nn.functional.normalize(Q[:, :d].float(), dim=1)
    Q = Q.half()
    top = {}
    for i, n in enumerate(needles):
        idx = torch.topk((V @ Q[i]).float(), 24).indices.tolist()
        top[n["name"]] = [ids[j] for j in idx]
    check = {r["needle"]: r["sem_top12"] for r in comp["per_needle"][dim]}
    order_mm = sum(1 for k, v in top.items() if v[:12] != check[k])
    set_mm = sum(1 for k, v in top.items() if set(v[:12]) != set(check[k]))
    # Pin sem24 to extend the receipt's exact top-12 (GPU query-embedding jitter can
    # reorder near-ties), so sem12 is always a prefix of sem24.
    pinned = {}
    for k, v in top.items():
        head = list(check[k])
        pinned[k] = head + [g for g in v if g not in set(head)][: 24 - len(head)]
    print(f"sem24 rebuilt; top-12 vs receipt: order differs {order_mm}/{len(top)}, "
          f"set differs {set_mm}/{len(top)}; sem24 pinned to the receipt top-12", flush=True)
    del V, m
    torch.cuda.empty_cache()
    return pinned


if __name__ == "__main__":
    raise SystemExit(main())
