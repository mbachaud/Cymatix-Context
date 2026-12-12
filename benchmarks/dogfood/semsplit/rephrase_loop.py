"""EXPERIMENTAL: rephrase loop for questions where both packets came back "I don't know".

Start set: needles where the System One judge scored BOTH lex@12 and sem@24 below the
threshold in a judge_packets.py run. Each round, batch-wise:

1. Savant (SubQ chat) writes ONE new search query from the original question, the
   queries already tried, and short previews of what each try retrieved.
2. Lexical top-12 for the new query via lex_batch.py (board-parity retriever, run_lex.ps1).
3. Semantic top-24 for the new query: exact cosine over the embed_bed.py vectors.
4. The judge scores both new packets against the ORIGINAL question (qtype reused from
   the judge run; items shuffled with a fixed seed; no rankings sent).

A needle stops at the first "know" in a rephrase round (packet p >= --rescue-threshold,
which defaults to --threshold); after --rounds it ends as "I don't know". --threshold
picks the start set only. Truth (gold in the delivered packet) is computed locally,
never sent. Every stage is written to <out>/round_<r>/ and skipped on rerun.

--reuse-round1 DIR copies round_1/ from an earlier run over the same start set: round 1
does not depend on the rescue bar (every start needle is rephrased, retrieved and judged),
so a stricter-bar rerun reuses those exact queries and judge calls instead of redrawing them.

Usage:
  python -I rephrase_loop.py --judge-dir JUDGE_RUN --complementarity RECEIPT.json \
      --bed BED.db --out OUT [--threshold 0.7] [--rescue-threshold 0.99] [--rounds 2] \
      [--reuse-round1 EARLIER_OUT] [--limit N]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

import httpx  # noqa: E402

from cymatix_context.backends.system_one_backend import (  # noqa: E402
    SystemOneClient, SystemOneError, _packet_questions, _view)
from judge_packets import SEED, key_from_env, lock_held  # noqa: E402

SUBQ_CHAT = "https://api.subq.ai/v1/chat/completions"
JUDGE_URL = "https://api.subq.ai/v1/systemone"

REPHRASE_SYSTEM = (
    "You rewrite search queries for a retrieval system over an internal company knowledge "
    "base (chat threads, documents, tickets, meeting notes, code). Earlier searches for the "
    "user's question did not return a passage that answers it. Write ONE new search query "
    "that is likely to retrieve the passage that states the answer: use different wording, "
    "the specific terms, names or phrasing such a passage would contain, and drop words that "
    "pulled in off-topic results. Do not answer the question. Reply with the query only, on "
    "one line, no quotes and no explanation."
)


def preview(items: list, n: int = 5, chars: int = 200) -> list:
    return [f"[{it.get('source_id') or '?'}] {(it.get('content') or '')[:chars].replace(chr(10), ' ')}"
            for it in items[:n]]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--judge-dir", required=True)
    ap.add_argument("--complementarity", required=True)
    ap.add_argument("--bed", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--threshold", type=float, default=0.7)
    ap.add_argument("--rescue-threshold", type=float, default=None)
    ap.add_argument("--reuse-round1", default="")
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--judge-model", default="subq-snap-1.3")
    ap.add_argument("--judge-url", default=JUDGE_URL)
    ap.add_argument("--judge-key-env", default="SUBQUADRATIC_API_KEY")
    ap.add_argument("--rephrase-model", default="subq-savant-1.4")
    ap.add_argument("--reasoning-effort", default="low")
    ap.add_argument("--max-item-chars", type=int, default=8000)
    a = ap.parse_args()
    if a.rescue_threshold is None:
        a.rescue_threshold = a.threshold

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    lock = out / "run.lock"
    if lock_held(lock):
        print(f"ERROR: {lock} held by a live process", file=sys.stderr)
        return 3
    lock.write_text(json.dumps({"pid": os.getpid(), "started": time.time()}), encoding="utf-8")
    try:
        return run(a, out)
    finally:
        lock.unlink(missing_ok=True)


def run(a, out: Path) -> int:
    jdir = Path(a.judge_dir)
    comp = json.load(open(a.complementarity, encoding="utf-8"))
    needles = {n["name"]: n for n in json.load(open(comp["needles"], encoding="utf-8"))["needles"]}
    gold = {k: set(v) for k, v in json.load(open(comp["gold"], encoding="utf-8")).items()}
    base = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (jdir / "questions").glob("*.json")}
    start = sorted(n for n, r in base.items()
                   if r["packets"]["lex12"]["p"] < a.threshold and r["packets"]["sem24"]["p"] < a.threshold)
    if a.limit:
        start = start[: a.limit]
    reused = None
    if a.reuse_round1:
        src = Path(a.reuse_round1)
        prev = sorted(src.glob("manifest_*.json"))
        if not prev:
            print(f"ERROR: no manifest in {src}", file=sys.stderr)
            return 5
        pm = json.loads(prev[-1].read_text(encoding="utf-8"))
        if pm.get("judge_dir") != str(jdir) or pm.get("threshold") != a.threshold \
                or pm.get("start_n") != len(start) or pm.get("judge", {}).get("model") != a.judge_model:
            print("ERROR: --reuse-round1 run differs in judge dir, start threshold, start set size "
                  "or judge model", file=sys.stderr)
            return 5
        missing = [n for n in start if not (src / "round_1" / "judge" / f"{n}.json").exists()]
        if missing:
            print(f"ERROR: --reuse-round1 lacks round-1 judge files for {len(missing)} needles", file=sys.stderr)
            return 5
        if not (out / "round_1").exists():
            shutil.copytree(src / "round_1", out / "round_1")
        reused = {"from": str(src), "manifest": prev[-1].name}
    subq_key = key_from_env("SUBQUADRATIC_API_KEY")
    judge_key = key_from_env(a.judge_key_env)
    if not subq_key or not judge_key:
        print("ERROR: API key missing", file=sys.stderr)
        return 2
    judge = SystemOneClient(a.judge_url, a.judge_model, judge_key, timeout_s=120.0,
                            min_interval_s=0.3, max_retries=6)
    con = sqlite3.connect(f"file:{Path(a.bed).as_posix()}?mode=ro", uri=True)

    def fetch(ids):
        rows = {}
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            for gid, sid, content in con.execute(
                    f"SELECT gene_id, source_id, content FROM genes WHERE gene_id IN ({','.join('?' * len(chunk))})",
                    chunk):
                rows[gid] = {"gene_id": gid, "source_id": sid, "content": content}
        return [rows[g] for g in ids if g in rows]

    manifest = {
        "experimental": True, "tool": "benchmarks/dogfood/semsplit/rephrase_loop.py",
        "git_head": subprocess.run(["git", "-C", str(HERE), "rev-parse", "HEAD"], capture_output=True,
                                   text=True, timeout=20, creationflags=NO_WINDOW).stdout.strip(),
        "judge_dir": str(jdir), "complementarity": a.complementarity, "bed_for_text": a.bed,
        "threshold": a.threshold, "rescue_threshold": a.rescue_threshold, "reused_round1": reused,
        "rounds": a.rounds, "start_n": len(start),
        "judge": {"url": a.judge_url, "model": a.judge_model, "question": "original question"},
        "rephrase": {"url": SUBQ_CHAT, "model": a.rephrase_model, "reasoning_effort": a.reasoning_effort,
                     "system": REPHRASE_SYSTEM},
        "lexical": "lex_batch.py via run_lex.ps1 (board erb947k_lean env, parity 470/470 exact)",
        "semantic": "exact cosine top-24, EmbeddingGemma 2 query prompt, vectors " + comp["vectors"],
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (out / f"manifest_{time.strftime('%Y%m%d_%H%M%S')}.json").write_text(json.dumps(manifest, indent=1),
                                                                         encoding="utf-8")
    # History per needle: list of attempts {query, lex_ids, sem_ids, p_lex, p_sem}.
    hist = {n: [{"query": needles[n]["query"], "lex_ids": base[n]["packets"]["lex12"]["ids"],
                 "sem_ids": base[n]["packets"]["sem24"]["ids"], "p_lex": base[n]["packets"]["lex12"]["p"],
                 "p_sem": base[n]["packets"]["sem24"]["p"]}] for n in start}
    active = list(start)
    sem = SemanticSearch(comp["vectors"])
    print(f"start: {len(start)} needles at threshold {a.threshold}, rescue at {a.rescue_threshold}"
          f"{', round 1 reused from ' + reused['from'] if reused else ''}", flush=True)
    for r in range(1, a.rounds + 1):
        if not active:
            break
        rdir = out / f"round_{r}"
        rdir.mkdir(exist_ok=True)
        # 1. rephrase
        rp_path = rdir / "rephrase.json"
        rp = json.loads(rp_path.read_text(encoding="utf-8")) if rp_path.exists() else {}
        with httpx.Client(timeout=180.0) as http:
            for n in active:
                if n in rp:
                    continue
                rp[n] = rephrase(http, subq_key, a, needles[n]["query"], hist[n], fetch)
                tmp = rp_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(rp), encoding="utf-8")
                os.replace(tmp, rp_path)
                time.sleep(0.3)
        print(f"round {r}: rephrased {len(active)}", flush=True)
        # 2. lexical
        lex_path = rdir / "lex.json"
        if not lex_path.exists():
            qpath = rdir / "lex_queries.json"
            qpath.write_text(json.dumps([{"id": n, "query": rp[n]["query"]} for n in active]), encoding="utf-8")
            res = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                  str(HERE / "run_lex.ps1"), "-Queries", str(qpath), "-Out", str(lex_path)],
                                 capture_output=True, text=True, timeout=3600, creationflags=NO_WINDOW)
            (rdir / "lex.log").write_text(res.stdout + res.stderr, encoding="utf-8")
            if res.returncode != 0 or not lex_path.exists():
                print(f"ERROR: lexical batch failed (exit {res.returncode}); see {rdir / 'lex.log'}", flush=True)
                return 4
        lex = json.loads(lex_path.read_text(encoding="utf-8"))["delivered"]
        # 3. semantic
        sem_path = rdir / "sem.json"
        if not sem_path.exists():
            sem_path.write_text(json.dumps(sem.top({n: rp[n]["query"] for n in active}, 24)), encoding="utf-8")
        semr = json.loads(sem_path.read_text(encoding="utf-8"))
        # 4. judge against the ORIGINAL question
        jd = rdir / "judge"
        jd.mkdir(exist_ok=True)
        still = []
        for n in active:
            jp = jd / f"{n}.json"
            if not jp.exists():
                rec = {"needle": n, "query_tried": rp[n]["query"], "packets": {}, "raw": []}
                try:
                    for pname, ids in (("lex12", lex[n][:12]), ("sem24", semr[n])):
                        items = fetch(ids)
                        h = int(hashlib.sha256(f"{SEED}:{n}:{pname}:r{r}".encode()).hexdigest()[:8], 16)
                        sh = items[:]
                        random.Random(h).shuffle(sh)
                        resp = judge.ask({"question": needles[n]["query"], "question_type": base[n]["qtype"],
                                          "packet": [_view(it, a.max_item_chars) for it in sh]},
                                         _packet_questions())
                        rec["raw"].append(resp)
                        rec["packets"][pname] = {"ids": ids, "truth": bool(set(ids) & gold[n]),
                                                 "p": float(resp["answers"]["packet_answers"]["noul"])}
                except (SystemOneError, KeyError, TypeError, ValueError) as exc:
                    print(f"ERROR judge {n}: {str(exc).replace(judge_key, '[REDACTED]')[:300]}", flush=True)
                    continue
                jp.write_text(json.dumps(rec), encoding="utf-8")
            rec = json.loads(jp.read_text(encoding="utf-8"))
            L, S = rec["packets"]["lex12"], rec["packets"]["sem24"]
            hist[n].append({"query": rp[n]["query"], "lex_ids": L["ids"], "sem_ids": S["ids"],
                            "p_lex": L["p"], "p_sem": S["p"]})
            if L["p"] < a.rescue_threshold and S["p"] < a.rescue_threshold:
                still.append(n)
        print(f"round {r}: judged {len(active)}, rescued {len(active) - len(still)}, still IDK {len(still)}",
              flush=True)
        active = still
    s = summarize(out, start, gold, a.rescue_threshold, a.rounds, base)
    s["start_threshold"] = a.threshold
    (out / "summary.json").write_text(json.dumps(s, indent=1), encoding="utf-8")
    print("SUMMARY", json.dumps({k: v for k, v in s.items() if k != "per_needle"}), flush=True)
    return 0


def rephrase(http, key, a, question: str, attempts: list, fetch) -> dict:
    lines = [f"Question: {question}", "", "Searches already tried and what they returned:"]
    for i, t in enumerate(attempts, 1):
        lines.append(f"{i}. query: {t['query']}")
        for p in preview(fetch(t["lex_ids"]), 3) + preview(fetch(t["sem_ids"]), 3):
            lines.append(f"   - {p}")
    lines += ["", "Write the new search query."]
    body = {"model": a.rephrase_model, "max_tokens": 4000, "reasoning_effort": a.reasoning_effort,
            "messages": [{"role": "system", "content": REPHRASE_SYSTEM},
                         {"role": "user", "content": "\n".join(lines)}]}
    for attempt in range(6):
        try:
            r = http.post(SUBQ_CHAT, headers={"Authorization": f"Bearer {key}"}, json=body)
            if r.status_code in (429, 500, 502, 503, 529) and attempt < 5:
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            d = r.json()
            text = (d["choices"][0]["message"].get("content") or "").strip()
            query = next((ln.strip().strip('"') for ln in text.splitlines() if ln.strip()), "") or question
            return {"query": query, "raw_text": text, "usage": d.get("usage"), "model": d.get("model"),
                    "finish_reason": d["choices"][0].get("finish_reason"), "fallback": not text}
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            if attempt == 5:
                return {"query": question, "error": f"{type(exc).__name__}: {str(exc)[:200]}", "fallback": True}
            time.sleep(2 ** attempt)
    return {"query": question, "error": "retries exhausted", "fallback": True}


class SemanticSearch:
    def __init__(self, vec_dir: str):
        import numpy as np
        import torch
        from sentence_transformers import SentenceTransformer
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        self.torch = torch
        shards = sorted((p for p in (Path(vec_dir) / "shards").glob("*.npz") if ".tmp" not in p.name),
                        key=lambda p: int(p.stem))
        ids, vecs = [], []
        for p in shards:
            d = np.load(p)
            ids.extend(d["gene_ids"].tolist())
            vecs.append(d["vectors"])
        self.ids = ids
        self.V = torch.from_numpy(np.concatenate(vecs)).to("cuda")
        self.m = SentenceTransformer("google/embeddinggemma-2", device="cuda",
                                     model_kwargs={"dtype": torch.bfloat16})
        self.m.max_seq_length = 512

    def top(self, queries: dict, k: int) -> dict:
        names = list(queries)
        Q = self.m.encode([queries[n] for n in names], prompt_name="query", batch_size=32,
                          normalize_embeddings=True, convert_to_tensor=True).half()
        return {n: [self.ids[j] for j in self.torch.topk((self.V @ Q[i]).float(), k).indices.tolist()]
                for i, n in enumerate(names)}


def summarize(out: Path, start: list, gold: dict, t: float, rounds: int, base: dict) -> dict:
    per = {}
    for n in start:
        b = base[n]["packets"]
        outcome = {"needle": n, "rescued_round": None, "delivered_with_gold": None,
                   "gold_in_any_packet_so_far": bool(b["lex12"]["truth"] or b["sem24"]["truth"])}
        for r in range(1, rounds + 1):
            jp = out / f"round_{r}" / "judge" / f"{n}.json"
            if not jp.exists():
                break
            rec = json.loads(jp.read_text(encoding="utf-8"))
            L, S = rec["packets"]["lex12"], rec["packets"]["sem24"]
            kl, ks = L["p"] >= t, S["p"] >= t
            if kl or ks:
                outcome["rescued_round"] = r
                outcome["delivered_with_gold"] = bool((kl and L["truth"]) or (ks and S["truth"]))
                break
            outcome["gold_in_any_packet_so_far"] = outcome["gold_in_any_packet_so_far"] or \
                L["truth"] or S["truth"]
        per[n] = outcome
    rescued = [o for o in per.values() if o["rescued_round"]]
    idk = [o for o in per.values() if not o["rescued_round"]]
    return {
        "start_n": len(start), "threshold": t, "rounds": rounds,
        "rescued": len(rescued),
        "rescued_with_gold": sum(1 for o in rescued if o["delivered_with_gold"]),
        "rescued_without_gold": sum(1 for o in rescued if not o["delivered_with_gold"]),
        "rescued_by_round": {r: sum(1 for o in rescued if o["rescued_round"] == r) for r in range(1, rounds + 1)},
        "final_idk": len(idk),
        "final_idk_gold_was_seen": sum(1 for o in idk if o["gold_in_any_packet_so_far"]),
        "final_idk_gold_never_seen": sum(1 for o in idk if not o["gold_in_any_packet_so_far"]),
        "per_needle": per,
    }


if __name__ == "__main__":
    raise SystemExit(main())
