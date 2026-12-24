"""Record Python's rerank combinators and symbol ranking on made-up pools.

    python scripts/parity/rank_vectors.py    # writes rust/cymatix-core/tests/data/

The recorded answers use one combinator of five and hold no symbol links.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.retrieval.rerank_combinators import VALID_COMBINATORS, combine_rerank  # noqa: E402
from cymatix_context.scoring.symbol_pagerank import symbol_centrality  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "rank_vectors.json"


def pool(rng: random.Random, size: int) -> Dict[str, Any]:
    ids = [f"g{i:03d}" for i in range(size)]
    rng.shuffle(ids)
    # Few distinct values, so that ties and bands are common.
    levels = [0.0] + [rng.uniform(0.1, 0.9) for _ in range(max(1, size // 3))]
    fused = {g: rng.choice(levels) * rng.choice([1.0, 1.0, 0.97, 0.951]) for g in ids}
    by_class: Dict[str, Dict[str, float]] = {}
    for name, value in (("authority", [0.5, 1.5, 2.0, 3.5]), ("party_attr", [0.5]), ("access_rate", [0.05, 0.25])):
        members = {g: rng.choice(value) for g in ids if rng.random() < 0.3}
        if members:
            by_class[name] = members
    total: Dict[str, float] = {}
    for members in by_class.values():
        for g, v in members.items():
            total[g] = total.get(g, 0.0) + v
    return {"fused": fused, "by_class": by_class, "total": total,
            "coverage": {g: float(rng.randint(0, 4)) for g in ids if rng.random() < 0.8}}


def combine_cases() -> List[Dict[str, Any]]:
    rng = random.Random(5)
    rows = []
    for case in range(24):
        p = pool(rng, rng.choice([1, 2, 5, 12, 40, 90]))
        k, weight, delta = rng.choice([20, 60]), rng.choice([1.0, 0.4]), rng.choice([0.0, 0.05, 0.3])
        limit = rng.choice([0, 3, 24, 50])
        rerank = {g: p["total"].get(g, 0.0) for g in p["fused"]}
        want = {}
        for name in VALID_COMBINATORS:
            final, ranked = combine_rerank(name, p["fused"], rerank, p["by_class"], k, weight, delta, limit,
                                           coverage=p["coverage"] if name == "eps_band_coverage" else None)
            want[name] = {"final": sorted(final.items()), "ranked": ranked}
        rows.append({"case": case, **p, "k": k, "tier_weight": weight, "delta": delta, "limit": limit, "want": want})
    return rows


def symbol_cases() -> List[Dict[str, Any]]:
    rng = random.Random(9)
    rows = []
    for case in range(20):
        callers = [f"c{i:02d}" for i in range(rng.randint(1, 12))]
        definitions = [f"d{i:02d}" for i in range(rng.randint(1, 30))]
        edges = sorted({(rng.choice(callers), rng.choice(definitions + callers)) for _ in range(rng.randint(1, 60))})
        wanted = list(dict.fromkeys(b for _, b in edges if b not in callers))
        rank = symbol_centrality(wanted, edges, query_symbol_nodes=callers)
        rows.append({"case": case, "callers": callers, "edges": edges, "wanted": wanted, "rank": rank})
    return rows


def main() -> int:
    parts = {"combine": combine_cases(), "symbols": symbol_cases()}
    OUT.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: [\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]"
                                      for k, rows in parts.items()) + "\n}\n", encoding="utf-8", newline="\n")
    print({k: len(v) for k, v in parts.items()}, OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
