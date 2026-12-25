"""Ingesting the same files twice gives the same store.

Python orders a ``set`` of strings by a hash seed that changes with every
process, so anything an ingest takes from one has to be put in order first.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cymatix_context.tagger import CpuTagger
from scripts.parity.write_check import compare_stores

REPO = Path(__file__).resolve().parents[1]
#: Technical prose and code: many topic terms, many of them equally frequent.
FILES = [*sorted((REPO / "docs" / "clients").glob("*.md")), *sorted((REPO / "docs" / "api").glob("*.md")),
         *sorted((REPO / "cymatix_context" / "storage").glob("*.py"))]

PACK = """
import json, sys
from cymatix_context.codons import CodonChunker
from cymatix_context.tagger import CpuTagger
tagger, chunker, out = CpuTagger(synonym_map={"cache": ["redis", "ttl"]}, tagger_impl="rules"), CodonChunker(), []
for name in sys.argv[1:]:
    kind = "code" if name.endswith(".py") else "text"
    with open(name, encoding="utf-8") as fh:
        for n, strand in enumerate(chunker.chunk(fh.read(), content_type=kind, metadata={"path": name})):
            gene = tagger.pack(strand.content, content_type=kind, source_id=name, sequence_index=n)
            out.append(gene.model_dump(mode="json", exclude={"epigenetics"}))
print(json.dumps(out))
"""

INGEST = """
import sys
from pathlib import Path
from cymatix_context.config import CymatixConfig, GenomeConfig, IngestionConfig, RibosomeConfig
from cymatix_context.context_manager import CymatixContextManager
manager = CymatixContextManager(CymatixConfig(
    ribosome=RibosomeConfig(enabled=False), genome=GenomeConfig(path=sys.argv[1]),
    ingestion=IngestionConfig(backend="cpu", tagger_impl="rules"), synonym_map={"cache": ["redis", "ttl"]}))
for name in sys.argv[2:]:
    kind = "code" if name.endswith(".py") else "text"
    assert manager.ingest(Path(name).read_text(encoding="utf-8"), kind, {"path": name})
manager.close()
"""


def python(code: str, *args: object, seed: str) -> str:
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("CYMATIX_")}, "PYTHONHASHSEED": seed,
           "CYMATIX_TEST_NOW": "1798000000", "PYTHONPATH": str(REPO), "PYTHONUTF8": "1",
           "CYMATIX_COVER_INDEX_AUTOBUILD": "0"}
    done = subprocess.run([sys.executable, "-c", code, *map(str, args)], cwd=REPO, env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=300, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stdout


def test_tags_do_not_depend_on_the_hash_seed():
    first, second = (json.loads(python(PACK, *FILES, seed=seed)) for seed in "12")
    assert len(first) > 50
    assert [g["promoter"]["domains"] for g in first] == [g["promoter"]["domains"] for g in second]
    assert first == second


def test_a_folder_ingested_twice_gives_equal_stores(tmp_path):
    stores = [tmp_path / "a.db", tmp_path / "b.db"]
    for store, seed in zip(stores, "12"):
        python(INGEST, store, *FILES[:12], seed=seed)
    assert compare_stores(*stores) == []


@pytest.mark.parametrize("text, expected", [
    ("Use redis, then sqlite, then docker.", ["redis", "sqlite", "docker"]),
    ("Use docker, then redis, then sqlite.", ["docker", "redis", "sqlite"]),
    ("Use docker, then redis, then sqlite and sqlite.", ["sqlite", "docker", "redis"]),  # frequency comes first
])
def test_ties_go_to_the_term_that_appears_first(text, expected):
    assert CpuTagger(tagger_impl="rules").pack(text).promoter.domains == expected
