"""Emit a MuSiQue (answerable, dev) paragraph pool + needle set as files.

MuSiQue (Trivedi et al. 2022; ``musique_ans_v1.0_dev.jsonl`` from the
``bdsaglam/musique`` mirror; CC-BY-4.0 upstream) is 2 to 4 hop questions whose
later hops share few words with the question. Each dev question ships 20
paragraphs (its supporting paragraphs plus distractors).

Open-retrieval form, as in IRCoT-style evaluations: the corpus is the union
of every dev question's paragraphs, de-duplicated on (title, text), and each
question's gold is its ``is_supporting`` paragraphs. Each paragraph is written
as ``<corpus-root>/<shard>/<sha1(title + text)>.txt`` holding the title, a
blank line, then the paragraph text.

Outputs (``benchmarks/dogfood/musique``):
  needles_musique.json, gold_paths_musique.json, needles_musique_meta.json

Usage:
  python scripts/build_musique_corpus.py
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from pathlib import Path

log = logging.getLogger("build_musique_corpus")

PULL = Path(r"F:/Projects/bench_pulls/musique")
SRC = PULL / "musique_ans_v1.0_dev.jsonl"
CORPUS_ROOT = Path(r"F:/Projects/musique/corpus")
TAG = "musique"


def rel_for(title: str, text: str) -> str:
    h = hashlib.sha1(f"{title}\n\n{text}".encode("utf-8")).hexdigest()
    return f"{h[:2]}/{h}.txt"


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    rows = [json.loads(line) for line in SRC.read_text(encoding="utf-8").splitlines() if line.strip()]

    written: set[str] = set()
    needles, gold = [], {}
    hops: Counter = Counter()
    drops = {"unanswerable": 0, "no_supporting": 0}
    for row in rows:
        if row.get("answerable") is False:
            drops["unanswerable"] += 1
            continue
        sup = []
        for p in row["paragraphs"]:
            title, text = p["title"].strip(), p["paragraph_text"].strip()
            rel = rel_for(title, text)
            if rel not in written:
                dest = CORPUS_ROOT / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(f"{title}\n\n{text}".encode("utf-8", errors="replace"))
                written.add(rel)
            if p.get("is_supporting"):
                sup.append(rel)
        if not sup:
            drops["no_supporting"] += 1
            continue
        n_hops = len(row.get("question_decomposition") or [])
        qtype = f"{n_hops}hop" if n_hops else "unknown"
        hops[qtype] += 1
        name = f"{TAG}_{row['id']}"
        needles.append({"name": name, "query": row["question"], "question_type": qtype})
        gold[name] = sorted(set(sup))

    bench = Path("benchmarks/dogfood") / TAG
    bench.mkdir(parents=True, exist_ok=True)
    (bench / f"needles_{TAG}.json").write_text(
        json.dumps({"needles": needles}, indent=1, ensure_ascii=False), encoding="utf-8")
    (bench / f"gold_paths_{TAG}.json").write_text(json.dumps(gold, indent=1), encoding="utf-8")
    pull = PULL / "pull_receipt.json"
    (bench / f"needles_{TAG}_meta.json").write_text(json.dumps({
        "source": "hf:bdsaglam/musique musique_ans_v1.0_dev.jsonl (MuSiQue, CC-BY-4.0 upstream)",
        "pull_receipt": json.loads(pull.read_text()) if pull.exists() else None,
        "corpus_root": str(CORPUS_ROOT),
        "form": "open retrieval: union of all dev paragraphs, de-duplicated on (title, text)",
        "docs": len(written),
        "n_needles": len(needles),
        "needles_by_hops": dict(hops),
        "gold_per_needle_max": max((len(v) for v in gold.values()), default=0),
        "drops": drops,
    }, indent=1), encoding="utf-8")
    log.info("%s: %d paragraphs, %d needles %s, drops %s", TAG, len(written), len(needles),
             dict(hops), drops)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
