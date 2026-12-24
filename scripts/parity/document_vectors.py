"""Record how Python turns store rows into documents.

    python scripts/parity/document_vectors.py    # writes rust/cymatix-core/tests/data/

``stores`` covers every row of the fixture stores. ``odd_rows`` are rows no
healthy store has: wrong types, broken JSON, missing values. ``null`` means
Python raises for that row, and its callers skip the document. Rows are read
after the repair Python makes whenever it opens a store.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.parity.build_fixture import NOW  # noqa: E402

os.environ["CYMATIX_TEST_NOW"] = str(int(NOW))

from cymatix_context.knowledge_store import KnowledgeStore  # noqa: E402
from cymatix_context.storage.ddl import _auto_repair  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "document_vectors.json"
GENES = """CREATE TABLE genes (gene_id TEXT PRIMARY KEY, content TEXT, complement TEXT, codons TEXT, promoter TEXT,
epigenetics TEXT, chromatin INTEGER, is_fragment INTEGER, embedding TEXT, source_id TEXT, repo_root TEXT,
source_kind TEXT, observed_at REAL, mtime REAL, content_hash TEXT, volatility_class TEXT, authority_class TEXT,
support_span TEXT, last_verified_at REAL, version INTEGER, supersedes TEXT, key_values TEXT)"""


def as_read(row: sqlite3.Row) -> Optional[Dict[str, Any]]:
    try:
        # The method uses nothing of the store it belongs to.
        doc = KnowledgeStore._row_to_gene(None, row)  # type: ignore[arg-type]
    except Exception:
        return None
    tags, signals = doc.promoter, doc.epigenetics
    return {
        "gene_id": doc.gene_id, "complement": doc.complement, "codons": doc.codons,
        "content_sha256": hashlib.sha256(doc.content.encode("utf-8")).hexdigest(),
        "domains": tags.domains, "entities": tags.entities, "summary": tags.summary,
        "sequence_index": tags.sequence_index,
        "created_at": signals.created_at, "decay_score": signals.decay_score,
        "co_activated_with": signals.co_activated_with, "recent_accesses": signals.recent_accesses,
        "typed_co_activated": [[t.gene_id, int(t.relation), t.confidence] for t in signals.typed_co_activated],
        "key_values": doc.key_values, "chromatin": int(doc.chromatin), "source_id": doc.source_id,
        "source_kind": doc.source_kind, "observed_at": doc.observed_at, "mtime": doc.mtime,
        "volatility_class": doc.volatility_class, "authority_class": doc.authority_class,
        "repo_root": doc.repo_root, "support_span": doc.support_span,
        "last_verified_at": doc.last_verified_at, "supersedes": doc.supersedes,
    }


def odd_rows() -> List[Dict[str, Any]]:
    promoters: List[Any] = [
        None, "", "{}", "null", "[]", "{broken", '{"domains": null}', '{"domains": "cache"}', '{"domains": ["a", 1]}',
        '{"domains": ["a"], "entities": ["b"], "summary": "s", "sequence_index": 3}', '{"sequence_index": "4"}',
        '{"sequence_index": 5.0}', '{"sequence_index": 5.5}', '{"sequence_index": true}', '{"summary": null}',
        '{"domains": ["a"], "intent": 3}', '{"domains": ["a"], "intent_class": "fact"}',
        '{"domains": ["a"], "intent_class": "guess"}', '{"domains": ["a"], "metadata": []}',
        '{"domains": ["a"], "unknown": 1}', '{"domains": ["a"], "domains": ["b"]}',
    ]
    signals: List[Any] = [
        None, "", "{}", "{broken", '{"created_at": 5}', '{"created_at": "6.5", "decay_score": 1}',
        '{"created_at": null}', '{"decay_score": "low"}', '{"decay_score": true}', '{"access_count": 1.5}',
        '{"access_count": "2", "decay_score": 0.25}', '{"co_activated_with": ["x", "y"], "recent_accesses": [1, 2.5]}',
        '{"co_activated_with": [1]}', '{"recent_accesses": ["7"]}',
        '{"typed_co_activated": [{"gene_id": "g"}, {"gene_id": "h", "relation": 0, "confidence": 0.5}]}',
        '{"typed_co_activated": [{"gene_id": "g", "relation": 9}]}', '{"typed_co_activated": [{"relation": 1}]}',
        '{"last_accessed": "x", "decay_score": 0.5}',
    ]
    rows: List[Dict[str, Any]] = [{"promoter": p} for p in promoters] + [{"epigenetics": s} for s in signals]
    rows += [
        {"content": None}, {"content": ""}, {"complement": None}, {"complement": ""},
        *({"codons": c} for c in (None, "", "[]", '["a", "b"]', "{broken", '["a", 1]', "null", '{"a": 1}')),
        *({"key_values": k} for k in (None, "", '["a=1"]', "{broken", "[1]", "null")),
        *({"chromatin": c} for c in (None, 0, 1, 2, 3, -1, "open")),
        *({"embedding": e} for e in ("", "[0.5, 1]", "{broken", '["x"]')),
        {"source_id": None}, {"source_id": ""}, {"version": None}, {"version": "two"},
        {"observed_at": "yesterday"}, {"observed_at": 12}, {"mtime": 3.5}, {"last_verified_at": "x"},
        {"is_fragment": None}, {"is_fragment": 1}, {"supersedes": "other"},
        {"repo_root": "/r"}, {"support_span": "1-2"},
    ]
    return rows


def main() -> int:
    stores = {}
    for name in ("store", "store-parties"):
        source = sqlite3.connect(f"file:{(REPO / 'tests' / 'parity' / (name + '.db')).as_posix()}?mode=ro", uri=True)
        conn = sqlite3.connect(":memory:")
        source.backup(conn)
        source.close()
        conn.row_factory = sqlite3.Row
        _auto_repair(conn.cursor(), conn)
        stores[name] = {r["gene_id"]: as_read(r) for r in conn.execute("SELECT * FROM genes ORDER BY gene_id")}
        conn.close()

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(GENES)
    odd = []
    for i, given in enumerate(odd_rows()):
        row = {"gene_id": f"odd{i:03d}", "content": "text", "complement": "short", **given}
        conn.execute(f"INSERT INTO genes ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
        odd.append({"row": row})
    _auto_repair(conn.cursor(), conn)
    for item in odd:
        read = conn.execute("SELECT * FROM genes WHERE gene_id = ?", (item["row"]["gene_id"],)).fetchone()
        item["expect"] = as_read(read)

    parts = [
        '"create": ' + json.dumps(GENES),
        '"stores": {\n' + ",\n".join(
            f"{json.dumps(name)}: {{\n" + ",\n".join(f"{json.dumps(k)}: {json.dumps(v)}" for k, v in rows.items())
            + "\n}" for name, rows in stores.items()) + "\n}",
        '"odd_rows": [\n' + ",\n".join(json.dumps(o) for o in odd) + "\n]",
    ]
    OUT.write_text("{\n" + ",\n".join(parts) + "\n}\n", encoding="utf-8", newline="\n")
    print({n: (len(r), sum(v is None for v in r.values())) for n, r in stores.items()},
          len(odd), "odd rows,", sum(o["expect"] is None for o in odd), "skipped,", OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
