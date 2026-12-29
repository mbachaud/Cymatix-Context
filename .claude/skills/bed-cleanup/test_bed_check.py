"""Tests for bed_check.py. Run: python -m pytest .claude/skills/bed-cleanup/test_bed_check.py -q"""
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import bed_check  # noqa: E402

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def make_bed(path, ids=("a", "b", "c"), built="2026-12-01T00:00:00Z", sha="s1", notes="spacy", provenance=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.execute("create table genes (gene_id text primary key)")
    c.executemany("insert into genes values (?)", [(i,) for i in ids])
    if provenance:
        c.execute("create table bed_provenance (id integer primary key, at_utc text, event text, git_sha text,"
                  " git_dirty int, ingest_c int, config_json text, notes text)")
        c.execute("insert into bed_provenance values (1,?,'build',?,0,4,'{}',?)", (built, sha, notes))
    c.commit()
    c.close()
    return path


def write_manifest(bed, finished, tagger=2):
    (bed.parent / "manifest.json").write_text(json.dumps(
        {"targets": {bed.stem: {"finished_at": finished, "tagger_version": tagger}}}), encoding="utf-8")


def test_copy_passes_even_after_bookkeeping_writes(tmp_path):
    main = make_bed(tmp_path / "main/x.db")
    (tmp_path / "dup").mkdir()
    dup = tmp_path / "dup/x.db"
    shutil.copy(main, dup)
    c = sqlite3.connect(dup)
    c.execute("create index extra on genes(gene_id)")
    c.commit()
    c.close()
    assert bed_check.compare(dup, main)[0]


def test_same_documents_from_another_build_fail(tmp_path):
    main = make_bed(tmp_path / "main/x.db", notes="spacy")
    dup = make_bed(tmp_path / "dup/x.db", notes="rules")
    ok, why = bed_check.compare(dup, main)
    assert not ok and "build" in why


def test_variant_edited_after_the_build_fails(tmp_path):
    main = make_bed(tmp_path / "main/x.db")
    c = sqlite3.connect(main)
    c.execute("create table harmonic_links (a text, b text)")
    c.execute("create table health_log (x int)")
    c.commit()
    c.close()
    (tmp_path / "dup").mkdir()
    dup = tmp_path / "dup/x.db"
    shutil.copy(main, dup)
    c = sqlite3.connect(dup)
    c.execute("insert into health_log values (1)")  # bookkeeping: ignored
    c.commit()
    assert bed_check.compare(dup, main)[0]
    c.execute("insert into harmonic_links values ('a', 'b')")
    c.commit()
    c.close()
    ok, why = bed_check.compare(dup, main)
    assert not ok and "harmonic_links" in why


def test_missing_documents_fail(tmp_path):
    main = make_bed(tmp_path / "main/x.db", ids=("a", "b"))
    dup = make_bed(tmp_path / "dup/x.db")
    ok, why = bed_check.compare(dup, main)
    assert not ok and "document" in why


def test_missing_main_and_self_compare_fail(tmp_path):
    bed = make_bed(tmp_path / "x.db")
    assert not bed_check.compare(bed, tmp_path / "gone.db")[0]
    assert not bed_check.compare(bed, bed)[0]


def test_empty_beds_fail(tmp_path):
    main = make_bed(tmp_path / "main/x.db", ids=())
    dup = make_bed(tmp_path / "dup/x.db", ids=())
    assert not bed_check.compare(dup, main)[0]


def test_documents_waiting_in_the_duplicates_wal_are_seen(tmp_path):
    main = make_bed(tmp_path / "main/x.db")
    (tmp_path / "dup").mkdir()
    dup = tmp_path / "dup/x.db"
    shutil.copy(main, dup)
    c = sqlite3.connect(dup)
    c.execute("pragma journal_mode=wal")
    c.execute("pragma wal_autocheckpoint=0")
    c.execute("insert into genes values ('only-here')")
    c.commit()
    ok, why = bed_check.compare(dup, main)
    c.close()
    assert not ok and "document" in why


def test_manifest_gives_lineage_when_there_is_no_build_row(tmp_path):
    main = make_bed(tmp_path / "main/x.db", provenance=False)
    dup = make_bed(tmp_path / "dup/x.db", provenance=False)
    assert not bed_check.compare(dup, main)[0]  # unknown lineage is not a pass
    write_manifest(main, "t1")
    write_manifest(dup, "t1")
    assert bed_check.compare(dup, main)[0]
    write_manifest(dup, "t2")
    assert not bed_check.compare(dup, main)[0]


def test_byte_identical_files_pass_without_lineage(tmp_path):
    main = make_bed(tmp_path / "main/x.db", provenance=False)
    (tmp_path / "dup").mkdir()
    dup = tmp_path / "dup/x.db"
    shutil.copy(main, dup)
    assert not bed_check.compare(dup, main)[0]
    assert bed_check.compare(dup, main, full_hash=True)[0]


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "cymatix_context").mkdir(parents=True)

    def git(*a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(r), *a], check=True,
                              capture_output=True, text=True, creationflags=NOWIN).stdout.strip()

    def commit(name, text):
        (r / name).write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-m", name)
        return git("rev-parse", "HEAD")

    git("init", "-b", "main")
    return r, commit


def test_staleness_verdicts(tmp_path, repo):
    r, commit = repo
    first = commit("cymatix_context/tagger.py", "TAGGER_VERSION = 2\n")
    bed = make_bed(tmp_path / "bed/x.db", sha=first)
    write_manifest(bed, "t1", tagger=2)
    commit("README.md", "unrelated")
    assert bed_check.staleness(bed, r, "main")[0] == "CURRENT"
    commit("cymatix_context/codons.py", "chunking = 'new'\n")
    verdict, detail = bed_check.staleness(bed, r, "main")
    assert verdict == "REVIEW" and "codons.py" in detail
    commit("cymatix_context/tagger.py", "TAGGER_VERSION = 3\n")
    assert bed_check.staleness(bed, r, "main")[0] == "OUTDATED"


def test_a_bed_of_the_python_builder_is_judged_by_the_rust_tagger(tmp_path, repo):
    r, commit = repo
    bed = make_bed(tmp_path / "bed/x.db", sha=commit("cymatix_context/tagger.py", "TAGGER_VERSION = 3\n"))
    write_manifest(bed, "t1", tagger=3)
    (r / "rust/cymatix-core/src/tagger").mkdir(parents=True)
    commit("rust/cymatix-core/src/tagger/mod.rs", "pub const TAGGER_VERSION: i64 = 3;\n")
    assert bed_check.staleness(bed, r, "main")[0] == "REVIEW"
    commit("rust/cymatix-core/src/tagger/mod.rs", "pub const TAGGER_VERSION: i64 = 4;\n")
    assert bed_check.staleness(bed, r, "main")[0] == "OUTDATED"


def test_staleness_is_unknown_without_a_usable_commit(tmp_path, repo):
    r, commit = repo
    commit("cymatix_context/tagger.py", "TAGGER_VERSION = 2\n")
    assert bed_check.staleness(make_bed(tmp_path / "a/x.db", sha="0" * 40), r, "main")[0] == "UNKNOWN"
    assert bed_check.staleness(make_bed(tmp_path / "b/x.db", provenance=False), r, "main")[0] == "UNKNOWN"
