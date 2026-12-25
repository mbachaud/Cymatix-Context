"""Export the rules tagger's word lists, and record how it reads text.

    python scripts/parity/tagger_vectors.py

Writes ``rust/cymatix-core/src/tagger/words.json`` (part of the engine; ``tests/test_parity_tagger_words.py`` keeps it
current) and ``rust/cymatix-core/tests/data/tagger_vectors.json.gz``.
"""
from __future__ import annotations

import gzip
import json
import os
import random
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
for _name in ("CYMATIX_TAGGER_EXTRA_ENTITIES", "CYMATIX_TAGGER_EXTRA_TERMS"):
    os.environ.pop(_name, None)  # read when the tagger is imported

from cymatix_context import tagger, tagger_rules  # noqa: E402
from scripts.parity.ingest_check import folder_files  # noqa: E402

CORE = REPO / "rust" / "cymatix-core"
WORDS = CORE / "src" / "tagger" / "words.json"
OUT = CORE / "tests" / "data" / "tagger_vectors.json.gz"

EXTRA = " PRODUCT:Acme App, org : Acme ,GPE:Rust Belt,nolabel,:x,y:, ORG:FTS5,PRODUCT:Acme App Pro,LOC:a:b,ORG:C++,"
EDGES: List[str] = [
    "", " ", "\n\n", ".", "...", "A", "a", "I.", "Mr. Smith met Dr. Jones. They spoke.", "J. Doe left. K. Roe stayed.",
    "He said \"stop.\" Then left. (Really?) [Yes!] 'No.' OK", "It costs 3. 40 people came. 5.5 is a number.", "Ends... Then more?! Yes.",
    "See e.g. The Book. In the U.S. Army. At 5 p.m. Monday.", "Bank of America and Wells Fargo and Bank of", "Bank & Trust of the West",
    "Then Ada Lovelace Grace Hopper Alan Turing Edsger Dijkstra spoke.", "One Two of Three Four de Five Six of Seven Eight",
    "Budget rose. The team saw it.", "Budget rose. The Budget team saw it.", "Redis is fast. redis is small.", "NASA flew. IBM Corp sold. A1 B.",
    "However Of The People", "Then of Rome", "However Rome fell. however", "naver labs built SPLADE and SPLADEx, xSPLADE, 9SPLADE, SPLADE9.",
    "The Anthropic Research Group used Cymatix Context Engine", "cymatix.toml and genome.db.bak and genome.db", "The big red shiny new fast car stops",
    "report shows a loss of the main bank account", "the\n\nend of the\nroad", "my_var-name o'clock x.y a&b _lead trail_", "\u00c9mile Zola wrote. \u00c9t\u00e9 came.",
    "\u5317\u4eac\u3002 Beijing. \U0001f9ed Compass! X", "a.\x1cB c.\u00a0D e.\u3000F g.\u200bH i.\x85J", "one\n\x1f\ntwo\n \t\n\x0bthree",
    "x" * 30 + ". Then", "aaaaaaaaaaaaaaaaaaaaaaaa.b. Then", "1.b. Then mr. X", "Acme App Pro sells Acme App to Acme in the Rust Belt. C++ a:b", "no\u0301. Then", "word.\n",
]
PIECES = ["the", "a", "of", "and", "&", "Bank", "Ada", "Lovelace", "IBM", "FTS5", "fts5", "Naver Labs", "Inc.", "Corp", "Mr.", "U.S.", "e.g.",
          "then", "Then", "However", "report", "Report", "loss", "is", "I", "I'm", "x", "Q3", "42", "3.14", "A&B", "don't", "snake_case", "kebab-case",
          "\u00e9t\u00e9", "\u00c9cole", "\u5317", "\u00bd", "\u0301", "\U0001f9ed", "cymatix.toml", "ColBERT", "University", "-", "'", "\"", "(", ")", "[", "]", ":", "/", "_"]
GAPS = [" "] * 14 + ["", "", "\n", "\n\n", "\n \t\n", ". ", ". ", "! ", "? ", ".\" ", ".) ", "...", ", ", "\x1c", "\u00a0", "\u2003", "\r\n"]


def words() -> Dict[str, Any]:
    r = tagger_rules
    lists = {"abbreviations": r._ABBREVIATIONS, "not_entity": r._NOT_ENTITY, "connectors": r._CONNECTORS, "determiners": r._DETERMINERS,
             "chunk_break": r._CHUNK_BREAK, "openers": r._OPENERS, "org_suffixes": r._ORG_SUFFIXES}
    return {**{name: sorted(x) for name, x in lists.items()}, "entities": tagger._PROJECT_ENTITIES}


def words_json() -> str:
    return json.dumps(words(), indent=1, ensure_ascii=False) + "\n"


def noise(rng: random.Random) -> str:
    return "".join(rng.choice(PIECES) + rng.choice(GAPS) for _ in range(rng.randrange(1, 60)))


def reading(nlp: tagger_rules.RuleNlp, text: str) -> List[Any]:
    doc = nlp(text)
    return [text, [[s.text, s.start, s.end] for s in doc.sents], [[e.text, e.label_, e.start, e.end] for e in doc.ents],
            [[c.text, c.root.text] for c in doc.noun_chunks]]


def main() -> int:
    WORDS.write_text(words_json(), encoding="utf-8", newline="\n")
    rng = random.Random(5)
    files = [d if isinstance(d, str) else d.decode("utf-8", errors="replace") for d in folder_files().values()]
    texts = [*EDGES, *(t[:8000] for t in files), *(noise(rng) for _ in range(1500))]
    nlp = tagger_rules.RuleNlp()
    parts: Dict[str, Any] = {"plain": [reading(nlp, t) for t in texts]}
    os.environ.update(CYMATIX_TAGGER_EXTRA_ENTITIES=EXTRA)
    tagger._extend_vocabulary_from_env()
    nlp = tagger_rules.RuleNlp()
    parts["extra"] = {"entities": EXTRA, "rows": [reading(nlp, t) for t in EDGES]}
    with open(OUT, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as fh:
        fh.write(json.dumps(parts).encode("utf-8"))
    print(len(parts["plain"]), "texts,", OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
