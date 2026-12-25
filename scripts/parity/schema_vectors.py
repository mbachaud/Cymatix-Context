"""Export the tables of a new store, and record how Python upgrades one last opened by 0.14.0.

    git archive v0.14.0 cymatix_context cymatix.toml | tar -x -C OLD    # once, for the old store
    PYTHONPATH=OLD python scripts/parity/schema_vectors.py old          # writes tests/data/store-0.14.db.gz
    python scripts/parity/schema_vectors.py                             # the rest

Writes ``rust/cymatix-core/src/schema.json`` (part of the engine; ``tests/test_parity_schema.py`` keeps it current) and
``rust/cymatix-core/tests/data/schema_vectors.json``.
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
if str(REPO) not in sys.path and sys.argv[1:] != ["old"]:
    sys.path.insert(0, str(REPO))

CORE = REPO / "rust" / "cymatix-core"
SCHEMA = CORE / "src" / "schema.json"
OLD = CORE / "tests" / "data" / "store-0.14.db.gz"
OUT = CORE / "tests" / "data" / "schema_vectors.json"
NOW = 1798000000  # build_fixture.NOW


def init(path: str) -> sqlite3.Connection:
    from cymatix_context.storage import ddl
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    assert ddl.init_db(conn)
    return conn


def objects(conn: sqlite3.Connection) -> List[Dict[str, str]]:
    """What has to be created, in order. SQLite makes the rest by itself."""
    rows = conn.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid").fetchall()
    own = [(n, s) for n, s in rows if not n.startswith("sqlite_") and (n in ("genes_fts", "genes_fts_source", "genes_fts_vocab")
                                                                         or not n.startswith("genes_fts"))]
    return [{"name": name, "sql": sql} for name, sql in own]


def schema() -> Dict[str, Any]:
    os.environ.pop("CYMATIX_LEAN_INDEXES", None)
    with closing(init(":memory:")) as conn:
        full = objects(conn)
    os.environ["CYMATIX_LEAN_INDEXES"] = "1"
    try:
        with closing(init(":memory:")) as conn:
            lean = {o["name"] for o in objects(conn)}
    finally:
        del os.environ["CYMATIX_LEAN_INDEXES"]
    return {"objects": full, "not_when_lean": [o["name"] for o in full if o["name"] not in lean]}


def schema_json() -> str:
    return json.dumps(schema(), indent=1, ensure_ascii=False) + "\n"


def old_store() -> None:
    """A store as 0.14.0 leaves it: parent documents without the owner of their file, and an index built three times."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "store.db"
        with closing(init(str(path))) as conn:
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sidecar_delta'").fetchone(), "this is no 0.14.0"
            conn.execute("DELETE FROM orgs")
            conn.execute("INSERT INTO orgs VALUES ('local', 'Local Org (default)', 'local', 5.0, NULL), ('acme', 'Acme', 'local', 6.0, NULL)")
            conn.execute("INSERT INTO parties (party_id, display_name, created_at, org_id) VALUES ('ann', 'Ann', 7.0, 'acme'), ('bob', 'Bob', 8.0, NULL)")
            # Each file: its chunks as (length, owner).
            files = {"first": [(900, "ann"), (900, "bob")], "second": [(500, None), (600, "bob")], "late": [(1024, None), (10, "ann")], "nobodys": [(50, None)],
                     "gap": [(-1, None), (40, "ann")], "filed": [(30, "bob")]}
            for name, chunks in files.items():
                ids = [f"{name}-{n}" for n in range(len(chunks))]
                for gene_id, (length, party) in zip(ids, chunks):
                    if length >= 0:
                        conn.execute("INSERT INTO genes (gene_id, content, chromatin, epigenetics, codons) VALUES (?, ?, 0, '{}', '[]')", (gene_id, "x" * length))
                    if party:
                        conn.execute("INSERT INTO gene_attribution (gene_id, party_id, authored_at, org_id) VALUES (?, ?, 9.0, 'local')", (gene_id, party))
                    conn.execute("INSERT INTO gene_relations VALUES (?, ?, 100, 1.0, 9.0)", (gene_id, name))
                conn.execute("INSERT INTO genes (gene_id, content, chromatin, epigenetics, codons) VALUES (?, 'start', 0, '{}', ?)", (name, json.dumps(ids)))
            conn.execute("INSERT INTO gene_attribution (gene_id, party_id, authored_at, org_id) VALUES ('filed', 'ann', 9.0, 'local')")
            conn.execute("INSERT INTO genes_fts(genes_fts) VALUES ('rebuild')")
            conn.execute("UPDATE tagidx_state SET gen = 3, dirty = 0")
            conn.commit()
            conn.execute("VACUUM")
        with open(OLD, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as fh:
            fh.write(path.read_bytes())
    print(OLD.stat().st_size, "bytes")


def main() -> int:
    if sys.argv[1:] == ["old"]:
        old_store()
        return 0
    SCHEMA.write_text(schema_json(), encoding="utf-8", newline="\n")
    os.environ["CYMATIX_TEST_NOW"] = str(NOW)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "store.db"
        path.write_bytes(gzip.decompress(OLD.read_bytes()))
        with closing(init(str(path))) as conn:
            out = {"master": sorted([r[0], r[1]] for r in conn.execute("SELECT name, sql FROM sqlite_master"))}
            for table in ("orgs", "gene_attribution", "sidecar_delta_state", "tagidx_state", "tag_clean_gen", "sidecar_delta"):
                out[table] = [list(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
    OUT.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8", newline="\n")
    print({k: len(v) for k, v in out.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
