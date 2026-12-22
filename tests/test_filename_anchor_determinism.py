"""The filename-anchor lane picks the same query terms in every process.

``boost_scores`` caps its IN clause at 64 distinct terms. It used to
de-duplicate through a ``set`` before cutting, so on a longer query
PYTHONHASHSEED decided which 64 stems were looked up: the same query against
the same store boosted different documents in different processes. The
2026-09-04 witness sweep measured that as rank jitter on MULocBench, whose
issue bodies routinely exceed 64 terms.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from cymatix_context import filename_anchor

REPO = Path(__file__).resolve().parents[1]
CAP = 64
N_TERMS = 200


def _boosted(query_terms: list[str]) -> list[str]:
    """Boost a store holding one document per stem; return the boosted ids."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE genes (gene_id TEXT PRIMARY KEY, chromatin INTEGER)")
        filename_anchor.ensure_schema(conn)
        for i in range(N_TERMS):
            conn.execute("INSERT INTO genes VALUES (?, 0)", (f"gene{i:03d}",))
            filename_anchor.index_gene(conn, f"gene{i:03d}", f"src/stem{i:03d}.py")
        scores: dict[str, float] = {}
        filename_anchor.boost_scores(conn, query_terms, scores, {})
        return sorted(scores)
    finally:
        conn.close()


def _stems(start: int, stop: int) -> list[str]:
    return [f"stem{i:03d}" for i in range(start, stop)]


def _genes(start: int, stop: int) -> list[str]:
    return [f"gene{i:03d}" for i in range(start, stop)]


def test_long_query_boosts_the_same_documents_under_any_hash_seed():
    code = (
        "import json; from tests.test_filename_anchor_determinism import _boosted, _stems, N_TERMS; "
        "print(json.dumps(_boosted(_stems(0, N_TERMS))))"
    )
    boosted = {}
    for seed in ("0", "1", "2"):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            cwd=REPO,
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(REPO)},
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert proc.returncode == 0, proc.stderr
        boosted[seed] = json.loads(proc.stdout.strip().splitlines()[-1])
        assert len(boosted[seed]) == CAP
    assert boosted["0"] == boosted["1"] == boosted["2"]


def test_cap_keeps_the_leading_terms_in_caller_order():
    """The caller puts the query's lead keywords first; the cut drops the tail."""
    lead = _stems(150, 155)
    assert _boosted(lead + _stems(0, 150)) == _genes(0, CAP - len(lead)) + _genes(150, 155)


def test_repeated_terms_do_not_use_up_the_cap():
    repeated = ["stem000", "STEM000", "Stem000"] * CAP
    assert _boosted(repeated + _stems(1, N_TERMS)) == _genes(0, CAP)
