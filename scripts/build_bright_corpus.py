"""Emit one BRIGHT domain's corpus + needle set as files.

BRIGHT (Su et al. 2024, ``xlangai/BRIGHT``, CC-BY-4.0) is reasoning-intensive
retrieval: queries share few words with their gold documents. It ships 12
domains, each its own corpus (``documents/<domain>-*.parquet``: ``id``,
``content``) and question set (``examples/<domain>-*.parquet``: ``id``,
``query``, ``gold_ids``, ``excluded_ids``, ...). The standard protocol scores
each domain separately, so each domain is its own bed here.

Every document is written as ``<corpus-root>/<shard>/<safe_id>.txt`` with the
same layout as ``scripts/build_beir_corpus.py`` (sha1-prefix shard dirs,
unsafe ids hashed). Documents are short passages (median ~300 characters on
biology, 15% under 50 bytes), so the bed profile keeps everything non-empty
(``min_file_bytes`` 1, as for BEIR).

BRIGHT's official scorer removes each question's ``excluded_ids`` from the
ranking before scoring; they are recorded per needle in
``excluded_<tag>.json`` for a scorer that applies the same rule. The retrieval
board's delivered/recall numbers do not remove them.

Outputs (``benchmarks/dogfood/<tag>``, tag = ``bright_<domain>``):
  needles_<tag>.json, gold_paths_<tag>.json, excluded_<tag>.json, needles_<tag>_meta.json

Usage:
  python scripts/build_bright_corpus.py --domain biology
  python scripts/build_bright_corpus.py --domain all
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_beir_corpus import rel_path  # noqa: E402

log = logging.getLogger("build_bright_corpus")

PULL = Path(r"F:/Projects/bench_pulls/bright")
CORPUS_BASE = Path(r"F:/Projects/bright")
DOMAINS = ("biology", "earth_science", "economics", "psychology", "robotics", "stackoverflow",
           "sustainable_living", "leetcode", "pony", "aops", "theoremqa_questions",
           "theoremqa_theorems")


def _table(kind: str, domain: str):
    files = sorted((PULL / kind).glob(f"{domain}-*.parquet"))
    if not files:
        raise FileNotFoundError(f"no {kind} parquet for {domain} under {PULL / kind}")
    rows = []
    for f in files:
        rows.extend(pq.read_table(f).to_pylist())
    return rows


def build(domain: str) -> dict:
    tag = f"bright_{domain}"
    corpus_root = CORPUS_BASE / tag / "corpus"
    bench = Path("benchmarks/dogfood") / tag

    rel_of: dict[str, str] = {}
    empty = 0
    for row in _table("documents", domain):
        doc_id = str(row["id"])
        data = (row.get("content") or "").encode("utf-8", errors="replace")
        rel = rel_path(doc_id)
        dest = corpus_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        rel_of[doc_id] = rel
        if not data.strip():
            empty += 1

    needles, gold, excluded = [], {}, {}
    drops = {"no_gold": [], "gold_absent_from_corpus": []}
    for ex in _table("examples", domain):
        name = f"{tag}_{ex['id']}"
        gids = [str(g) for g in (ex.get("gold_ids") or [])]
        if not gids:
            drops["no_gold"].append(name)
            continue
        rels = sorted({rel_of[g] for g in gids if g in rel_of})
        if not rels:
            drops["gold_absent_from_corpus"].append(name)
            continue
        needles.append({"name": name, "query": ex["query"], "question_type": tag})
        gold[name] = rels
        ex_ids = [str(g) for g in (ex.get("excluded_ids") or []) if str(g) != "N/A"]
        excl = sorted({rel_of[g] for g in ex_ids if g in rel_of})
        if excl:
            excluded[name] = excl

    bench.mkdir(parents=True, exist_ok=True)
    (bench / f"needles_{tag}.json").write_text(
        json.dumps({"needles": needles}, indent=1, ensure_ascii=False), encoding="utf-8")
    (bench / f"gold_paths_{tag}.json").write_text(json.dumps(gold, indent=1), encoding="utf-8")
    (bench / f"excluded_{tag}.json").write_text(json.dumps(excluded, indent=1), encoding="utf-8")
    meta = {
        "source": "hf:xlangai/BRIGHT (CC-BY-4.0) documents/ + examples/, domain " + domain,
        "pull_receipt": json.loads((PULL / "pull_receipt.json").read_text())
        if (PULL / "pull_receipt.json").exists() else None,
        "corpus_root": str(corpus_root),
        "docs": len(rel_of),
        "docs_empty": empty,
        "n_needles": len(needles),
        "gold_per_needle_max": max((len(v) for v in gold.values()), default=0),
        "needles_with_excluded_ids": len(excluded),
        "drops": {k: len(v) for k, v in drops.items()},
        "drop_names": {k: v for k, v in drops.items() if v},
    }
    (bench / f"needles_{tag}_meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    log.info("%s: %d docs (%d empty), %d needles, drops %s", tag, len(rel_of), empty,
             len(needles), meta["drops"])
    return meta


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--domain", required=True, help="a BRIGHT domain, or 'all'")
    args = ap.parse_args(argv)
    for d in (DOMAINS if args.domain == "all" else (args.domain,)):
        build(d)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
