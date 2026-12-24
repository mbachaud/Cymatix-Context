"""Export the decoder prompts, and record Python's text assembly on odd input.

    python scripts/parity/assemble_vectors.py

Writes ``rust/cymatix-core/src/prompts.json`` (part of the engine) and
``rust/cymatix-core/tests/data/assemble_vectors.json``.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context import context_manager as cm  # noqa: E402
from cymatix_context.companions import rank_companions  # noqa: E402
from cymatix_context.encoding.legibility import compute_score_stats, format_gene_header  # noqa: E402
from cymatix_context.encoding.splice_trim import compress_text  # noqa: E402
from cymatix_context.schemas import Gene  # noqa: E402

CORE = REPO / "rust" / "cymatix-core"

LINES = ["The cache drops old entries.", "", "   indented policy line", "ünïcode Straße ΣΑΣ", "日本語 の 行", "👩‍👩‍👧 family",
         "port=8080", "TTL is 30 seconds", "\tretry_after: 5", "x" * 300, "plain words without the term"]


def trims(rng: random.Random) -> list:
    rows = []
    for _ in range(120):
        text = rng.choice(["\n", "\r\n", "\u2028"]).join(rng.choice(LINES) for _ in range(rng.randint(1, 30)))
        target = rng.choice([1, 7, 20, 31, 100, 280, 500])
        terms = rng.sample(["cache", "ttl", "straße", "family", "ab", "", "行 の", "retry_after", "nowhere"], rng.randint(0, 5))
        rows.append([text, target, terms, compress_text(text, target_chars=target, query_terms=terms)])
    return rows


MARKUP = [
    "", "plain < text", "<GENE>", "< gene >", "</ GENE>", "<GENES>", "<gene_x>", "<GENE-1", "<document src>", "<Expressed_Context>",
    "<expreſſed_context>", "<cymatix:no_match/>", "< / cymatix:x", "<cymatıx:x", "<cymatix :", "<\u00a0DOCUMENT", "<//GENE", "<GENEé>",
    "[gene=1]", "[ Gene = x", "[document=", "[genes=1]", "[gene]", "[[gene=", "<<GENE", "a[gene\n=b<\nGENE\n", "<", "[", "</", "<GENE",
]

PATHS = ["", "_synthetic", "a.md", "a/b/c/d/e.md", "/a/b.md", "C:\\x\\Projects\\p\\q.md", "x/sources/y/sources/z/a.md", "sources", "x/Projects",
         "x/Projects/", "Projects/sources/a", "/one/two/three", "a\\b\\c\\d", "é/ü/日本/語.md"]


def slates(rng: random.Random) -> list:
    pool = ["port=8080", "port=9", "name = spaced", "=novalue", "noequals", "quote=\"a\\b\"", "uni=日本語テキスト長い", "long=" + "v" * 200,
            "tab=\t\n\x01\x7f", "emoji=👩‍👩‍👧👩‍👩‍👧", "a=b=c", " =x", "slash=</x>"]
    rows = []
    for _ in range(80):
        lines, budget = rng.sample(pool, rng.randint(0, 9)), rng.choice([0, 33, 34, 40, 60, 90, 150, 1500])
        rows.append([lines, budget, cm._render_small_moe_slate(lines, budget)])
    return rows


def headers(rng: random.Random) -> list:
    rows = []
    for _ in range(80):
        scores = {f"g{i}": rng.choice([0.0, 0.5, rng.random()]) for i in range(rng.randint(1, 6))}
        tiers = {t: rng.choice([1.0, 1.0, 0.25, 2.35, rng.uniform(0, 9)]) for t in
                 rng.sample(["tag_exact", "fts5", "harmonic", "authority", "lex_anchor"], rng.randint(0, 5))}
        gid, raw, cut = rng.choice(["abc", "0123456789abcdef", "日本語日本語日本語日本語日本語"]), rng.randint(1, 99), rng.randint(1, 99)
        wire = rng.choice(["legacy", "canonical"])
        rows.append({"scores": list(scores.values()), "tiers": list(tiers.items()), "id": gid, "raw": raw, "cut": cut, "wire": wire,
                     "score": scores["g0"], "want": format_gene_header(gid, raw, cut, scores["g0"], tiers,
                                                                       compute_score_stats(scores), wire_format=wire)})
    return rows


def companions(rng: random.Random) -> list:
    words = "cache policy eviction ttl port \\u0063ache line\\nbreak the of a1 x \\\"quoted\\\" Straße".split()

    def doc(i: int) -> dict:
        return {"id": f"d{i:02d}", "content": " ".join(rng.choice(words) for _ in range(rng.randint(0, 25))),
                "source": rng.choice(["a.md", "b.md", "c.md", None]), "at": rng.choice([None, 0, 1, 2, 5, 9])}

    def gene(d: dict) -> Gene:
        g = Gene(gene_id=d["id"], content=d["content"], complement="", codons=[], source_id=d["source"])
        g.promoter.sequence_index = d["at"]
        return g

    rows = []
    for _ in range(60):
        docs = [doc(i) for i in range(rng.randint(2, 16))]
        seeds = rng.sample(docs, rng.randint(1, min(4, len(docs))))
        query, top = " ".join(rng.sample(words, 4)), rng.choice([1, 3, 32])
        refuse = rng.choice([None, "d03"])
        got = rank_companions(query, [gene(d) for d in seeds], [gene(d) for d in docs],
                              accept=lambda d: d.gene_id != refuse, max_added=top)
        rows.append({"query": query, "docs": docs, "seeds": [d["id"] for d in seeds], "max": top, "refuse": refuse,
                     "want": [g.gene_id for g in got]})
    return rows


MODELS = ["", "disabled", "gemma4:e2b", "GEMMA4-big", "qwen3:8b", "llama3.2:3b", "claude-opus", "qwen3:4b", "mistral:7b", "phi-3.5:mini"]


def main() -> int:
    prompts = {"legacy": cm.DECODER_MODES, "canonical": cm.CANONICAL_DECODER_MODES}
    (CORE / "src" / "prompts.json").write_text(json.dumps(prompts, indent=1, ensure_ascii=False) + "\n",
                                               encoding="utf-8", newline="\n")
    rng = random.Random(23)
    anchors = ["sources", "Projects"]
    slate_models = [[m, any(m.lower().startswith(f) for f in cm.MOE_MODEL_FAMILIES)
                     or cm.SMALL_MODEL_PATTERNS.get(m.lower(), 999) <= cm.SMALL_MODEL_THRESHOLD_B] for m in MODELS]
    parts = {
        "trims": trims(rng), "markup": [[t, cm._neutralize_document_markup(t)] for t in MARKUP],
        "paths": [[p, cm._shorten_source_path(p, anchors)] for p in PATHS], "slates": slates(rng),
        "headers": headers(rng), "companions": companions(rng), "slate_models": slate_models,
        "splice_targets": [[o, t, n, cm._compute_splice_target(o, t, n)] for o in (0, 1, 1000)
                           for t in (100, 500, 7000, 25000) for n in (0, 1, 7, 12)],
    }
    out = CORE / "tests" / "data" / "assemble_vectors.json"
    out.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: [\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]"
                                      for k, rows in parts.items()) + "\n}\n", encoding="utf-8", newline="\n")
    print({k: len(v) for k, v in parts.items()}, out.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
