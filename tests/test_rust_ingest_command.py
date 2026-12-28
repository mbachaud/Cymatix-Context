"""``cymatix ingest`` against ``cymatix ingest``: same files, report and exit code.

What the two store is compared by ``scripts/parity/ingest_check.py``. Needs a built ``cymatix``: ``CYMATIX_RS`` names
it, else the newest one in ``rust/target``.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from scripts.parity import recorded, tape

REPO = Path(__file__).resolve().parents[1]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NAME = "cymatix.exe" if sys.platform == "win32" else "cymatix"

#: The folders that are left out unless asked for.
LEFT_OUT = (".cache", ".coverage", ".git", ".gradle", ".hg", ".idea", ".mypy_cache", ".next", ".nuxt", ".parcel-cache", ".pytest_cache", ".ruff_cache", ".svn", ".terraform", ".tox", ".turbo", ".venv", ".vscode", "__pycache__", "bower_components", "build", "dist", "env", "htmlcov", "node_modules", "out", "site-packages", "target", "vendor", "venv", "virtualenv")


def _binary() -> Path | None:
    if os.environ.get("CYMATIX_RS"):
        return Path(os.environ["CYMATIX_RS"])
    built = [p for p in (REPO / "rust" / "target" / kind / NAME for kind in ("debug", "release")) if p.exists()]
    return max(built, key=lambda p: p.stat().st_mtime, default=None)


BINARY = _binary()
pytestmark = pytest.mark.skipif(BINARY is None and not os.environ.get("CYMATIX_RS"), reason="cymatix is not built")


@pytest.fixture
def folder(tmp_path):
    """Files in and out of skipped folders, in an order that depends on how paths are sorted."""
    root = tmp_path / "files"
    names = ["b.md", "A.md", "a/z.md", "a-b/z.md", "a.b/z.md", "B/one.MD", "B/two.txt", "deep/er/x.py", "deep/er/no.exe", "pkg.egg-info/x.md", ".hidden/x.md",
             ".md", "noext", "\u00fcber/stra\u00dfe.md"]
    names += [f"{d}/in.md" for d in LEFT_OUT] + ["sub/Node_Modules/in.md", "mine/in.md"]
    for n, name in enumerate(names):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"Note {n} about the redis cache at {name}.\n", encoding="utf-8")
    return root


def run(engine, folder, out, *args, cwd=None, env=None):
    """``(exit code, stdout, stderr, sources in the order they were stored)``."""
    out.mkdir()
    program = [str(BINARY)] if engine == "rust" else [sys.executable, "-m", "cymatix_context.cli"]
    full = {k: v for k, v in os.environ.items() if not k.startswith("CYMATIX_")}
    full |= {"CYMATIX_CONFIG": str(REPO / "cymatix.toml"), "CYMATIX_GENOME_PATH": str(out / "store.db"), "PYTHONPATH": str(REPO), "PYTHONUTF8": "1", **(env or {})}
    done = subprocess.run([*program, "ingest", str(folder), *args], cwd=cwd or out, env=full, capture_output=True, text=True, encoding="utf-8", timeout=120,
                          creationflags=NO_WINDOW)
    sources = []
    if (out / "store.db").exists():
        with closing(sqlite3.connect(out / "store.db")) as conn:
            sources = [r[0] for r in conn.execute("SELECT source_id FROM genes ORDER BY rowid")]
    return done.returncode, done.stdout, done.stderr, sources


def both(folder, tmp_path, *args, **kwargs):
    """What Python did when this was recorded, and what Rust does, with FOLDER for the place of the files."""
    names = recorded.Names([(Path(folder), "FOLDER")] if Path(folder).is_absolute() else [], {})

    def named(engine):
        code, out, err, sources = run(engine, folder, tmp_path / engine, *args, **kwargs)
        return [code, names(out), names(err), [names(source) for source in sources]]
    return [tape.answer([str(names(str(folder))), *args], lambda: named("python")), named("rust")]


CASES = {
    "one folder": ["--no-sidecars"],
    "recursive": ["--recursive", "--no-sidecars"],
    "everything": ["-r", "--no-default-excludes", "--no-sidecars"],
    "own folders": ["-r", "--exclude-dir", "MINE", "--exclude-dir", "b", "--no-sidecars"],
    "endings": ["-r", "--ext", "PY", "--ext", ".Txt", "--no-sidecars"],
    "nothing matches": ["-r", "--ext", ".rs"],
}


@pytest.mark.parametrize("args", CASES.values(), ids=CASES.keys())
def test_same_files_in_the_same_order(folder, tmp_path, args):
    python, rust = both(folder, tmp_path, "--json", *args)
    assert rust[0] == python[0] and rust[3] == python[3], rust[2]
    assert json.loads(rust[1]) == json.loads(python[1])
    assert rust[1] == python[1]  # and written the same way


#: Python builds no indexes without its extension, which is not made here any more. With it, it ended its report with
#: this line, and this is what it said about them (recorded 2026-12-25).
WITHOUT_EXTENSION = {"CYMATIX_NATIVE": "0"}
INDEX_LINE = "  sidecars: tagidx, tantivy\n"
INDEX_REPORT = {"errors": [], "skipped": None, "tagidx": {"bytes": 768, "gen": 1, "n_docs": 11, "n_postings": 32, "n_skipped": 0, "n_tags": 11},
                "tantivy": {"gen": 1, "n_docs": 11, "schema": "v2"}}


def test_same_text_report(folder, tmp_path):
    python, rust = both(folder, tmp_path, "--recursive", "--workers", "1", env=WITHOUT_EXTENSION)
    assert (rust[0], rust[1]) == (python[0], python[1] + INDEX_LINE), rust[2]


def test_paths_are_written_alike(folder, tmp_path):
    for n, path in enumerate(["files", "./files/", "files/deep/..", ".", "files/A.md", "files//a"]):
        (tmp_path / str(n)).mkdir()
        def sources(engine):
            place = tmp_path / str(n) / engine
            return run(engine, path, place, "-r", "--no-sidecars", "--json", cwd=tmp_path, env={"CYMATIX_GENOME_PATH": str(place / "store.db")})[3]
        found = [tape.answer(path, lambda: sources("python")), sources("rust")]
        assert found[1] == found[0] and found[0], path


def test_the_index_report_has_the_same_parts(folder, tmp_path):
    report = json.loads(run("rust", folder, tmp_path / "rust", "-r", "--json")[1])["sidecars"]
    for part in ("tagidx", "tantivy"):
        assert Path(report[part].pop("path")).parent == tmp_path / "rust"
        report[part].pop("seconds")
    assert report == INDEX_REPORT


def test_errors(tmp_path):
    missing = both(tmp_path / "not-there", tmp_path)
    assert missing[1][:3] == missing[0][:3] and missing[1][0] == 1
    for extra, named in ((["--okf"], "--okf"), (["--bundle-id", "x"], "require --okf")):
        code, _, err, sources = run("rust", tmp_path, tmp_path / named.strip("- ").replace(" ", "-"), *extra)
        assert code == 1 and named in err and not sources


def test_a_file_that_cannot_be_read_is_reported(folder, tmp_path):
    (folder / "gone.md").symlink_to(folder / "nowhere.md") if sys.platform != "win32" else None
    if sys.platform == "win32":
        import msvcrt
        with open(folder / "gone.md", "w+b") as held:
            held.write(b"locked by somebody else")
            held.flush()
            held.seek(0)
            msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 100)
            code, out, _, sources = run("rust", folder, tmp_path / "rust", "--json", "--no-sidecars")
            held.seek(0)
            msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, 100)
    else:
        code, out, _, sources = run("rust", folder, tmp_path / "rust", "--json", "--recursive", "--no-sidecars")
    report = json.loads(out)
    assert code == 1 and report["ok"] is False
    assert [Path(e["file"]).name for e in report["errors"]] == ["gone.md"]
    assert report["files_processed"] == len(sources) > 1


def test_settings_it_does_not_have_are_refused(folder, tmp_path):
    config = tmp_path / "own.toml"
    config.write_text("[ingestion]\nsymbol_graph = true\n", encoding="utf-8")
    code, _, err, _ = run("rust", folder, tmp_path / "rust", env={"CYMATIX_CONFIG": str(config)})
    assert code == 1 and "symbol_graph" in err and not (tmp_path / "rust" / "store.db").exists()
