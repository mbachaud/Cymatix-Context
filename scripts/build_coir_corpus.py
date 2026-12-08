"""Emit a CoIR dataset (BEIR schema, parquet on Hugging Face) as a bed corpus + needles.

CoIR (Li et al. 2024, ``CoIR-Retrieval/*``) ships each dataset in BEIR form as
parquet: ``corpus`` (``_id``, ``title``, ``text``), ``queries`` and ``test``
qrels (``query-id``, ``corpus-id``, ``score``). Single-corpus sets use
``corpus/``, ``queries/`` and ``data/test-*``; CodeSearchNet and
CodeSearchNet-ccr have one corpus per language under ``<lang>-corpus/``,
``<lang>-queries/`` and ``<lang>-qrels/test-*``, each its own bed (CoIR reports
the language mean).

This converts the pull at ``F:/Projects/bench_pulls/<pull>`` into BEIR JSONL
under ``F:/Projects/bench_pulls/beir/<tag>/`` and runs
``scripts/build_beir_corpus.py`` on it, which writes the corpus to
``F:/Projects/beir/<tag>/corpus`` and the needles and gold to
``benchmarks/dogfood/<tag>`` (same layout and meta as the BEIR beds).

Usage:
  python scripts/build_coir_corpus.py --pull coir_stackoverflow_qa --tag coir_stackoverflow_qa
  python scripts/build_coir_corpus.py --pull coir_codesearchnet --lang python --tag coir_csn_python
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_beir_corpus  # noqa: E402

log = logging.getLogger("build_coir_corpus")

PULLS = Path(r"F:/Projects/bench_pulls")


def _rows(pattern_dir: Path, glob: str) -> list:
    files = sorted(pattern_dir.glob(glob))
    if not files:
        raise FileNotFoundError(f"nothing matches {pattern_dir}/{glob}")
    rows = []
    for f in files:
        rows.extend(pq.read_table(f).to_pylist())
    return rows


def convert(pull: str, lang: str, tag: str) -> Path:
    src = PULLS / pull
    pre = f"{lang}-" if lang else ""
    corpus = _rows(src / f"{pre}corpus", "*.parquet")
    queries = _rows(src / f"{pre}queries", "*.parquet")
    qrels = _rows(src / (f"{pre}qrels" if lang else "data"), "test-*.parquet")
    out = build_beir_corpus.PULL / tag
    (out / "qrels").mkdir(parents=True, exist_ok=True)
    with open(out / "corpus.jsonl", "w", encoding="utf-8") as f:
        for r in corpus:
            f.write(json.dumps({"_id": str(r["_id"]), "title": r.get("title") or "",
                                "text": r.get("text") or ""}, ensure_ascii=False) + "\n")
    with open(out / "queries.jsonl", "w", encoding="utf-8") as f:
        for r in queries:
            f.write(json.dumps({"_id": str(r["_id"]), "text": r.get("text") or ""},
                               ensure_ascii=False) + "\n")
    with open(out / "qrels" / "test.tsv", "w", encoding="utf-8") as f:
        f.write("query-id\tcorpus-id\tscore\n")
        for r in qrels:
            f.write(f"{r['query-id']}\t{r['corpus-id']}\t{int(float(r['score']))}\n")
    receipt = src / "pull_receipt.json"
    (out / "source.json").write_text(json.dumps({
        "pull": pull, "lang": lang or None,
        "pull_receipt": json.loads(receipt.read_text()) if receipt.exists() else None,
        "corpus_rows": len(corpus), "query_rows": len(queries), "test_qrels": len(qrels),
    }, indent=1), encoding="utf-8")
    log.info("%s: corpus %d, queries %d, test qrels %d -> %s", tag, len(corpus), len(queries),
             len(qrels), out)
    return out


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--pull", required=True, help="folder under F:/Projects/bench_pulls")
    ap.add_argument("--lang", default="", help="CodeSearchNet language config prefix")
    ap.add_argument("--tag", required=True)
    args = ap.parse_args(argv)
    convert(args.pull, args.lang, args.tag)
    return build_beir_corpus.main(["--dataset", args.tag, "--tag", args.tag])


if __name__ == "__main__":
    raise SystemExit(main())
