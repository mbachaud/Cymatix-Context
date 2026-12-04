"""Build the tag index sidecar (`<db>.tagidx`, EXPERIMENTAL) for a store.

The tag tiers then read postings from the memory-mapped sidecar instead of
promoter_index, with identical results, while the store is unchanged since the
build (any postings or genes write marks it stale; rebuild to use it again).
Opens the store writable for a moment to stamp a new generation; stop servers
that have the old sidecar mapped first (Windows will not replace a mapped file).

usage: python scripts/build_tag_index.py <store.db> [<store.db> ...]
"""
from __future__ import annotations

import json
import sys

from cymatix_context.storage.tagidx import build_tag_index


def main(argv: list) -> int:
    if not argv:
        print(__doc__)
        return 2
    rc = 0
    for db in argv:
        try:
            print(json.dumps({"db": db, **build_tag_index(db)}), flush=True)
        except Exception as exc:  # noqa: BLE001 - report each store, keep going
            print(json.dumps({"db": db, "error": str(exc)}), flush=True)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
