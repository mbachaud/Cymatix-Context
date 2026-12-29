"""Where the recorded answers lie, and what an engine needs to give them again.

``tests/parity/`` holds two stores, the questions asked of them and the
answers the Python version of Cymatix gave before it was removed (tag
``tombstone/python-engine``, where ``scripts/parity/build_fixture.py`` made the
stores). They are not made again: a Rust program is right if it still answers
like this, or if ``rust/ACCEPTED_DIFFERENCES.md`` says why it does not.

Two stores, because one document owned by another party switches the whole
store to the filtered tag path:

    store.db          about 300 documents, nobody owns any
    store-parties.db  about 40 documents, some owned by two parties
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List

REPO = Path(__file__).resolve().parents[2]
NOW = 1798000000.0
OUT = REPO / "tests" / "parity"
CALLER = "parity-caller"

#: What every run compared with the recorded answers has to set.
ENV = {
    "CYMATIX_TEST_NOW": str(int(NOW)),
    "CYMATIX_PARTY_ID": CALLER,
    "CYMATIX_STAGE_DUMP": "1",
    "CYMATIX_DISABLE_LEARN": "1",
    "CYMATIX_COVER_INDEX_AUTOBUILD": "0",
}

TOPICS: Dict[str, List[str]] = {
    "cache": "eviction policy ttl invalidation redis entry memory warm miss ratio key shard".split(),
    "auth": "login token session jwt cookie expiry password signin role scope header refresh".split(),
    "database": "sqlite index query schema migration vacuum page transaction lock row table join".split(),
    "network": "socket timeout retry proxy port packet latency dns gateway tls stream buffer".split(),
    "billing": "invoice total payment refund tax currency ledger customer receipt charge plan credit".split(),
    "compiler": "parser token syntax tree optimizer register branch inline pass symbol linker loop".split(),
    "garden": "soil tomato water seed prune compost harvest frost root sunlight bed mulch".split(),
    "orbit": "satellite launch burn altitude fuel stage telemetry window apogee drift antenna payload".split(),
}
