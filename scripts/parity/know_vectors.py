"""Record Python's know/miss decisions on odd input.

    python scripts/parity/know_vectors.py

Writes ``rust/cymatix-core/tests/data/know_vectors.json``.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.schemas import ContextHealth, ContextWindow  # noqa: E402
from cymatix_context.scoring import know_calibration as kc  # noqa: E402
from cymatix_context.scoring import know_decision as kd  # noqa: E402

QUERIES = [
    "", "   ", "why", "what is it", "how does the cache expire old entries", "module.fn fails", "a.b", "3.14 is pi", "x. y",
    "def parse(", "please def it", "definition of done", "IMPORT statement", "\u0131mport things here", "cla\u017f\u017f here", "let it be",
    "let", "see config.TOML now", "see 9config.toml now", "example.com down", "9file.py", "my-file.py,", "9a.pyx", "9\u00e9.rs", "9a.p\u0443",
    "\x1cdef\x1cx", "const\u00a0value", "context_manager handles port", "port 8080 of the Gateway", "caf\u00e9 menu", "9-x.r?", "9a.c++", "9a.h_",
    "stra\u00dfe 9b.m", "\u65e5\u672c\u8a9e", "\u65e5\u672c\u8a9e 9\u65e5.md", "abc xyz", "src lib app", "tmp folder auth",
]
SOURCES = [None, "", "/x/context_manager.py", "C:\\work\\gateway\\port.py", "src/auth/tmp.md", "gateway/readme.md", "/x/abc/xyz-cache.md"]
DATES = [None, "", "nonsense", "2026-07-07T01:39:23+00:00", "2026-07-07T01:39:23Z", "2026-07-07", "2026-07-07 01:39:23.25",
         "2099-01-01T00:00:00+00:00", "2026-07-07T01:39:23-07:30", " 2024-02-29T23:59:59Z ", "2023-02-29", "1969-12-31T23:00:00Z"]
NOW = 1_798_000_000.0


def decisions(rng: random.Random) -> list:
    rows = []
    for i in range(500):
        query, source = QUERIES[i % len(QUERIES)], rng.choice(SOURCES)
        cal = kc.KnowCalibration(
            betas=rng.choice([kc.DEFAULT_BETAS, (-2.1222, -1.1442, 0.8794, 0.9407, 0.2999, 0.7979), (0.0, 1.0, 1.0, 1.0, 1.0, 1.0)]),
            s_ref=rng.choice([1.0, 4.2503, 0.0, -1.0]), g_ref=rng.choice([0.5, 0.0]), emit_floor=rng.choice([0.0, 0.45, 0.55, 0.9]),
            neutral=rng.choice([None, None, (0.5, 0.25, 0.75, 0.1, 0.9)]),
            fitted_inputs=rng.choice([None, None, ("top_score", "freshness_min"), ("score_gap", "lexical_dense_agree")]))
        args = {
            "top_score": rng.uniform(0, 9), "score_gap": rng.uniform(0, 3), "ratio": rng.uniform(0, 5),
            "coordinate_confidence": rng.choice([None, 0.0, 0.4, 1.0, 1.7]), "freshness_min": rng.choice([None, 0.0, 0.49, 0.5, 1.0, 2.0]),
            "freshness_status": rng.choice(["unknown", "unknown", "fresh", "stale", "missing"]),
            "successor_source_id": rng.choice([None, None, None, "/x/new.md", source]),
        }
        status, count = rng.choice(["aligned", "sparse", "aligned", "stale", "abstain", "denatured"]), rng.choice([0, 1, 5, 5])
        health = ContextHealth(ellipticity=0, coverage=0, density=0, freshness=0, genes_available=0, genes_expressed=count, status=status)
        window = ContextWindow(ribosome_prompt="", expressed_context="", context_health=health)
        block = kd.decide_know_or_miss(window, query=query, lexical_dense_agree=None, calibration=cal,
                                       top_gene=SimpleNamespace(gene_id="g", source_id=source),
                                       live_inputs=kc.producible_inputs(None), **args)
        rows.append({"query": query, "source": source, "status": status, "count": count, **args,
                     "cal": {k: getattr(cal, k) for k in ("betas", "s_ref", "g_ref", "emit_floor", "neutral", "fitted_inputs")},
                     "want": block.model_dump()})
    return rows


def main() -> int:
    parts = {
        "decisions": decisions(random.Random(23)),
        "code": [[q, kd._is_code_shaped(q)] for q in QUERIES],
        "ages": [[d, kc.calibration_age_days(d, now=NOW)] for d in DATES],
    }
    out = REPO / "rust" / "cymatix-core" / "tests" / "data" / "know_vectors.json"
    out.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: [\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]"
                                      for k, rows in parts.items()) + "\n}\n", encoding="utf-8", newline="\n")
    print({k: len(v) for k, v in parts.items()}, out.stat().st_size, "bytes")
    print("code:", [q for q, yes in parts["code"] if yes], "\nages:", parts["ages"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
