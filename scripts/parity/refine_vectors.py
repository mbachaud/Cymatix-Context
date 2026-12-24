"""Record Python's random walk and the keywords its spectrum is built from.

    python scripts/parity/refine_vectors.py    # writes rust/cymatix-core/tests/data/
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ["CYMATIX_MATH"] = "loops"

from cymatix_context.scoring.cymatics import extract_query_signals, term_to_frequency  # noqa: E402
from cymatix_context.scoring.ray_trace import harmonic_bin_boost  # noqa: E402
from scripts.parity.signal_vectors import QUERIES  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "refine_vectors.json"


def walks() -> list:
    path = REPO / "tests" / "parity" / "store.db"
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    linked, plain = [], []
    for row in conn.execute("SELECT gene_id, epigenetics FROM genes ORDER BY gene_id"):
        try:
            links = json.loads(row["epigenetics"]).get("co_activated_with")
        except (TypeError, ValueError):
            links = None
        (linked if links else plain).append(row["gene_id"])
    rng = random.Random(3)
    store = SimpleNamespace(read_conn=conn)
    seeds = [rng.sample(linked, 3) for _ in range(25)]
    seeds += [[*rng.sample(linked, 1), *rng.sample(plain, 2)] for _ in range(10)]
    seeds += [rng.sample(plain, 3), ["not-there", *rng.sample(linked, 2)]]
    out = [[s, sorted(harmonic_bin_boost(s, store, k_rays=100, max_bounces=2).items())] for s in seeds]
    conn.close()
    return out


def main() -> int:
    parts = {
        "walks": walks(),
        "keywords": [[q, *extract_query_signals(q)] for q in QUERIES],
        "bins": [[t, term_to_frequency(t)] for t in ("cache", "Cache", "é", "ÉTÉ", "日本語", "", "a b", "x" * 200)],
    }
    OUT.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: [\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]"
                                      for k, rows in parts.items()) + "\n}\n", encoding="utf-8", newline="\n")
    print({k: len(v) for k, v in parts.items()}, OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
