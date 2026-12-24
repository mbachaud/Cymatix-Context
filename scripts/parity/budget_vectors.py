"""Record Python's budget tiers on made-up candidate lists.

    python scripts/parity/budget_vectors.py    # writes rust/cymatix-core/tests/data/

The recorded answers reach every tier, but not the character limits or the
exchange of the last document.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.config import AbstainClassFloors  # noqa: E402
from cymatix_context.pipeline.tier_logic import apply_budget_tiers  # noqa: E402
from cymatix_context.schemas import Gene  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "budget_vectors.json"


def case(rng: random.Random) -> dict:
    ids = [f"g{i:02d}" for i in range(rng.choice([2, 3, 4, 7, 12, 20]))]
    shape = rng.choice(["flat", "steep", "one", "zero", "equal"])
    scores = {}
    for i, g in enumerate(ids):
        if rng.random() < 0.05:
            continue  # a linked document without a score
        scores[g] = {"flat": 1.0 - 0.01 * i, "steep": 0.72 ** i, "one": 1.0 if i == 0 else 0.1 + 0.003 * (20 - i),
                     "zero": 0.0, "equal": 0.5}[shape] * rng.uniform(0.98, 1.0)
        if shape == "equal":
            scores[g] = 0.5
    docs = [{"id": g, "chars": rng.randint(10, 900), "links": rng.sample(ids + ["x1", "x2", "x3"], rng.randint(0, 2))}
            for g in ids]
    knobs = {
        "abstain_enabled": rng.random() < 0.5, "tight_ratio": rng.choice([3.0, 1.5]),
        "focused_ratio": rng.choice([1.8, 1.2]), "hard_floor_frac": rng.choice([0.15, 0.5]),
        "lagrange_frac": rng.choice([0.7, 0.2]), "abstain_ratio_threshold_rrf_norm": rng.choice([1.5, 2.5]),
        "min_seats": rng.choice([0, 0, 5, 12]), "tight_chars": rng.choice([0, 0, 1500]),
        "focused_chars": rng.choice([0, 0, 2500]),
    }
    genes = [Gene(gene_id=d["id"], content="é" * d["chars"], complement="", codons=[]) for d in docs]
    for gene, d in zip(genes, docs):
        gene.epigenetics.co_activated_with = list(d["links"])
    got = apply_budget_tiers(genes, scores, AbstainClassFloors(), fusion_mode="rrf", **knobs)
    want = ({"abstain": True, "top": got.abstain_top_score, "ratio": got.abstain_ratio} if got.abstain else
            {"abstain": False, "tier": got.budget_tier, "tokens": got.budget_tokens_est,
             "ids": [g.gene_id for g in got.candidates]})
    return {"docs": docs, "scores": scores, "knobs": knobs, "want": want}


def main() -> int:
    rng = random.Random(17)
    rows = [case(rng) for _ in range(400)]
    counts: dict = {}
    for r in rows:
        w = r["want"]
        name = "abstain" if w["abstain"] else w["tier"]
        counts[name] = counts.get(name, 0) + 1
        if not w["abstain"]:
            order = [d["id"] for d in r["docs"]]
            places = [order.index(g) for g in w["ids"]]
            counts["exchanged"] = counts.get("exchanged", 0) + (w["tier"] != "broad" and places[-1] > len(places) - 1)
    OUT.write_text("[\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]\n", encoding="utf-8", newline="\n")
    print(counts, OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
