"""Export the tagger's word lists, and record how it reads text and tags documents.

    python scripts/parity/tagger_vectors.py

Writes ``rust/cymatix-core/src/tagger/words.json`` (part of the engine; ``tests/test_parity_tagger_words.py`` keeps it
current), ``rust/cymatix-core/src/provenance.json`` likewise, and ``rust/cymatix-core/tests/data/tagger_vectors.json.gz``.
"""
from __future__ import annotations

import gzip
import json
import os
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
for _name in ("CYMATIX_TAGGER_EXTRA_ENTITIES", "CYMATIX_TAGGER_EXTRA_TERMS"):
    os.environ.pop(_name, None)  # read when the tagger is imported

from cymatix_context import tagger, tagger_rules  # noqa: E402
from cymatix_context.codons import CodonChunker  # noqa: E402
from cymatix_context.context_manager import _tag_pass  # noqa: E402
from cymatix_context.encoding.fragments import RawStrand  # noqa: E402
from cymatix_context.identity import provenance  # noqa: E402
from scripts.parity.build_fixture import NOW  # noqa: E402
from scripts.parity.ingest_check import folder_files  # noqa: E402

CORE = REPO / "rust" / "cymatix-core"
WORDS = CORE / "src" / "tagger" / "words.json"
KINDS = CORE / "src" / "provenance.json"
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
FACTS = ["port", "PORT", "listen", "l\u0131sten", "report", "model", "default_model", "version", "__version__", "path", "file", "directory", "dir", "timeout",
         "Threshold", "max_tokens", "min_x", "limit", "host", "address", "bind", "name", "int", "str", "Optional", "key", "ab", "x", "cache_ttl", "\u00e9t\u00e9",
         "\u0130d", "na\u0131ve", "a\u0301b", "_private", "=", "=", "=", ":", ":", " = ", " : ", "\x1c=", "\"", "'", "8080", "11437", "\u0663\u0664", "30s", "30days", "1.5",
         "1.5GB", "true", "False", "gemma4:e4b", "\"qwen3:8b\"", "v1.2.3b4", "0.400.00b", "127.0.0.1", "localhost", "C:\\work\\a b.txt", "/etc/hosts",
         "https://example.com/a?b=1,2", "http://x", "\u0131s\u0131", "\u017fecret", "\u212aelvin", "a.b,", "None", "def", "class ", "async def ", "function ", "const ", "export ",
         "self", "main", "fooBar", "FooBar", "FooBarB", "X-Origin", "\n", "\n", "\n", "\n  ", " ", " ", " ", ", ", ";", "(", ")", "redis", "sqlite", "pytest"]
INTENTS = [
    "The timeout is thirty seconds here.", "retries = 5 for this one", "say x: \"quoted\" words", "Create  Table users now", "the schema of it all", "preschema words only",
    "It runs when asked to do so", "The gate condition is met now", "First step in a row of them", "a pipeline of many parts here", "It shows how to do that", "It computes the sum of both",
    "There are 5 of them in here", "There are x5 of them in here", "It depends on nothing else", "This calls another one there", "Nothing to say about that", "count\u0301 = true for this",
    "short", "", "   ", "the index\u0301 of it all", "f\u0131x = TRUE of this", "a = 1",
]
SYNONYMS = {"cache": ["redis", "TTL"], "Auth": ["jwt", "redis"], "db": ["sqlite"]}
PATHS = [None, "", "/srv/app/cache.py", "C:\\work\\My-App\\user_store.ts", "notes/readme.md", "a/b/", "single.py", "/x/config.toml", "/x/results/run.json", "/var/logs/a.txt",
         "/x/y/page.HTML?v=1#top", "/x/y/noext", "/x/y.d/.env", "/x/y/table.csv", "agent:one", "__init__.py", "/deep/__tests__/claim_types-handler.py", "/x/a.tar.gz", "/x/y/movie.mp4/",
         "/x/\u00dcn\u0130t/b.py", "https://example.com/docs/guide", "//", "/x/y/a.", "/x/y/..md", "/x/./b.sql/."]
METADATA: List[Dict[str, Any]] = [
    {}, {"path": "/srv/app/cache.py", "source_id": "/srv/app/cache.py"}, {"domains": ["Redis", " new ", "", "redis", 5, None, 1.5, True]},
    {"entities": ["ada lovelace", "Zed"], "key_values": ["Port=1", "port=1", "port=1"]}, {"domains": "ab", "entities": {"k": 1}}, {"domains": [], "entities": None, "key_values": 0},
    {"support_span": "here"}, {"support_span": 0, "line_start": 1, "line_end": None, "page": 0}, {"line_start": 3, "line_end": 9, "page": 2}, {"page_start": 1, "page_end": "x"},
    {"char_start": 0, "char_end": 5}, {"byte_start": 0, "byte_end": 5}, {"start_ms": 0, "end_ms": 5}, {"start_s": 0.5, "end_s": 1e22}, {"start_ts": True, "end_ts": [1, "a"]},
    {"repo_root": "/srv", "mtime": "12.5", "content_hash": 5, "observed_at": 1700000000}, {"mtime": "x", "observed_at": "", "last_verified_at": True}, {"mtime": [1], "observed_at": 0},
    {"observed_at": 5.5, "last_verified_at": " 1_0 "}, {"source_kind": " Python "}, {"source_kind": "Weird"}, {"source_kind": " "}, {"source_kind": 0},
    {"volatility_class": " HOT ", "authority_class": "Derived"}, {"volatility_class": 0, "authority_class": ""}, {"nested": {"b": [1, None], "a": "\u00e9"}, "domains": ["zeta"]},
]
CONTENT_TYPES = ["text", "code", "markdown", " Log ", "conversation", "patch", "", " ", "unheard-of", "Transcript", "pdf"]
GAPS = [" "] * 14 + ["", "", "\n", "\n\n", "\n \t\n", ". ", ". ", "! ", "? ", ".\" ", ".) ", "...", ", ", "\x1c", "\u00a0", "\u2003", "\r\n"]


def words() -> Dict[str, Any]:
    r = tagger_rules
    lists = {"abbreviations": r._ABBREVIATIONS, "not_entity": r._NOT_ENTITY, "connectors": r._CONNECTORS, "determiners": r._DETERMINERS,
             "chunk_break": r._CHUNK_BREAK, "openers": r._OPENERS, "org_suffixes": r._ORG_SUFFIXES}
    t = tagger
    lists.update(topics=t._TECH_TERMS, skipped_keys=t._KV_SKIP_KEYS, type_names=t._KV_TYPE_ANNOTATION_NAMES, mail_headers=t._EMAIL_HEADER_DENYLIST,
                 stop_words=t.STOP_WORDS_SMALL)
    return {**{name: sorted(x) for name, x in lists.items()}, "entities": tagger._PROJECT_ENTITIES}


def words_json() -> str:
    return json.dumps(words(), indent=1, ensure_ascii=False) + "\n"


def kinds_json() -> str:
    p = provenance
    kinds = {"by_extension": p.EXT_TO_KIND, "by_content_type": p.CONTENT_TYPE_TO_KIND, "volatility": p.KIND_TO_VOLATILITY, "authority": p.KIND_TO_AUTHORITY,
             "benchmark_paths": p._BENCHMARK_PATH_HINTS, "log_paths": p._LOG_PATH_HINTS}
    return json.dumps(kinds, indent=1, ensure_ascii=False) + "\n"


def noise(rng: random.Random) -> str:
    return "".join(rng.choice(PIECES) + rng.choice(GAPS) for _ in range(rng.randrange(1, 60)))


def reading(nlp: tagger_rules.RuleNlp, text: str) -> List[Any]:
    doc = nlp(text)
    return [text, [[s.text, s.start, s.end] for s in doc.sents], [[e.text, e.label_, e.start, e.end] for e in doc.ents],
            [[c.text, c.root.text] for c in doc.noun_chunks]]


def tagged(tag: tagger.CpuTagger, text: str, content_type: str = "text", path: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None,
           index: int = 0, fragment: bool = False, total: int = 1) -> List[Any]:
    """``[what goes in, the document]``, or why Python refuses."""
    strand = RawStrand(content=text, content_type=content_type, sequence_index=index, is_fragment=fragment)
    asked = [text, content_type, path, metadata, index, fragment, total]
    # The span reads the number of strands, so the others have to be there.
    strands = [strand] + [RawStrand(content="", content_type=content_type, sequence_index=0, is_fragment=False)] * (total - 1)
    try:
        gene = _tag_pass(strands, content_type=content_type, metadata=metadata, source_path=path, tagger=tag, ribosome=None)[0][1]
    except TypeError as exc:
        return [asked, str(exc)]
    row = gene.model_dump(mode="json")
    del row["content"]
    return [asked, row]


def documents(texts: List[str], files: Dict[str, str], rng: random.Random) -> List[Any]:
    tag = tagger.CpuTagger(synonym_map=SYNONYMS, tagger_impl="rules")
    rows = []
    for name, text in files.items():
        for kind in ("text", "code"):
            strands = CodonChunker().chunk(text, content_type=kind, metadata={"path": name})
            for s in strands[:6]:
                path = f"/srv/files/{name}" if (s.sequence_index + len(kind)) % 2 else None
                rows.append(tagged(tag, s.content, kind, path, {"path": path} if path else None, s.sequence_index, s.is_fragment, len(strands)))
    rows += [tagged(tag, t, kind) for t in [*texts, *INTENTS] for kind in ("text", "code")]
    for _ in range(1500):
        text = "".join(rng.choice(FACTS) for _ in range(rng.randrange(1, 70)))
        rows.append(tagged(tag, text, rng.choice(["text", "code"])))
    for extra in ('"""\n  A docstring that says it all.  \nMore.\n"""\nx = 1\n', "a = '''Single quotes say it here'''", "'''No space before these quotes'''", '"""short"""\nThen a sentence.',
                  "word " * 12_000 + "FooBar redis", "x" * 60_000, "Ada met Bob. " * 60, "k" * 250 + "=v", "a_key=" + "v" * 194, "a_key=" + "v" * 193):
        rows += [tagged(tag, extra, kind) for kind in ("text", "code")]
    short = "Ada Lovelace set redis port = 6379. It was fine that day, she said."
    rows += [tagged(tag, short, "code", path) for path in PATHS]
    rows += [tagged(tag, short, t, path, m) for t in CONTENT_TYPES for path in PATHS[:12] for m in (None, {"source_kind": "log"})]
    rows += [tagged(tag, short, "text", path, m, 1, fragment, total) for m in METADATA for path in (None, "/x/a.py") for fragment, total in ((False, 1), (True, 1), (True, 3))]
    rows += [tagged(tag, short, "text", None, {key: 5}) for key in ("domains", "entities", "key_values")]
    return rows


def main() -> int:
    os.environ["CYMATIX_TEST_NOW"] = str(int(NOW))
    WORDS.write_text(words_json(), encoding="utf-8", newline="\n")
    KINDS.write_text(kinds_json(), encoding="utf-8", newline="\n")
    rng = random.Random(5)
    files = {n: d if isinstance(d, str) else d.decode("utf-8", errors="replace") for n, d in folder_files().items()}
    texts = [*EDGES, *(t[:8000] for t in files.values()), *(noise(rng) for _ in range(1500))]
    nlp = tagger_rules.RuleNlp()
    parts: Dict[str, Any] = {"plain": [reading(nlp, t) for t in texts], "synonyms": SYNONYMS,
                             "documents": documents(EDGES + texts[-300:], files, rng)}
    os.environ.update(CYMATIX_TAGGER_EXTRA_ENTITIES=EXTRA)
    tagger._extend_vocabulary_from_env()
    nlp = tagger_rules.RuleNlp()
    parts["extra"] = {"entities": EXTRA, "rows": [reading(nlp, t) for t in EDGES]}
    with open(OUT, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as fh:
        fh.write(json.dumps(parts).encode("utf-8"))
    print(len(parts["plain"]), "texts,", len(parts["documents"]), "documents,", OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
