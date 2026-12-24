"""Record how Python labels packet items with odd metadata.

    python scripts/parity/packet_vectors.py

The recorded stores hold no source kinds, authority or volatility classes, so
the goldens do not reach those rules. Writes
``rust/cymatix-core/tests/data/packet_vectors.json``. Run it on Windows: file
names in paths follow the rules of the system Python runs on.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context import context_packet as cp  # noqa: E402
from cymatix_context.schemas import Gene  # noqa: E402

NOW = 1_798_000_000.0
SOURCES = [None, "", "/x/a.md", "C:\\work\\b.py", "a/b/", "a/.", "a/..", "C:", "C:c.md", "/", "\\\\host\\share", "\\\\host\\share\\d.md",
           "https://example.com/x/y?z=1", "https://example.com/", "caf\u00e9/\u65e5\u672c.md", ".", "dir/x:y"]
KINDS = [None, "", "code", "config", "db", "benchmark", "tool_output", "doc", "log", "pdf", "image", "video", "user_assertion", "other"]


def main() -> int:
    if sys.platform != "win32":
        raise SystemExit("run this on Windows")
    rng = random.Random(23)
    rows = []
    for i in range(600):
        when = [None, None, 0.0, NOW + 50, NOW - rng.choice([60, 600, 3600, 20_000, 40_000, 90_000, 700_000, 9e6])]
        doc = {
            "gene_id": "0123456789abcdef", "content": rng.choice(["", "short", "  padded text  ", "\u65e5\u672c\u8a9e " * 90, "word " * 70]),
            "complement": rng.choice(["", "a summary", "sum " * 90]), "summary": rng.choice(["", "tag summary " * 9]),
            "created_at": NOW - rng.choice([0, 1e4, 1e6]), "source_id": SOURCES[i % len(SOURCES)], "source_kind": rng.choice(KINDS),
            "observed_at": rng.choice(when), "last_verified_at": rng.choice(when),
            "volatility_class": rng.choice([None, "", "stable", "medium", "hot", "odd"]),
            "authority_class": rng.choice([None, "", "primary", "derived", "inferred", "odd"]),
            "support_span": rng.choice([None, None, "", "10-20"]),
        }
        gene = Gene(codons=[], **{k: v for k, v in doc.items() if k not in ("summary", "created_at")})
        gene.promoter.summary, gene.epigenetics.created_at = doc["summary"], doc["created_at"]
        how = {"task_type": rng.choice(["plan", "explain", "review", "edit", "debug", "ops", "quote", "nonsense"]),
               "coordinate_confidence": rng.choice([0.0, 0.29, 0.3, 1.0, 1.0]), "file_coverage": rng.choice([0.0, 0.15, 1.0, 1.0]),
               "max_item_chars": rng.choice([280, 48000, 5, 3, 0, -7]), "prefer_raw": rng.random() < 0.4,
               "relevance_score": rng.uniform(0, 5)}
        item, _ = cp._build_item(gene, meta=cp._effective_meta(gene, None), now_ts=NOW, **how)
        target = cp._refresh_target(item, how["task_type"])
        rows.append({"doc": doc, "how": how, "item": item.model_dump(), "target": target and target.model_dump()})
    out = REPO / "rust" / "cymatix-core" / "tests" / "data" / "packet_vectors.json"
    out.write_text("[\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]\n", encoding="utf-8", newline="\n")
    print(len(rows), "items", sorted({r["item"]["status"] for r in rows}), out.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
