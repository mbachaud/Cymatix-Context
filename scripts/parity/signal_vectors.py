"""Record how Python classifies queries and which terms it takes from them.

    python scripts/parity/signal_vectors.py    # writes rust/cymatix-core/tests/data/

The recorded answers cover the fixture's questions. These add wording at the
edges of each rule: word boundaries, limits, other scripts, odd session hints.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.accel import extract_query_signals  # noqa: E402
from cymatix_context.context_manager import CymatixContextManager  # noqa: E402
from cymatix_context.knowledge_store import file_tokens, path_tokens  # noqa: E402
from cymatix_context.retrieval.query_classifier import (  # noqa: E402
    VALID_QUERY_CLASSES, classify_query, resolve_decoder_mode)
from cymatix_context.retrieval.query_title import query_title_terms, search_terms  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "signal_vectors.json"

BODY = "\n".join(f"line {i} alpha{i} beta{i} gamma{i} delta{i}" for i in range(12))

QUERIES: List[str] = [
    "", " ", "?", "a", "the", "cache", "Cache!", "what", "what?", "What is it", "  who  owns this", "which: port",
    "what " + "word " * 13, "what " + "word " * 14, "whatever is this", "what's the port",
    "calculate", "calculate it", "recalculate the sum", "sum total", "subtotal and sums", "calculate-total",
    "total_cost sum", "a+b", "a + b - c", "5 % of 20", "well-known", "critical path", "critical  path", "critical path + x",
    "étotal", "totalé sum", "total\u0301 sum", "sum² total", "الtotal sum",
    "how do i deploy", "how to deploy", "steps", "footsteps", "walk me through it", "How  to", "somehow to",
    "first this and then that", "because", "compare a", "a vs b", "a vs. b", "vs", "after that",
    "between a and b", "between a or b", "Between A AND B", "in-between a and b", "inbetween a and b",
    "between  a\tand\nb", "between a and", "between a, b and c", "_between a and b", "ébetween a and b",
    "word " * 25, "word " * 26, "x" * 1995 + " and then more", "x" * 1980 + " because more", "é" * 1999 + " sum total",
    "ProfileCache.evictStale() in src/lib/cache_store.py", "foo_bar/baz-qux", "--flag", "a/b/c", "classes", "class",
    "policies", "ties", "status", "bus", "glass", "axes", "ies", "is", "logs log", "server's port", "K8s İstanbul Ångström",
    "naïve café résumé", "日本語 テスト cache", "Kelvin K sign", "ſecret", "one two three four five six seven eight",
    "dup dup dup dup dup dup other", "x_y__z--w//v", "under_score_", "/lead/ing", "UPPER lower MiXeD",
    "Title line about cache eviction\n" + BODY, "Title line about cache eviction\n\n   \n", "\n\nLate title cache eviction bug\n" + BODY,
    "short\n" + BODY, "Title line about cache eviction\r\n" + BODY.replace("\n", "\r\n"),
    "Title line about cache eviction\x0b" + BODY, " ".join(f"word{i}" for i in range(20)) + "\n" + BODY,
    "alpha1 beta1 gamma1 not in the body\nalpha1 beta1 gamma1", "ab abc abcd a_b 123 12", "the and for that this with",
]

# First lines that are titles, paragraphs, or sentences spoken to the reader.
FIRST_LINES: List[str] = [
    "I will use the programming language pony.", "I\u2019m writing a cache eviction parser.", "PLEASE, write cache eviction code. ",
    "Hello! cache eviction breaks today.", "You are an experienced cache engineer...", "We're seeing cache eviction bugs.",
    "I keep getting cache eviction errors", "Please support cache eviction rows!", "I/O error in cache eviction.",
    "Your cache eviction breaks startup.", "\u0130 cache eviction parser breaks.", "cache eviction parser breaks startup.",
    "cache eviction parser" + " a" * 17, "cache eviction parser" + " a" * 18, "cache eviction parser" + "\u00a0a" * 18,
]

PATHS: List[Any] = [
    "", "src/billing/ledger.py", "F:/Projects/cymatix-context/cymatix_context/config.py",
    "F:\\SteamLibrary\\steamapps\\common\\Hades II\\content\\maps.lua", "http://host.example/a/b?c=d&e=f#g",
    "README.md", "a.b.c", "__init__.py", "dir/.hidden", "x", "-lead-/_under_", "Été/Straße.TXT", "no_ext/file",
    "trailing/", "trailing\\", "a b (1) [2] {3}.txt", "one,two;three:four", "/", "//", "C:", "file.tar.gz", "İ/Ⅷ.md",
]

SESSION_HINTS: List[Any] = [
    None, {}, "not a dict", 3, [], ["a"], {"active_project": "orbit"}, {"active_project": None}, {"active_project": 1234},
    {"active_project": True}, {"active_files": ["src/billing/ledger.py", "cache/ttl.md"]}, {"active_files": None},
    {"active_files": "ledger"}, {"active_files": 5, "active_project": "orbit"}, {"active_files": {"first.py": 1}},
    {"active_projects": ["orbit", "deploy-tools", None, 77, 1.5]}, {"active_files": [["nested/one.py", "two"]]},
    {"active_project": "deploy", "active_files": ["DEPLOY/steps.md"]}, {"other": 1},
]


class _NoModel:
    """What signal preparation needs of a manager when no LLM is set up."""
    _expand_query_intent = staticmethod(lambda query: query)
    _extract_query_signals = staticmethod(extract_query_signals)


def with_hint(hint: Any) -> List[str]:
    return CymatixContextManager._prepare_query_signals(_NoModel(), "deploy steps", session_context=hint)[2]


def main() -> int:
    questions = [(json.loads(line)["body"] or {}).get("query") for line in
                 (REPO / "tests" / "parity" / "queries.jsonl").read_text(encoding="utf-8").splitlines()]
    titled = [line + "\n" + BODY for line in FIRST_LINES]
    queries = list(dict.fromkeys(QUERIES + titled + [q for q in questions if isinstance(q, str)]))
    rows: List[Dict[str, Any]] = []
    for q in queries:
        c = classify_query(q)
        domains, entities = extract_query_signals(q)
        terms = search_terms(q)
        rows.append({
            "query": q, "cls": c.cls, "cap": c.assembly_max_genes_cap, "decoder": c.decoder_mode,
            "signals": c.signals_matched, "reason": c.reason, "domains": domains, "entities": entities,
            "search_terms": terms, "title_terms": query_title_terms(q, terms, 24),
        })
    word = re.compile(r"\w")
    starts, inside = [], False
    for code in range(sys.maxunicode + 1):
        now = bool(word.match(chr(code)))
        if now != inside:
            starts.append(code)
            inside = now
    parts = {
        "queries": rows,
        "paths": [[p, sorted(path_tokens(p)), sorted(file_tokens(p))] for p in PATHS],
        "session_hints": [[h, with_hint(h)] for h in SESSION_HINTS],
        "decoder_modes": [[c, m, resolve_decoder_mode(c, m)] for c in (*VALID_QUERY_CLASSES, "poem")
                          for m in ("generic", "small_moe", "frontier", "huge")],
        # Where "is a word character" flips, from code point 0 on.
        "word_edges": [starts],
    }
    OUT.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: [\n" + ",\n".join(json.dumps(v) for v in rows) + "\n]"
                                      for k, rows in parts.items()) + "\n}\n", encoding="utf-8", newline="\n")
    classes = {c: sum(r["cls"] == c for r in rows) for c in VALID_QUERY_CLASSES}
    print(classes, sum(bool(r["title_terms"]) for r in rows), "titles,", OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
