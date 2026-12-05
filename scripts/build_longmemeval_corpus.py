"""Emit LongMemEval-S as one bed corpus per question (standard protocol).

LongMemEval (Wu et al. 2024, ``xiaowu0162/longmemeval-cleaned``, MIT) asks
500 questions about long chat histories. In the ``_S`` setting each question
has its own haystack of ~48 sessions (19,195 distinct sessions overall), and
the standard protocol searches only that question's haystack. So every
question is its own bed: ``<base>/<qid>/corpus``, built through the on-demand
``longmemeval_s_<qid>`` profile of ``scripts/build_fixture_matrix.py``.

Each session is written as ``<qid>/corpus/<shard>/<safe session id>.txt``
holding the session id and date, a blank line, then one ``role: content`` line
per turn. Gold is the question's ``answer_session_ids``. The 30 abstention
questions (``*_abs``; their answer is that the history does not say) and any
question without answer sessions are skipped, as in the retrieval evaluation.

Outputs:
  <base>/<qid>/corpus/...                                session files
  <base>/<qid>/bench/needles_longmemeval_s_<qid>.json     one needle
  <base>/<qid>/bench/gold_paths_longmemeval_s_<qid>.json
  benchmarks/dogfood/longmemeval_s/questions.json         the scored question ids, in order
  benchmarks/dogfood/longmemeval_s/needles_longmemeval_s_meta.json

Usage:
  python scripts/build_longmemeval_corpus.py
"""
from __future__ import annotations

import json
import logging
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_beir_corpus import rel_path  # noqa: E402

log = logging.getLogger("build_longmemeval_corpus")

PULL = Path(r"F:/Projects/bench_pulls/longmemeval")
SRC = PULL / "longmemeval_s_cleaned.json"
BASE = Path(r"F:/Projects/longmemeval/s")
BENCH = Path("benchmarks/dogfood/longmemeval_s")


def session_text(sid: str, date: str, turns: list) -> str:
    lines = [f"Session {sid}", f"Date: {date}", ""]
    for t in turns:
        lines.append(f"{t.get('role', '')}: {(t.get('content') or '').strip()}")
    return "\n".join(lines)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    data = json.loads(SRC.read_text(encoding="utf-8"))
    scored, types = [], Counter()
    drops = {"abstention": 0, "no_answer_sessions": 0, "answer_session_missing": []}
    for q in data:
        qid = q["question_id"]
        if qid.endswith("_abs"):
            drops["abstention"] += 1
            continue
        if not q.get("answer_session_ids"):
            drops["no_answer_sessions"] += 1
            continue
        corpus = BASE / qid / "corpus"
        rel_of = {}
        for sid, date, turns in zip(q["haystack_session_ids"], q["haystack_dates"],
                                    q["haystack_sessions"]):
            rel = rel_path(sid)
            dest = corpus / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(session_text(sid, date, turns).encode("utf-8", errors="replace"))
            rel_of[sid] = rel
        gold = sorted({rel_of[s] for s in q["answer_session_ids"] if s in rel_of})
        if not gold:
            drops["answer_session_missing"].append(qid)
            continue
        tag = f"longmemeval_s_{qid}"
        bench = BASE / qid / "bench"
        bench.mkdir(parents=True, exist_ok=True)
        needle = {"name": tag, "query": q["question"], "question_type": q["question_type"]}
        (bench / f"needles_{tag}.json").write_text(
            json.dumps({"needles": [needle]}, indent=1, ensure_ascii=False), encoding="utf-8")
        (bench / f"gold_paths_{tag}.json").write_text(json.dumps({tag: gold}, indent=1), encoding="utf-8")
        scored.append(qid)
        types[q["question_type"]] += 1

    BENCH.mkdir(parents=True, exist_ok=True)
    (BENCH / "questions.json").write_text(json.dumps(scored, indent=1), encoding="utf-8")
    pull = PULL / "pull_receipt.json"
    (BENCH / "needles_longmemeval_s_meta.json").write_text(json.dumps({
        "source": "hf:xiaowu0162/longmemeval-cleaned longmemeval_s_cleaned.json (MIT)",
        "pull_receipt": json.loads(pull.read_text()) if pull.exists() else None,
        "protocol": "standard: one bed per question over its own haystack",
        "base": str(BASE),
        "n_questions_scored": len(scored),
        "by_type": dict(types),
        "drops": {k: (len(v) if isinstance(v, list) else v) for k, v in drops.items()},
    }, indent=1), encoding="utf-8")
    log.info("longmemeval_s: %d questions scored %s, drops %s", len(scored), dict(types),
             {k: (len(v) if isinstance(v, list) else v) for k, v in drops.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
