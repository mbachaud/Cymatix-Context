"""A bed from files to numbers: built, noted in the store, asked over HTTP, ranked."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from scripts import build_bed
from scripts.parity import board
from scripts.parity.client import start_rust_server
from scripts.parity.fixture import REPO
from tests.test_rust_ingest_command import BINARY

pytestmark = pytest.mark.skipif(BINARY is None, reason="cymatix is not built")
TEXTS = {"cache.md": "The redis cache keeps an answer for thirty seconds.", "backup.md": "Every night the backup copies the store to a second disk.",
         "sub/colour.txt": "The lighthouse is painted green and white."}


def test_a_bed_is_built_and_asked(tmp_path, monkeypatch):
    monkeypatch.setenv("CYMATIX_CONFIG", "nowhere.toml")  # of this shell, so not of the bed
    for name, text in TEXTS.items():
        path = tmp_path / "corpus" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    bed = tmp_path / "bed" / "small.db"
    build = ["--program", str(BINARY), "--corpus", str(tmp_path / "corpus"), "--out", str(bed)]
    assert build_bed.main(build) == 0
    with closing(sqlite3.connect(bed)) as conn:
        ids = dict(conn.execute("SELECT source_id, gene_id FROM genes"))
        event, settings, count = conn.execute("SELECT event, config_json, gene_count FROM bed_provenance").fetchone()
    assert (event, count) == ("build", 3) and json.loads(settings)["tagger_version"] == build_bed.tagger_version()
    target = json.loads((bed.parent / "manifest.json").read_text(encoding="utf-8"))["targets"]["small"]
    assert target["files"] == 3 and target["identity_sha256"]
    with pytest.raises(SystemExit):
        build_bed.main(build)  # it is there already

    gold = next(i for source, i in ids.items() if source.endswith("backup.md"))
    (tmp_path / "q.json").write_text(json.dumps({"needles": [{"name": "n", "query": "when does the backup run"}]}), encoding="utf-8")
    (tmp_path / "g.json").write_text(json.dumps({"n": [gold]}), encoding="utf-8")
    with start_rust_server(BINARY.resolve(), bed, REPO / "cymatix.toml", {"CYMATIX_STAGE_DUMP": "1"}, log=tmp_path / "log") as server:
        assert board.main(["run", "--url", server.url, "--bed", "small", "--questions", str(tmp_path / "q.json"), "--gold", str(tmp_path / "g.json"),
                           "--out", str(tmp_path / "run/small.jsonl"), "--rank-dump", "5"]) == 0
    row = json.loads((tmp_path / "run/small.jsonl").read_text(encoding="utf-8"))
    assert row["delivered_gold"] == 1 and row["ranked_gene_ids"][0] == gold
