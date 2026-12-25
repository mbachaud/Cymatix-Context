"""Record what Python stores when documents are ingested one after another.

    python scripts/parity/ingest_vectors.py    # writes rust/cymatix-core/tests/data/ingest_vectors.json.gz

Each sequence starts with a new store. A step ingests one text, or runs SQL; ``tables`` is everything in the store at the
end, ``ids`` what each ingest returned.
"""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.parity.build_fixture import NOW  # noqa: E402

os.environ["CYMATIX_TEST_NOW"] = str(int(NOW))
# bench-pin: cover-index autobuild
os.environ["CYMATIX_COVER_INDEX_AUTOBUILD"] = "0"

from cymatix_context.config import load_config  # noqa: E402
from cymatix_context.context_manager import CymatixContextManager  # noqa: E402
from cymatix_context.identity.ownership import Owner  # noqa: E402
from scripts.parity.ingest_check import folder_files  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "ingest_vectors.json.gz"
TABLES = ("genes", "promoter_index", "entity_graph", "filename_index", "gene_relations", "gene_attribution", "parties", "tagidx_state",
          "tag_clean_gen", "sidecar_delta")

DOC = "Ada Lovelace moved the redis cache to sqlite. The ttl = 30 seconds and port = 6379 stay as they are for now."
#: One topic in 1,000 characters: stored, but shrunk to its summary.
THIN = "The ferry left the quiet harbour at noon and nobody on the pier waved. " * 40 + "Then the redis cache and docker broke. "
FILE = "\n\n".join(f"## Section {i}\n\n{DOC} {i}. " + " ".join(
    f"Crossing {i}{n} left pier {n % 9} under captain Moreau{n} carrying {n * 7} crates of tea." for n in range(40)) for i in range(4))
CODE = "".join(f"def step_{n}(cache, limit={n}):\n    \"\"\"Moves entry {n} of the redis cache on.\"\"\"\n    return cache.get({n}, limit)\n\n\n" for n in range(60))


def add(text: str, path: Any = None, kind: str = "text", owner: Any = None, **metadata: Any) -> Dict[str, Any]:
    """``owner`` is ``[party, org, reads_unowned]``."""
    return {"text": text, "content_type": kind, "metadata": {**({"path": path} if path is not None else {}), **metadata}, "owner": owner}


def sql(text: str) -> Dict[str, str]:
    return {"sql": text}


ANN, BOB, EVE = ["ann", None, True], ["bob", "acme", True], ["eve", None, False]
SEQUENCES: Dict[str, List[Dict[str, Any]]] = {
    "files": [add(d if isinstance(d, str) else d.decode("utf-8", errors="replace"), f"/srv/files/{n}", "code" if n.startswith("code/") else "text",
                  source_id=f"/srv/files/{n}") for n, d in folder_files().items() if n != "big.md"],
    "again": [
        add(FILE, "/x/log.md"), add(FILE, "/x/log.md"), add(FILE + "\n\nOne more line about docker.", "/x/log.md"), add(FILE, "/x/copy.md"), add(FILE),
        add(CODE, "/x/results/steps.py", "code"), add(folder_files()["code/ledger.py"], None, "code", source_id="/x/ledger.py"), add(DOC), add(DOC, "/x/doc.md"), add("", "/x/empty.md"), add("tiny", "plain-name"), add(DOC * 60, "plain-name"),
        add(FILE, "/x/log.md", domains=["mine", "Redis"], observed_at=5.0),
    ],
    "shrunk": [
        add(THIN, "/x/thin.md"), add(THIN, "/x/thin.md"), add(THIN, "/x/other.md", domains=["pier"]), add(THIN + "Changed.", "/x/thin.md"),
        add("[COMPRESSED:euchromatin] source=/x/thin.md", "/x/quote.md"), add(THIN), add(THIN, "C:\\x\\node_modules\\thin.js"),
        # The text that was shrunk is no longer known: its words are read back from the index.
        sql("UPDATE genes SET content_hash = 'other'"), add(THIN, "/x/thin.md"),
        # Only the pointer line is indexed.
        add(THIN + "Second.", "/x/second.md"), sql("INSERT INTO genes_fts(genes_fts) VALUES ('rebuild')"), add(THIN + "Second.", "/x/third.md"),
        sql("UPDATE tagidx_state SET gen = 1, dirty = 0"), add(THIN, "/x/logged.md"),
    ],
    "owners": [
        add(DOC, "/a/doc.md", owner=ANN), add(DOC, "/b/doc.md", owner=BOB), add(DOC, "/n/doc.md"), add(DOC, "/a/moved.md", owner=ANN),
        add(FILE, "/a/log.md", owner=ANN), add(FILE, "/a/log.md", owner=BOB), add(FILE, "/a/log.md"), add(FILE, "/a/log.md", owner=ANN),
        add(FILE + " More.", "/a/log.md"), add(THIN, "/t.md", owner=ANN), add(THIN, "/t.md", owner=BOB),
    ],
    "shared": [
        add(DOC, "/s/doc.md"), add(FILE, "/s/log.md"), sql("UPDATE genes SET last_verified_at = 1.0"),
        add(DOC, "/s/doc.md", owner=ANN, domains=["taken"]), add(DOC, "/elsewhere.md", owner=ANN), add(DOC, "/s/doc.md", owner=EVE),
        add(FILE, "/s/log.md", owner=ANN), add(FILE + " More.", "/s/log.md", owner=BOB), add(FILE, "/s/log.md", owner=EVE),
        add(THIN, "/s/thin.md"), sql("UPDATE genes SET chromatin = 2 WHERE source_id = '/s/thin.md'"), add(THIN, "/s/thin.md", owner=ANN),
        sql("DELETE FROM genes WHERE source_id = '/s/doc.md'"), add(DOC, "/s/doc.md", owner=BOB), add(DOC, "/s/doc.md"),
    ],
    # As versions before 0.15 stored it: the first party has the plain id.
    "old owners": [
        add(DOC, "/s/doc.md"), add(FILE, "/s/log.md"), sql("INSERT INTO parties (party_id, display_name, created_at) VALUES ('ann', 'ann', 1.0)"),
        sql("INSERT INTO gene_attribution (gene_id, party_id, participant_id, authored_at) SELECT gene_id, 'ann', 'somebody', 2.0 FROM genes"),
        add(DOC, "/s/doc.md", owner=ANN), add(FILE, "/s/log.md", owner=ANN), add(DOC, "/s/doc.md"), add(DOC, "/s/doc.md", owner=BOB), add(FILE, "/s/log.md"),
    ],
}


def tables(path: Path) -> Dict[str, Any]:
    with closing(sqlite3.connect(path)) as conn:
        out = {t: [list(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY {'1, 2' if t == 'entity_graph' else 'rowid'}")] for t in TABLES}
        out["words"] = [list(r) for r in conn.execute("SELECT doc, col, COUNT(*), GROUP_CONCAT(term, ' ') FROM (SELECT * FROM genes_fts_vocab "
                                                      "ORDER BY doc, col, offset) GROUP BY doc, col ORDER BY doc, col")]
    return out


def run(steps: List[Dict[str, Any]], path: Path) -> Dict[str, Any]:
    config = load_config(str(REPO / "cymatix.toml"))
    config.genome.path = str(path)
    manager = CymatixContextManager(config)
    ids = []
    try:
        for n, step in enumerate(steps):
            os.environ["CYMATIX_TEST_NOW"] = str(int(NOW) + n)
            if "sql" in step:
                manager.genome.conn.execute(step["sql"])
                manager.genome.conn.commit()
                continue
            owner = Owner(*step["owner"]) if step["owner"] else None
            ids.append(manager.ingest(step["text"], step["content_type"], step["metadata"] or None, owner=owner))
    finally:
        os.environ["CYMATIX_TEST_NOW"] = str(int(NOW))
        manager.close()
    return {"steps": steps, "ids": ids, "tables": tables(path)}


def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        out = {name: run(steps, Path(tmp) / f"{n}.db") for n, (name, steps) in enumerate(SEQUENCES.items())}
    with open(OUT, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as fh:
        fh.write(json.dumps(out).encode("utf-8"))
    for name, one in out.items():
        print(name, {t: len(r) for t, r in one["tables"].items()})
    print(OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
