"""Recall@N, MRR, packet delivery and latency for one served store.

Runs every question in ``needles.jsonl`` (from build_bed.py) against a
running Cymatix server, twice:

  1. ``POST /fingerprint`` with ``max_results`` = the largest N (200 is the
     server's cap). Ranks the gold document, giving recall@N for every N in
     ``--ns`` and MRR. Latency is for the full-depth call.
  2. ``POST /context/packet`` (``ignore_delivered``), the call an agent makes.
     Records whether the packet answered (``know.found``), whether a gold
     document was delivered, how many items it held, and latency.

Gold-path match is the bidirectional substring rule of
``bench_shard_recall.py``. Stdlib only.

    python benchmarks/assetops/score_recall_at.py \
        --needles /tmp/aob/bed/needles.jsonl --url http://127.0.0.1:11451 \
        --label single --out /tmp/aob/receipts/recall_at_single.json
"""
from __future__ import annotations

import argparse
import collections
import json
import statistics
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench_shard_recall import _gold_hit  # noqa: E402

DEFAULT_NS = (1, 3, 6, 12, 24, 50, 100, 200)


def _post(url: str, body: dict, timeout: float) -> tuple[dict, float]:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    return data, (time.perf_counter() - t0) * 1000.0


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(p / 100.0 * (len(s) - 1))))]


def _item_sources(item: dict) -> list[str]:
    return [str(item[k]) for k in ("source_id", "document_id") if item.get(k)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--needles", required=True)
    ap.add_argument("--url", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--ns", default=",".join(map(str, DEFAULT_NS)))
    ap.add_argument("--timeout", type=float, default=60.0)
    args = ap.parse_args()

    ns = sorted({int(x) for x in args.ns.split(",") if x})
    depth = min(max(ns), 200)
    needles = [json.loads(l) for l in open(args.needles, encoding="utf-8") if l.strip()]
    base = args.url.rstrip("/")
    rows = []
    for i, nd in enumerate(needles):
        row = {"id": nd["id"], "type": nd["type"], "gold_paths": nd["gold_paths"]}
        try:
            fp, fp_ms = _post(base + "/fingerprint", {
                "query": nd["question"], "max_results": depth,
                "score_floor": 0, "profile": "fast",
            }, args.timeout)
            srcs = [f.get("source") or f.get("path") or "" for f in fp.get("fingerprints", [])]
            rank = next((j + 1 for j, s in enumerate(srcs) if _gold_hit(s, nd["gold_paths"])), None)
            row.update(rank=rank, n_returned=len(srcs), fingerprint_ms=round(fp_ms, 2))
        except Exception as exc:  # noqa: BLE001
            row.update(fingerprint_error=repr(exc)[:200])
        try:
            pk, pk_ms = _post(base + "/context/packet", {
                "query": nd["question"], "ignore_delivered": True,
            }, args.timeout)
            items = (pk.get("verified") or []) + (pk.get("stale_risk") or [])
            row.update(
                packet_found=bool((pk.get("know") or {}).get("found")),
                packet_items=len(items),
                packet_gold=any(_gold_hit(s, nd["gold_paths"]) for it in items for s in _item_sources(it)),
                packet_ms=round(pk_ms, 2),
            )
        except Exception as exc:  # noqa: BLE001
            row.update(packet_error=repr(exc)[:200])
        rows.append(row)
        if (i + 1) % 20 == 0:
            print(f"[{args.label}] {i + 1}/{len(needles)}", flush=True)

    def summarize(sub: list[dict]) -> dict:
        ok = [r for r in sub if "rank" in r]
        pk = [r for r in sub if "packet_ms" in r]
        s = {"n": len(sub), "fingerprint_errors": len(sub) - len(ok),
             "packet_errors": len(sub) - len(pk)}
        for n in ns:
            s[f"recall@{n}"] = round(sum(1 for r in ok if r["rank"] and r["rank"] <= n) / max(1, len(ok)), 4)
        s["mrr"] = round(sum(1.0 / r["rank"] for r in ok if r["rank"]) / max(1, len(ok)), 4)
        lat = [r["fingerprint_ms"] for r in ok]
        s["fingerprint_ms"] = {"p50": round(_pct(lat, 50), 1), "p90": round(_pct(lat, 90), 1),
                               "mean": round(statistics.fmean(lat), 1) if lat else 0.0}
        s["packet_answered"] = round(sum(r["packet_found"] for r in pk) / max(1, len(pk)), 4)
        s["packet_gold_delivered"] = round(sum(r["packet_gold"] for r in pk) / max(1, len(pk)), 4)
        s["packet_items_mean"] = round(statistics.fmean([r["packet_items"] for r in pk]), 2) if pk else 0.0
        plat = [r["packet_ms"] for r in pk]
        s["packet_ms"] = {"p50": round(_pct(plat, 50), 1), "p90": round(_pct(plat, 90), 1),
                          "mean": round(statistics.fmean(plat), 1) if plat else 0.0}
        return s

    by_type = collections.defaultdict(list)
    for r in rows:
        by_type[r["type"]].append(r)
    out = {
        "label": args.label, "url": args.url, "needles": args.needles,
        "ns": ns, "fingerprint_depth": depth,
        "summary": {"all": summarize(rows), **{t: summarize(v) for t, v in sorted(by_type.items())}},
        "rows": rows,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({"label": args.label, **out["summary"]["all"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
