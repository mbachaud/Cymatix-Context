"""Record how a session's topic drifts, and what it adds to a document's rank.

    python scripts/parity/tcm_vectors.py    # writes rust/cymatix-core/tests/data/

``steps`` are documents one session sees in turn, each with the session's 20
numbers after it. ``bonuses`` are what the last state gives other documents.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path
from typing import List, Optional

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.schemas import Gene, PromoterTags  # noqa: E402
from cymatix_context.scoring.tcm import SessionContext, tcm_bonus  # noqa: E402
from scripts.parity.build_fixture import TOPICS  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "tcm_vectors.json"


def document(n: int, rng: random.Random) -> Gene:
    topic = list(TOPICS)[(n // 9) % len(TOPICS)]
    words = rng.sample(TOPICS[topic], 4)
    embedding: Optional[List[float]] = None
    domains, entities, codons = [topic, *words[:2]], words, ["part one"]
    if n % 7 == 3:
        embedding = [round(rng.uniform(-1, 1), 6) for _ in range(20)]
    elif n % 7 == 5:
        domains, entities, codons = [], [], [*words, "Straße", "İ", "seventh"]
    elif n % 23 == 11:
        domains, entities, codons = [], [], []
    elif n % 11 == 6:
        embedding = [0.5] * 19  # not 20 numbers: the tags count
    elif n % 17 == 8:
        embedding = [0.0] * 20
    return Gene(gene_id=f"d{n:02d}", content="", complement="", codons=codons, embedding=embedding,
                promoter=PromoterTags(domains=domains, entities=entities))


def as_row(d: Gene) -> dict:
    return {"gene_id": d.gene_id, "domains": d.promoter.domains, "entities": d.promoter.entities,
            "codons": d.codons, "embedding": d.embedding}


def main() -> int:
    rng = random.Random(4)
    documents = [document(n, rng) for n in range(70)]
    # The same document twice in a row does not move the session.
    documents.insert(20, documents[19])
    session = SessionContext(n_dims=20, beta=0.5)
    steps = []
    for d in documents:
        session.update_from_gene(d)
        steps.append({**as_row(d), "after": session.context_vector})
    others = [document(n, rng) for n in range(100, 140)]
    bonuses = tcm_bonus(session, others)
    parts = {"steps": steps, "bonuses": [{**as_row(d), "bonus": bonuses[d.gene_id]} for d in others]}
    OUT.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: [\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]"
                                      for k, rows in parts.items()) + "\n}\n", encoding="utf-8", newline="\n")
    print({k: len(v) for k, v in parts.items()}, sum(b > 0 for b in bonuses.values()), "bonuses above 0,",
          OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
