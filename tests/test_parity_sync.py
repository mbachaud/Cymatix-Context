"""Folder sync: after the same edits, renames and deletions as in Python, the same report and store after every pass.

The path of a folder is in the store and in some ids, so it is always the same one. Needs a built ``cymatix``: ``CYMATIX_RS`` names it, else the newest one in ``rust/target``.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import urllib.request
from contextlib import closing
from pathlib import Path

import pytest

from scripts.parity import tape
from scripts.parity.build_fixture import NOW, REPO
from scripts.parity.client import start_rust_server
from scripts.parity.ingest_check import PLACE, PLACES
from scripts.parity.write_check import compare_stores
from tests.test_rust_ingest_command import BINARY

pytestmark = pytest.mark.skipif(BINARY is None, reason="cymatix is not built")

NOTE = "Ada Lovelace moved the redis cache of {0} to sqlite. The ttl = 30 seconds and port = 6379 stay as they are for {0}."
SETTINGS = dict(enabled=True, interval_s=100_000.0, max_files_per_pass=8, max_file_bytes=60_000, exclude=["skipped", ".git"], include=[".md", ".PY", ".txt"])


def long(name, parts=4):
    """A text of several blocks; each part is a block of its own."""
    return "\n\n".join(f"## Part {n} of {name}\n\n" + " ".join(f"{NOTE.format(name)} Step {n}{k}." for k in range(22)) for n in range(parts))


class Folder:
    """The synced folders, with a clock for file times that never repeats."""

    def __init__(self, base: Path) -> None:
        self.base, self.clock = base, 1_700_000_000_123_456_700

    def write(self, name, text, encoding="utf-8"):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode(encoding))
        self.touch(name)

    def touch(self, name):
        self.clock += 1_234_567_800
        os.utime(self.base / name, ns=(self.clock, self.clock))

    def delete(self, *names):
        for name in names:
            path = self.base / name
            shutil.rmtree(path) if path.is_dir() else path.unlink()

    def rename(self, old, new):
        (self.base / new).parent.mkdir(parents=True, exist_ok=True)
        (self.base / old).rename(self.base / new)


class Rust:
    def __init__(self, tmp: Path, roots, **settings) -> None:
        config = tmp / "sync.toml"
        text = (REPO / "cymatix.toml").read_text(encoding="utf-8")
        assert "\n[sync]" in text
        lines = [f"{k} = {json.dumps(v)}" for k, v in {**SETTINGS, **settings, "roots": [str(r) for r in roots]}.items()]
        head, tail = text.split("\n[sync]", 1)
        rest = tail[tail.index("\n["):] if "\n[" in tail else ""
        config.write_text(head + "\n[sync]\n" + "\n".join(lines) + "\n" + rest, encoding="utf-8")
        self.store = tmp / "rust.db"
        env = {"CYMATIX_TEST_NOW": str(int(NOW)), "CYMATIX_PARTY_ID": "parity-caller"}
        self.server = start_rust_server(BINARY.resolve(), self.store, config, env, log=tmp / "rust.log", read_only=False)

    def ask(self, path, body=None):
        request = urllib.request.Request(self.server.url + path, data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=60) as reply:
            return json.loads(reply.read())

    def wait_for_the_first_pass(self):
        deadline = time.monotonic() + 30
        while not self.ask("/sync/status")["last_pass"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)


def without_lease(store: Path, to: Path) -> Path:
    """A copy of ``store`` that does not name the process that syncs it."""
    to.unlink(missing_ok=True)
    with closing(sqlite3.connect(store)) as source, closing(sqlite3.connect(to)) as target:
        source.backup(target)
        target.execute("DELETE FROM sync_lock")
        target.commit()
        target.execute("VACUUM")
    return to


class Python:
    """What Python did when this was recorded."""

    def __init__(self, tmp: Path, roots, **settings) -> None:
        self.tmp, self.live = tmp, LivePython(tmp, roots, **settings) if tape.IS_RECORDING else None

    def run_pass(self, **how):
        return tape.answer(["pass", how], lambda: self.live.worker.run_pass(**how).to_dict())

    def status(self):
        return tape.answer("status", lambda: self.live.worker.status())

    def ingest(self, body):
        if self.live:
            from cymatix_context.identity.ownership import Owner
            self.live.manager.ingest(body["content"], "text", body["metadata"], owner=Owner(body["party_id"]))

    def store(self) -> Path:
        """Its store at this moment."""
        return tape.file("store", self.tmp / "python-copy.db", lambda: without_lease(self.live.store, self.tmp / "live-copy.db").read_bytes())

    def lease(self) -> list:
        """The row that says who syncs, as another computer would have left it."""
        with closing(sqlite3.connect(self.live.store)) as conn:
            row, = conn.execute("SELECT * FROM sync_lock").fetchall()
        return ["elsewhere:1:python" if value == self.live.worker.holder else value for value in row]

    def close(self):
        if self.live:
            self.live.manager.close()
            self.live.worker.close()


class LivePython:
    def __init__(self, tmp: Path, roots, **settings) -> None:
        from cymatix_context.config import SyncConfig, load_config
        from cymatix_context.context_manager import CymatixContextManager
        from cymatix_context.sync import SyncWorker
        self.store = tmp / "python.db"
        config = load_config(str(REPO / "cymatix.toml"))
        config.genome.path = str(self.store)
        self.manager = CymatixContextManager(config)
        self.worker = SyncWorker(self.manager, SyncConfig(**{**SETTINGS, **settings, "roots": [str(r) for r in roots]}))


def plain(report):
    return {k: v for k, v in report.items() if k not in ("started_at", "duration_s")}


def stores_differ(tmp: Path, python: Python, rust: Rust):
    return compare_stores(python.store(), without_lease(rust.store, tmp / "rust-copy.db"))


@pytest.fixture
def pinned(monkeypatch):
    monkeypatch.setenv("CYMATIX_TEST_NOW", str(int(NOW)))
    monkeypatch.setenv("CYMATIX_COVER_INDEX_AUTOBUILD", "0")


@pytest.fixture
def place():
    """The folder that is synced. Its path is in the recorded stores."""
    base = PLACES[PLACE].with_name("cymatix-parity-sync")
    try:
        base.mkdir()
    except FileExistsError:
        pytest.fail(f"{base} exists: another run uses it, or one was stopped. Remove it if none runs")
    try:
        yield base
    finally:
        shutil.rmtree(base)


def test_the_same_edits_give_the_same_store(tmp_path, pinned, place):
    folder = Folder(place)
    roots = [folder.base / "one", folder.base / "two", folder.base / "absent"]
    shared = long("shared", 3)
    folder.write("one/a.md", NOTE.format("a"))
    folder.write("one/b/long.md", long("long"))
    folder.write("one/b/Copy.md", shared)
    folder.write("one/z.py", "def moved(cache):\n    return cache.redis\n")
    folder.write("one/skipped/no.md", "never read")
    folder.write("one/no.exe", b"MZ")
    folder.write("two/copy.md", shared)
    folder.write("two/windows.txt", NOTE.format("windows").replace(". ", ".\r\n\r\n"))
    python, rust = Python(tmp_path, roots), Rust(tmp_path, roots)
    try:
        rust.wait_for_the_first_pass()
        reports = [plain(python.run_pass()), plain(rust.ask("/sync/status")["last_pass"])]
        assert reports[1] == reports[0] and reports[0]["ingested"] == 6
        assert stores_differ(tmp_path, python, rust) == []

        def step(what, allow=False, **expected):
            """Both run a pass; ``expected`` makes sure that the step tests what it says."""
            theirs = plain(python.run_pass(allow_mass_delete=allow))
            ours = plain(rust.ask("/sync/rescan", {"allow_mass_delete": allow}))
            assert ours == theirs, what
            assert {k: theirs[k] for k in expected} == expected, what
            assert stores_differ(tmp_path, python, rust) == [], what

        step("nothing changed", unchanged=6, ingested=0)
        folder.touch("one/a.md")
        step("touched only", unchanged=6, ingested=0)
        folder.write("one/b/long.md", long("long").replace("Part 2 of long", "Part two of long"))
        step("one block of four changed", ingested=1, tombstoned=1)
        folder.write("one/b/long.md", "Now it is short, about docker.")
        step("a file became one block", ingested=1)
        folder.write("two/copy.md", shared + "\n\nAnd a line about docker of its own.")
        step("a copy got a line more", ingested=1, restored=1)
        folder.write("one/bytes.md", b"\xef\xbb\xbfcaf\xe9 \xff about the redis cache")
        folder.write("one/empty.md", "")
        folder.write("one/big.md", "x" * 60_001)
        step("odd files", ingested=2, skipped=1)
        folder.rename("one/a.md", "one/moved/a.md")
        step("a rename", ingested=1, deleted=1)
        folder.delete("one/b/Copy.md")
        step("one of two copies deleted", deleted=1)
        folder.write("one/back.md", shared)
        step("hidden or not, the text is ingested again", ingested=1)
        folder.delete("one/moved/a.md", "one/back.md", "one/z.py")
        step("too many are gone", guard_tripped=True, deleted=0)
        step("still", guard_tripped=True)
        step("meant to be gone", allow=True, deleted=3)
        for n in range(11):
            folder.write(f"two/many/{n}.md", shared if n % 2 else NOTE.format(n))
        step("more than one pass may do", pending=3)
        step("the rest", pending=0)
        folder.write("two/many/1.md", "Something else about sqlite.")
        folder.write("two/many/3.md", "And else about sqlite.")
        step("two of many copies changed", ingested=1, tombstoned=2)
        folder.write("absent/new.md", NOTE.format("new"))
        step("the missing folder is there", ingested=1)
        shutil.rmtree(folder.base / "absent")
        step("and gone again: nothing is hidden", deleted=0)
        status, theirs = rust.ask("/sync/status"), python.status()
        for found in (status, theirs):
            found["last_pass"] = plain(found["last_pass"])
            assert found.pop("holder").split(":")[1].isdigit()
        assert status == theirs
        assert status["missing_roots"] == [str(roots[2])] and status["guard_trips"] == 2

        # A party has its own copy of a text that is synced later. An edit drops a block of both.
        body = {"content": long("long"), "party_id": "ann", "metadata": {"path": str(roots[0] / "b" / "long.md")}}
        rust.ask("/ingest", body)
        python.ingest(body)
        with closing(sqlite3.connect(python.store())) as conn:
            assert conn.execute("SELECT COUNT(*) FROM gene_attribution").fetchone()[0] == 5
        folder.write("one/b/long.md", long("long"))
        assert plain(rust.ask("/sync/rescan", {})) == plain(python.run_pass())
        folder.write("one/b/long.md", long("long", 3))
        theirs, ours = plain(python.run_pass()), plain(rust.ask("/sync/rescan", {}))
        assert ours == theirs and ours["tombstoned"] > 1
        copies = [tmp_path / f"{n}.db" for n in ("p", "r")]
        for store, copy in zip((python.store(), rust.store), copies):
            with closing(sqlite3.connect(store)) as source, closing(sqlite3.connect(copy)) as target:
                source.backup(target)
                # The endpoint also records who ingested.
                for table in ("sync_lock", "gene_attribution", "participants", "parties", "agents", "orgs"):
                    target.execute(f"DELETE FROM {table}")
                target.commit()
        assert compare_stores(*copies) == []
    finally:
        rust.server.stop()
        python.close()


def test_it_goes_on_with_a_store_of_the_python_version(tmp_path, pinned, place):
    folder = Folder(place)
    root = folder.base / "one"
    for n in range(4):
        folder.write(f"one/{n}.md", NOTE.format(n))
    python = Python(tmp_path, [root])
    try:
        assert python.run_pass()["ingested"] == 4
        shutil.copyfile(python.store(), tmp_path / "rust.db")
        lease = tape.answer("lease", python.lease)
    finally:
        python.close()
    with closing(sqlite3.connect(tmp_path / "rust.db")) as conn:
        conn.execute(f"INSERT INTO sync_lock VALUES ({', '.join('?' * len(lease))})", lease)
        conn.commit()
    rust = Rust(tmp_path, [root])
    try:
        rust.wait_for_the_first_pass()
        # Python's lease is a moment old, and the clock stands still.
        assert rust.ask("/sync/status")["last_pass"]["lock_held_by"] in lease
    finally:
        rust.server.stop()
    with closing(sqlite3.connect(tmp_path / "rust.db")) as conn:
        conn.execute("DELETE FROM sync_lock")
        conn.commit()
    rust = Rust(tmp_path, [root])
    try:
        rust.wait_for_the_first_pass()
        report = rust.ask("/sync/status")["last_pass"]
        assert (report["unchanged"], report["ingested"]) == (4, 0)
        with closing(sqlite3.connect(tmp_path / "rust.db")) as conn:
            assert conn.execute("SELECT COUNT(*) FROM sync_lock").fetchone()[0] == 1
        hidden = rust.ask("/admin/genes/tombstone", {"source_id": str(root / "1.md")})
        assert hidden["tombstoned"] == len(hidden["gene_ids"]) == 1
    finally:
        rust.server.stop()


def test_off_by_default(tmp_path):
    rust = Rust(tmp_path, [tmp_path], enabled=False)
    try:
        assert rust.ask("/sync/status") == rust.ask("/sync/rescan", {}) == {"enabled": False}
        with closing(sqlite3.connect(rust.store)) as conn:
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'sync_%'").fetchone()
    finally:
        rust.server.stop()
