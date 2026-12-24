"""Record what Python writes when it stores documents.

    python scripts/parity/upsert_vectors.py    # writes rust/cymatix-core/tests/data/

``steps`` are stored one after another in a copy of the fixture store, once
with the current full-text index, which keeps no text of its own, and once with
the older kind that does. ``tables`` are the rows of those documents after
that. ``gate`` is what the density gate says about each of them, and ``stems``
and ``denied`` what it and the filename index make of a path.
"""
from __future__ import annotations

import json
import os
import shutil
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
from cymatix_context.filename_anchor import filename_stem  # noqa: E402
from cymatix_context.knowledge_store import KnowledgeStore, is_denied_source  # noqa: E402
from cymatix_context.schemas import ChromatinState, EpigeneticMarkers, Gene, PromoterTags  # noqa: E402
from cymatix_context.sharding import build_genome_kwargs  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "upsert_vectors.json"
FIXTURE = REPO / "tests" / "parity" / "store.db"

#: Turns the current full-text index into the older kind.
OLDER_INDEX = """
CREATE TEMP TABLE texts AS SELECT rowid AS id, gene_id, content, complement FROM genes_fts_source;
DROP TABLE genes_fts_vocab;
DROP TABLE genes_fts;
DROP VIEW genes_fts_source;
CREATE VIRTUAL TABLE genes_fts USING fts5(gene_id, content, complement);
INSERT INTO genes_fts(rowid, gene_id, content, complement) SELECT id, gene_id, content, complement FROM texts;
DROP TABLE texts;
"""

RICH: Dict[str, Any] = dict(
    content="The quokka scheduler moves a job when its deadline passes.", complement="Quokka scheduler. " * 4,
    codons=["scheduling", "deadline"], domains=["Scheduler", "quokka"], entities=["Quokka", "deadline", "job"],
    key_values=["deadline=30", "retries=3"], source_id="/work/quokka/scheduler.py", summary="How the scheduler works",
    intent="explain", sequence_index=4)

STEPS: List[Dict[str, Any]] = [
    RICH,
    RICH,  # the same again
    {**RICH, "gene_id": "fixed", "content": "First text about wombats."},
    {**RICH, "gene_id": "fixed", "content": "Second text about numbats.", "domains": ["numbat"], "entities": [],
     "source_id": "/work/quokka/other.md", "key_values": []},
    {**RICH, "gene_id": "fixed", "content": "Third text, tags again.", "entities": ["Straße", "İstanbul", "quokka"]},
    {"content": "Many entities at once.", "domains": ["many"], "entities": [f"entity{n}" for n in range(20)]},
    {"content": "Shares two with the one before.", "domains": ["many"], "entities": ["entity1", "ENTITY2", "x"]},
    # "cache" and "policy" stand in many documents of the fixture.
    {"content": "A note on cache policy.", "domains": ["cache"], "entities": ["cache", "policy", "ttl", "redis"]},
    {**RICH, "content": "Built output of the quokka.", "source_id": "C:\\work\\dist\\quokka.js"},
    {"content": "sparse words " * 200, "complement": "short"},
    {"content": "half sparse " * 40, "domains": ["one"], "complement": "A summary that is longer than fifty characters."},
    {"content": "日本語のテキスト 🚀 naïve", "complement": "é", "codons": ["ü"], "domains": ["日本語"],
     "entities": ["ÉTÉ", "ﬁle"], "key_values": ["a=\"1\""], "source_id": "/work/日本語/ﬁle.md"},
    {"content": "", "complement": "", "domains": ["empty"], "entities": ["empty", "nothing"]},
    {"gene_id": "presence:0af3", "content": "An id with a colon.", "domains": ["cymatix:team"], "entities": ["ada"]},
    {"gene_id": "presence:0af3", "content": "An id with a colon, again.", "domains": ["cymatix:team"]},
    {"gene_id": 'qu"ote', "content": "An id with a quote."},
    {"gene_id": 'qu"ote', "content": "An id with a quote, again."},
    {**RICH, "gene_id": "cold", "chromatin": 2, "content": "Stored cold on purpose."},
    {**RICH, "gene_id": "times", "observed_at": 5.0, "mtime": 6.5, "source_kind": "code", "version": 3,
     "volatility_class": "hot", "authority_class": "primary", "support_span": "1-2", "repo_root": "/work",
     "content_hash": "given", "supersedes": "cold", "embedding": [0.5, -1.25], "is_fragment": True,
     "content": "Everything is set."},
    {"gene_id": "verified", "last_verified_at": 7.0, "content": "Verified before."},
    {"gene_id": "busy", "content": "sparse words " * 100, "recent_accesses": [NOW - 10, NOW - 20, NOW - 30]},
    {"gene_id": "popular", "content": "sparse words " * 100, "access_count": 5},
    {"gene_id": "used", "content": "sparse words " * 100, "access_count": 4,
     "recent_accesses": [NOW - 10, NOW - 20, NOW - 4000]},
    {**RICH, "gene_id": "ungated", "gate": False, "source_id": "/work/node_modules/x.js", "content": "Not judged."},
]

TERMS = ["quokka", "wombats", "numbats", "numbat", "entity1", "stra", "naïve", "spars*", "again", "empty", "team"]
PATHS = ["", "a.py", "README.md", "/x/Hero.Test.tsx", "C:\\x\\Config.TOML", "/x/.bashrc", "/x/.env.local", "a b.md",
         "/x/noext", "/x/long.extension", "/x/a.py", "/x/index.html", "https://e.org/page.html", "x/ä.md", "/x/v1.2.tar.gz",
         "/x/build/out.js", "/x/build/.sh", "/x/build/a.sh", "\\x\\BUILD\\y", "/build/", "/x/target/debug/y",
         "/x/target/z", "/x/yarn.lock", "/x/y.min.js", "/x/y.map", "/x/lib.SO", "/x/locale/de/x.po",
         "/x/locale/en/x.po", "/x/locale/deu/x", "/x/locale/germ/x", "/x/dist", "/x/dist/", "/x/pack.idx"]


def gene_of(step: Dict[str, Any]) -> Gene:
    signals = EpigeneticMarkers(created_at=NOW - 50, last_accessed=NOW - 40, access_count=step.get("access_count", 0),
                                recent_accesses=step.get("recent_accesses", []))
    tags = PromoterTags(domains=step.get("domains", []), entities=step.get("entities", []),
                        intent=step.get("intent", ""), summary=step.get("summary", ""),
                        sequence_index=step.get("sequence_index"))
    same = {k: step[k] for k in ("source_id", "repo_root", "source_kind", "observed_at", "mtime", "content_hash",
                                 "volatility_class", "authority_class", "support_span", "last_verified_at", "version",
                                 "supersedes", "embedding", "is_fragment", "key_values") if k in step}
    return Gene(gene_id=step.get("gene_id", ""), content=step["content"], complement=step.get("complement", ""),
                codons=step.get("codons", []), promoter=tags, epigenetics=signals,
                chromatin=ChromatinState(step.get("chromatin", 0)), **same)


def plain(value: Any) -> Any:
    return {"hex": value.hex()} if isinstance(value, bytes) else value


def tables(conn: sqlite3.Connection, ids: List[str]) -> Dict[str, Any]:
    marks = ",".join("?" * len(ids))

    def rows(sql: str, args: List[str] = ids) -> List[List[Any]]:
        return [[plain(v) for v in r] for r in conn.execute(sql.replace("(IDS)", f"({marks})"), args)]

    out = {
        "genes": rows("SELECT gene_id, content, complement, codons, promoter, epigenetics, chromatin, is_fragment, "
                      "embedding, source_id, repo_root, source_kind, observed_at, mtime, content_hash, "
                      "volatility_class, authority_class, support_span, last_verified_at, version, supersedes, "
                      "key_values, compression_tier, last_seen, live_truth_score FROM genes WHERE gene_id IN (IDS)"
                      "ORDER BY rowid"),
        "promoter_index": rows("SELECT gene_id, tag_type, tag_value FROM promoter_index WHERE gene_id IN (IDS)"
                               "ORDER BY rowid"),
        "entity_graph": rows("SELECT entity, gene_id FROM entity_graph WHERE gene_id IN (IDS)ORDER BY 2, 1"),
        "filename_index": rows("SELECT filename_stem, gene_id FROM filename_index WHERE gene_id IN (IDS)ORDER BY 2"),
        "gene_relations": rows("SELECT gene_id_a, gene_id_b, relation, confidence, updated_at FROM gene_relations "
                               "WHERE gene_id_a IN (IDS)ORDER BY 1, 2"),
        "state": rows("SELECT gen, dirty, (SELECT n FROM tag_clean_gen), (SELECT COUNT(*) FROM genes), "
                      "(SELECT COUNT(*) FROM genes_fts_docsize) FROM tagidx_state", []),
    }
    out["found"] = [[t, [r[0] for r in conn.execute(
        "SELECT gene_id FROM genes_fts WHERE genes_fts MATCH ? ORDER BY gene_id", (t if t.endswith("*") else f'"{t}"',))]] for t in TERMS]
    return out


def store_all(path: Path) -> Dict[str, Any]:
    store = KnowledgeStore(path=str(path), **build_genome_kwargs(load_config(str(REPO / "cymatix.toml"))))
    try:
        ids = [store.upsert_doc(gene_of(s), apply_gate=s.get("gate", True)) for s in STEPS]
        store.conn.execute("INSERT INTO genes_fts(genes_fts) VALUES ('integrity-check')")
        gate = [[int(state), reason] for state, reason in (store.apply_density_gate(gene_of(s)) for s in STEPS)]
        return {"ids": ids, "gate": gate, "tables": tables(store.conn, list(dict.fromkeys(ids)))}
    finally:
        store.close()


def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        results = {}
        for kind in ("current", "older"):
            path = Path(tmp) / f"{kind}.db"
            shutil.copy2(FIXTURE, path)
            if kind == "older":
                with closing(sqlite3.connect(path)) as conn:
                    conn.executescript(OLDER_INDEX)
            results[kind] = store_all(path)
    assert results["current"]["ids"] == results["older"]["ids"]
    steps = [{**s, "epigenetics": gene_of(s).epigenetics.model_dump_json()} for s in STEPS]
    parts = {
        "older_index": json.dumps(OLDER_INDEX),
        "steps": "[\n" + ",\n".join(json.dumps(s) for s in steps) + "\n]",
        "ids": json.dumps(results["current"]["ids"]),
        "gate": json.dumps(results["current"]["gate"]),
        **{f"{kind}_tables": "{\n" + ",\n".join(f"{json.dumps(t)}: {json.dumps(rows)}" for t, rows in
                                               r["tables"].items()) + "\n}" for kind, r in results.items()},
        "stems": json.dumps([[p, filename_stem(p)] for p in PATHS]),
        "denied": json.dumps([[p, is_denied_source(p)] for p in PATHS]),
    }
    OUT.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: {v}" for k, v in parts.items()) + "\n}\n",
                   encoding="utf-8", newline="\n")
    print({reason for _, reason in results["current"]["gate"]}, OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
