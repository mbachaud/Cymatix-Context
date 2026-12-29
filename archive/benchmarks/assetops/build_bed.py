"""Build a multi-shard retrieval bed from IBM AssetOpsBench data.

AssetOpsBench (https://github.com/IBM/AssetOpsBench) scores whole agent runs
with an LLM judge. Its scores are not retrieval receipts, and it has no gold
document per question. This script reuses only its *data* (sensor series,
work orders, failure modes, failure codes, asset catalog) and writes:

  <out>/corpus/<shard>/...   one text document per entity, grouped so that
                             each top-level folder becomes one shard
  <out>/needles.json         questions, each with the corpus-relative path(s)
                             of the document that holds the answer
  <out>/needles.jsonl        the same questions for bench_shard_recall.py
  <out>/bed_manifest.json    input file hashes, counts and the builder
                             version, so a run can be tied to its inputs

Shards (one per varied source, the layout planned for Context inside Stage):

  telemetry    one document per asset per day: min / max / mean / last of
               every sensor. Raw readings are never one document each.
  maintenance  one document per work order, failure-mode entry and failure
               code.
  catalog      asset profiles and the equipment / sensor catalog.

Input is the ``scenarios_data`` folder of the AssetOpsBench repository
(``src/couchdb/scenarios_data``), read through its ``default/manifest.json``.
The repository ships a small sample there; the full dataset is on Hugging
Face and loads into the same layout.

Stdlib only. Deterministic: same input bytes give the same output bytes.

Usage:
    python benchmarks/assetops/build_bed.py \
        --src /path/to/AssetOpsBench/src/couchdb/scenarios_data \
        --out /tmp/assetops_bed
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path

BUILDER_VERSION = 1


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-") or "x"


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fmt(v: float) -> str:
    return f"{v:.4g}"


class Bed:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.corpus = out / "corpus"
        self.docs: dict[str, str] = {}
        self.needles: list[dict] = []

    def doc(self, rel: str, text: str) -> str:
        if rel in self.docs:
            raise ValueError(f"duplicate document path {rel}")
        self.docs[rel] = text.rstrip() + "\n"
        return rel

    def needle(self, qtype: str, query: str, gold: list[str], answer: str) -> None:
        self.needles.append({
            "name": f"aob_{len(self.needles):04d}",
            "query": query,
            "question_type": qtype,
            "gold_paths": sorted(gold),
            "answer": answer,
        })

    def write(self) -> None:
        for rel, text in sorted(self.docs.items()):
            p = self.corpus / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        (self.out / "needles.json").write_text(
            json.dumps({"needles": self.needles}, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        # Same questions in the shape benchmarks/bench_shard_recall.py reads
        # (question / type / gold_paths), for /fingerprint recall runs.
        with open(self.out / "needles.jsonl", "w", encoding="utf-8", newline="\n") as f:
            for nd in self.needles:
                f.write(json.dumps({
                    "id": nd["name"], "question": nd["query"],
                    "type": nd["question_type"], "gold_paths": nd["gold_paths"],
                }, sort_keys=True) + "\n")


# ── telemetry ────────────────────────────────────────────────────────


def _readings(path: Path) -> tuple[str, list[dict]]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    asset = next((r.get("asset_id") for r in rows if r.get("asset_id")), path.stem)
    return str(asset), rows


def build_telemetry(bed: Bed, path: Path, max_questions: int) -> int:
    asset, rows = _readings(path)
    by_day: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        ts = str(r.get("timestamp") or "")
        if len(ts) < 10:
            continue
        by_day[ts[:10]].append(r)
    n = 0
    days = sorted(by_day)
    # Spread the asset's questions evenly over its days, so a long series
    # does not swamp the question set. Every day still becomes a document.
    step = max(1, -(-len(days) // max_questions)) if max_questions > 0 else 0
    ask_days = set(days[::step]) if step else set()
    for day in days:
        day_rows = sorted(by_day[day], key=lambda r: str(r["timestamp"]))
        sensors = sorted({
            k for r in day_rows for k, v in r.items()
            if k not in ("asset_id", "timestamp") and isinstance(v, (int, float))
            and not isinstance(v, bool)
        })
        lines = [
            f"# {asset} sensor summary for {day}",
            "",
            f"Asset: {asset}. Date: {day}. Readings: {len(day_rows)}, "
            f"from {day_rows[0]['timestamp']} to {day_rows[-1]['timestamp']}.",
            "",
            "| Sensor | Min | Max | Mean | Last |",
            "|---|---|---|---|---|",
        ]
        stats = {}
        for s in sensors:
            vals = [float(r[s]) for r in day_rows if isinstance(r.get(s), (int, float))]
            if not vals:
                continue
            stats[s] = (min(vals), max(vals), statistics.fmean(vals), vals[-1])
            mn, mx, mean, last = stats[s]
            lines.append(f"| {s} | {_fmt(mn)} | {_fmt(mx)} | {_fmt(mean)} | {_fmt(last)} |")
        rel = bed.doc(f"telemetry/{_slug(asset)}/{day}.md", "\n".join(lines))
        n += 1
        # One question per day, on a sensor picked deterministically by day.
        if stats and day in ask_days:
            names = sorted(stats)
            s = names[int(hashlib.sha1(f"{asset}{day}".encode()).hexdigest(), 16) % len(names)]
            bed.needle(
                "telemetry_day",
                f"What was the highest {s} reading on {asset} on {day}?",
                [rel], _fmt(stats[s][1]),
            )
    return n


# ── maintenance ──────────────────────────────────────────────────────


def build_workorders(bed: Bed, path: Path) -> int:
    n = 0
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            wonum = row.get("wonum") or f"row{n}"
            fields = [(k, v) for k, v in row.items() if v not in (None, "")]
            lines = [f"# Work order {wonum}: {row.get('description', '')}", ""]
            lines += [f"- {k}: {v}" for k, v in fields]
            rel = bed.doc(f"maintenance/workorders/{_slug(wonum)}.md", "\n".join(lines))
            n += 1
            asset = row.get("assetnum")
            if asset and row.get("worktype"):
                code = row.get("failurecode") or ""
                what = f"the {code} failure on {asset}" if code else f"{asset}"
                bed.needle(
                    "workorder_lookup",
                    f"Which work order was raised for {what}, and what was its priority and status?",
                    [rel], f"{wonum} priority {row.get('wopriority')} status {row.get('status')}",
                )
    return n


def build_fmea(bed: Bed, path: Path) -> int:
    entries = json.loads(path.read_text(encoding="utf-8"))
    n = 0
    for i, e in enumerate(entries):
        cls = e.get("asset_class") or f"class{i}"
        modes = e.get("failure_modes") or []
        lines = [f"# Failure modes for asset class {cls}", ""]
        lines += [f"- {m}" for m in modes]
        if e.get("source"):
            lines += ["", f"Source: {e['source']}."]
        rel = bed.doc(f"maintenance/fmea/{_slug(cls)}-{i}.md", "\n".join(lines))
        n += 1
        if modes:
            bed.needle("fmea_lookup", f"What failure modes are listed for a {cls}?",
                       [rel], "; ".join(modes))
    return n


def build_failure_codes(bed: Bed, path: Path) -> int:
    n = 0
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            code = row.get("code")
            if not code:
                continue
            rel = bed.doc(f"maintenance/failure-codes/{_slug(code)}.md",
                          f"# Failure code {code}\n\nFailure code {code} means: {row.get('description', '')}.")
            n += 1
            bed.needle("failure_code", f"What does failure code {code} mean?",
                       [rel], row.get("description", ""))
    return n


# ── catalog ──────────────────────────────────────────────────────────


def build_catalog_csv(bed: Bed, path: Path) -> int:
    n = 0
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for i, row in enumerate(rows):
        title = next((row[k] for k in ("asset", "failure_mode", "sensor") if row.get(k)), f"row {i}")
        lines = [f"# {path.stem}: {title}", ""] + [f"- {k}: {v}" for k, v in row.items() if v]
        bed.doc(f"catalog/{_slug(path.stem)}/{_slug(title)}.md", "\n".join(lines))
        n += 1
    return n


def build_asset_profiles(bed: Bed, path: Path) -> int:
    n = 0
    for a in json.loads(path.read_text(encoding="utf-8")):
        num = a.get("assetnum") or a.get("_id") or f"asset{n}"
        lines = [f"# Asset {num}: {a.get('description', '')}", ""]
        for k, v in sorted(a.items()):
            if v in (None, "", []) or k.startswith("_"):
                continue
            lines.append(f"- {k}: {', '.join(map(str, v)) if isinstance(v, list) else v}")
        rel = bed.doc(f"catalog/assets/{_slug(num)}.md", "\n".join(lines))
        n += 1
        if a.get("location"):
            bed.needle("asset_profile", f"Where is asset {num} located and what sensors does it have?",
                       [rel], str(a["location"]))
    return n


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--src", required=True, help="AssetOpsBench src/couchdb/scenarios_data")
    ap.add_argument("--scenario", default="default", help="manifest folder (default: default)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--telemetry-questions", type=int, default=25,
                    help="most telemetry questions per asset (default 25)")
    args = ap.parse_args()

    src = Path(args.src)
    manifest_path = src / args.scenario / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    out = Path(args.out)
    if (out / "corpus").exists():
        raise SystemExit(f"{out}/corpus exists; pick an empty --out")
    bed = Bed(out)

    def files(key):
        v = manifest.get(key)
        return [src / p for p in ([v] if isinstance(v, str) else (v or []))]

    counts: dict[str, int] = defaultdict(int)
    inputs = []
    for p in files("iot") + files("vibration"):
        counts["telemetry_days"] += build_telemetry(bed, p, args.telemetry_questions); inputs.append(p)
    for p in files("workorder"):
        counts["workorders"] += build_workorders(bed, p); inputs.append(p)
    for p in files("failure_mode"):
        counts["fmea_entries"] += build_fmea(bed, p); inputs.append(p)
    for p in files("failure_code"):
        counts["failure_codes"] += build_failure_codes(bed, p); inputs.append(p)
    for p in files("catalog"):
        counts["catalog_rows"] += build_catalog_csv(bed, p); inputs.append(p)
    for p in files("asset"):
        counts["assets"] += build_asset_profiles(bed, p); inputs.append(p)

    bed.write()
    shards = defaultdict(int)
    for rel in bed.docs:
        shards[rel.split("/", 1)[0]] += 1
    qtypes = defaultdict(int)
    for nd in bed.needles:
        qtypes[nd["question_type"]] += 1
    (out / "bed_manifest.json").write_text(json.dumps({
        "builder": "benchmarks/assetops/build_bed.py",
        "builder_version": BUILDER_VERSION,
        "scenario": args.scenario,
        "telemetry_questions": args.telemetry_questions,
        "inputs": {str(p.relative_to(src)): _sha256(p) for p in [manifest_path] + inputs},
        "counts": dict(counts),
        "docs_per_shard": dict(sorted(shards.items())),
        "needles": len(bed.needles),
        "needles_per_type": dict(sorted(qtypes.items())),
        "corpus_sha256": hashlib.sha256(
            "".join(f"{k}\0{bed.docs[k]}" for k in sorted(bed.docs)).encode()
        ).hexdigest(),
    }, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"docs_per_shard": shards, "needles": len(bed.needles)}, default=dict))


if __name__ == "__main__":
    main()
