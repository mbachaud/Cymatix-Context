"""Record what Python writes back when a question teaches it something.

    python scripts/parity/learning_vectors.py    # writes rust/cymatix-core/tests/data/

``rewritten`` holds column values as they are stored, and as the models write
them back; ``null`` means Python cannot read that value. ``touched`` is one
document's signals after a touch and a link. ``weights`` are the harmonic
weights of groups of fixture documents.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, List, Optional

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.parity.build_fixture import NOW  # noqa: E402

os.environ.update(CYMATIX_TEST_NOW=str(int(NOW)), CYMATIX_MATH="loops")
# bench-pin: cover-index autobuild
os.environ["CYMATIX_COVER_INDEX_AUTOBUILD"] = "0"

from cymatix_context.knowledge_store import KnowledgeStore  # noqa: E402
from cymatix_context.schemas import EpigeneticMarkers, PromoterTags  # noqa: E402
from cymatix_context.scoring.cymatics import compute_harmonic_weights  # noqa: E402
from scripts.parity.document_vectors import odd_rows  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "learning_vectors.json"

SIGNALS = [
    '{"created_at":1e16,"last_accessed":1e-7,"access_count":-3,"decay_score":0.30000000000000004}',
    '{"created_at":123456789012345680.0,"last_accessed":1797999999.123457,"recent_accesses":[0.1,1e300,5]}',
    '{"co_activated_with":["quo\\"te","back\\\\slash","tab\\t","\\u0001","\\u007f","\\u2028","é🚀","/"]}',
    '{"typed_co_activated":[{"confidence":1,"gene_id":"g","relation":2},{"gene_id":"h"}],"decay_score":"0.5"}',
]
TAGS = [
    '{"metadata":{"b":[1,2.50,null,{"é":true}],"a":"x"},"intent":"fact","intent_class":"fact","sequence_index":7}',
    '{"summary":"line\\nbreak \\ud83d\\ude80","domains":["ß"],"entities":[]}',
]


def rewrite(model: Callable[..., Any], text: Optional[str]) -> Optional[str]:
    try:
        return model.model_validate_json(text).model_dump_json()  # type: ignore[attr-defined]
    except ValueError:
        return None


def rewritten(conn: sqlite3.Connection) -> List[List[Optional[str]]]:
    out = []
    for column, model, extra in (("promoter", PromoterTags, TAGS), ("epigenetics", EpigeneticMarkers, SIGNALS)):
        stored = [r[0] for r in conn.execute(f"SELECT {column} FROM genes ORDER BY rowid")]
        odd = [row[column] for row in odd_rows() if column in row]
        # A sample of the ordinary ones, and all of the last 80, which are not.
        for text in [*stored[:-80:12], *stored[-80:], *odd, *extra]:
            if text:
                out.append([column, text, rewrite(model, text)])
    return out


def touched(tmp: Path) -> List[dict]:
    """One touch and one link of every kind of signals."""
    texts = [*SIGNALS, "{}", '{"decay_score":0.95}', "not json",
             json.dumps({"recent_accesses": list(range(1, 103))}),
             json.dumps({"co_activated_with": ["x", "b", "x"]}),
             json.dumps({"co_activated_with": [f"p{n}" for n in range(12)]})]
    path = tmp / "touched.db"
    path.unlink(missing_ok=True)
    store = KnowledgeStore(path=str(path))
    try:
        ids = [f"d{n}" for n in range(len(texts))]
        store.conn.executemany("INSERT INTO genes (gene_id, content, epigenetics, chromatin) VALUES (?, '', ?, 1)",
                               zip(ids, texts))
        store.conn.commit()
        store.touch_genes(ids)
        store.link_coactivated(ids)
        rows = store.conn.execute("SELECT epigenetics, chromatin FROM genes ORDER BY rowid").fetchall()
        return [{"before": text, "after": row[0], "chromatin": row[1]} for text, row in zip(texts, rows)]
    finally:
        store.close()
        for suffix in ("", "-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)


def weights(conn: sqlite3.Connection) -> List[dict]:
    rows = conn.execute("SELECT * FROM genes ORDER BY rowid").fetchall()
    documents = [KnowledgeStore._row_to_gene(None, r) for r in rows]  # type: ignore[arg-type]
    groups = [documents[n:n + 8] for n in (0, 40, 150, 210, 230, 250)] + [documents[::40], documents[:1]]
    return [{"ids": [d.gene_id for d in group], "width": width,
             "weights": compute_harmonic_weights(group, peak_width=width)}
            for group, width in zip(groups, [1.55, 0.5, 2.0, 1.55, 1.55, 1.55, 3.0, 1.55])]


def main() -> int:
    with closing(sqlite3.connect(f"file:{(REPO / 'tests/parity/store.db').as_posix()}?mode=ro", uri=True)) as conn:
        plain = rewritten(conn)
        conn.row_factory = sqlite3.Row
        parts = {"rewritten": plain, "touched": touched(OUT.parent), "weights": weights(conn)}
    lines = [f"{json.dumps(name)}: [\n" + ",\n".join(json.dumps(row) for row in rows) + "\n]"
             for name, rows in parts.items()]
    OUT.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8", newline="\n")
    print({name: len(rows) for name, rows in parts.items()}, OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
