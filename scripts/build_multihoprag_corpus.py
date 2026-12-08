"""Emit the MultiHop-RAG corpus + needle set as files.

MultiHop-RAG (Tang & Yang 2024, ``yixuantt/MultiHopRAG``, ODC-BY) is 609 news
articles and 2,556 queries whose answers need evidence from 2 to 4 articles
(inference, comparison and temporal queries; 301 ``null_query`` items have no
evidence and are dropped, since a retrieval bench cannot score them).

Each article is written as ``<corpus-root>/<shard>/<sha1(url)>.txt`` holding
the title, the source and publication time (temporal and comparison queries
name both), a blank line, then the body. Gold is every evidence article
(matched by URL; all 2,255 scored queries resolve).

Outputs (``benchmarks/dogfood/multihoprag``):
  needles_multihoprag.json, gold_paths_multihoprag.json, needles_multihoprag_meta.json

Usage:
  python scripts/build_multihoprag_corpus.py
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
from collections import Counter
from pathlib import Path

log = logging.getLogger("build_multihoprag_corpus")

PULL = Path(r"F:/Projects/bench_pulls/multihoprag")
CORPUS_ROOT = Path(r"F:/Projects/multihoprag/corpus")
TAG = "multihoprag"


def rel_for_url(url: str) -> str:
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()
    return f"{h[:2]}/{h}.txt"


def _evidence(raw) -> list:
    """The dataset stores evidence_list as a list, or as its Python-literal string."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        return ast.literal_eval(raw)
    return []


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    corpus = json.loads((PULL / "corpus.json").read_text(encoding="utf-8"))
    queries = json.loads((PULL / "MultiHopRAG.json").read_text(encoding="utf-8"))

    rel_of: dict[str, str] = {}
    for doc in corpus:
        rel = rel_for_url(doc["url"])
        header = f"{doc['title'].strip()}\nSource: {doc.get('source', '')}\nPublished: {doc.get('published_at', '')}"
        body = (doc.get("body") or "").strip()
        dest = CORPUS_ROOT / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(f"{header}\n\n{body}".encode("utf-8", errors="replace"))
        rel_of[doc["url"]] = rel

    needles, gold = [], {}
    drops = {"no_evidence": 0, "gold_absent_from_corpus": []}
    types: Counter = Counter()
    for i, q in enumerate(queries):
        ev = _evidence(q.get("evidence_list"))
        if not ev:
            drops["no_evidence"] += 1
            continue
        name = f"{TAG}_{i:04d}"
        rels = sorted({rel_of[e["url"]] for e in ev if e.get("url") in rel_of})
        if not rels:
            drops["gold_absent_from_corpus"].append(name)
            continue
        needles.append({"name": name, "query": q["query"], "question_type": q["question_type"]})
        gold[name] = rels
        types[q["question_type"]] += 1

    bench = Path("benchmarks/dogfood") / TAG
    bench.mkdir(parents=True, exist_ok=True)
    (bench / f"needles_{TAG}.json").write_text(
        json.dumps({"needles": needles}, indent=1, ensure_ascii=False), encoding="utf-8")
    (bench / f"gold_paths_{TAG}.json").write_text(json.dumps(gold, indent=1), encoding="utf-8")
    pull = PULL / "pull_receipt.json"
    (bench / f"needles_{TAG}_meta.json").write_text(json.dumps({
        "source": "hf:yixuantt/MultiHopRAG (ODC-BY) corpus.json + MultiHopRAG.json",
        "pull_receipt": json.loads(pull.read_text()) if pull.exists() else None,
        "corpus_root": str(CORPUS_ROOT),
        "docs": len(rel_of),
        "n_needles": len(needles),
        "needles_by_type": dict(types),
        "gold_per_needle_max": max((len(v) for v in gold.values()), default=0),
        "drops": {k: (len(v) if isinstance(v, list) else v) for k, v in drops.items()},
    }, indent=1), encoding="utf-8")
    log.info("%s: %d docs, %d needles %s, drops %s", TAG, len(rel_of), len(needles), dict(types),
             {k: (len(v) if isinstance(v, list) else v) for k, v in drops.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
