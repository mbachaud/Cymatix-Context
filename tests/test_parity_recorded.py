"""What Python did is there for the checks of the Rust program, and they notice what differs."""
from __future__ import annotations

import io
import subprocess
import sys
import tarfile

import pytest

from scripts.parity import cli_check, ingest_check, recorded, trace_check
from scripts.parity.client import NO_WINDOW, Server

@pytest.mark.parametrize("name", ["../out.txt", "/out.txt", "a/../../out.txt", "C:/out.txt", "link"])
def test_an_archive_cannot_write_outside_its_folder(monkeypatch, tmp_path, name):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        info = tarfile.TarInfo(name)
        if name == "link":
            info.type, info.linkname = tarfile.SYMTYPE, "../out.txt"
        tar.addfile(info, io.BytesIO())
    monkeypatch.setattr(recorded, "load", lambda _: raw.getvalue())
    (tmp_path / "in").mkdir()
    if name == "C:/out.txt" and sys.platform != "win32":
        pytest.skip("an ordinary name here")
    with pytest.raises(RuntimeError, match="outside"):
        recorded.load_files("bad", tmp_path / "in")


def test_what_was_never_recorded_is_an_error():
    with pytest.raises(FileNotFoundError, match="nothing was recorded"):
        recorded.load("nothing")


def test_folders_and_ports_get_names(tmp_path):
    names = recorded.Names([(tmp_path, "OUT"), (tmp_path / "a", "A")], {4711: "PORT"})
    escaped = str(tmp_path / "a").replace("\\", "\\\\")
    assert names(f"{tmp_path / 'a'} {escaped} {tmp_path.as_posix()} :4711 14711") == "A A OUT :PORT 14711"


def test_the_command_lines_are_the_recorded_ones():
    assert [case.name for case in cli_check.cases()] == [one["name"] for one in recorded.load_json(f"commands-{recorded.SYSTEM}")]


@pytest.mark.parametrize("change", [{"code": 7}, {"out": "x"}, {"left": []}, {"store": "none"}, {"files": {"receipt.json": "{}"}}])
def test_a_command_that_does_something_else_is_reported(tmp_path, change):
    case = cli_check.cases()[0]
    kept = {k: v for k, v in recorded.load_json(f"commands-{recorded.SYSTEM}")[0].items() if k != "name"}
    stores = {"store.db": recorded.start_store("store.db", tmp_path / "store.db")}
    kept["store"] = "start"
    assert cli_check.differences(case, cli_check.Seen(**kept), cli_check.Seen(**kept), stores) == []
    assert cli_check.differences(case, cli_check.Seen(**kept), cli_check.Seen(**{**kept, **change}), stores)


def test_a_broken_chain_is_noticed(tmp_path):
    text = recorded.load_json("trace")["metadata_file"]
    path = tmp_path / "packets.jsonl"
    path.write_text(text, encoding="utf-8", newline="\n")
    assert trace_check.is_intact(path)
    path.write_text(text.replace('"level":"metadata"', '"level":"full"', 1).replace('"level": "metadata"', '"level": "full"', 1), encoding="utf-8", newline="\n")
    assert not trace_check.is_intact(path)


def test_there_is_a_recorded_store_for_every_place():
    for place in ingest_check.PLACES:
        assert recorded.load(f"ingest-{place}.db").startswith(b"SQLite format 3")


def test_there_is_a_recorded_launcher_for_every_system():
    for system in ("windows", "posix"):
        assert len(recorded.load_json(f"launcher-{system}")) > 100
        assert len(recorded.load_json(f"commands-{system}")) > 200


@pytest.mark.parametrize("one, other, same", [
    ('"score": 2.5193453908841154e-19,', '"score": 2.519345390884115e-19,', True),
    ("mean 0.1234567891234 of 3", "mean 0.1234567891235 of 3", True),
    ("mean 0.123 of 3", "mean 0.124 of 3", False),
    ("3 of 5", "4 of 5", False),
    ("0.5 a", "0.5 b", False),
    ("0.5", "0.5 0.5", False),
    ("version 0.15.0", "version 0.15.00", False),
])
def test_only_the_last_digits_of_a_number_may_differ(one, other, same):
    """Two systems round the last one differently."""
    assert cli_check.is_same_text(one, other) is same


@pytest.mark.parametrize("system", ["windows", "posix"])
def test_no_recorded_dashboard_knows_the_size_of_a_disk(system):
    def volumes(value, name=""):
        if isinstance(value, dict):
            if name == "volume":
                yield from value.values()
            for key, inner in value.items():
                yield from volumes(inner, key)
        elif isinstance(value, list):
            for inner in value:
                yield from volumes(inner)
        elif isinstance(value, str) and "SPACE of" in value:
            yield from (line.strip() for line in value.split("\n") if "SPACE of" in line)

    found = set(map(str, volumes(recorded.load_json(f"launcher-{system}"))))
    assert found and found <= {"number", "str", "SPACE of SPACE"}, found


def test_a_server_that_ends_on_its_own_is_explained(tmp_path, capsys):
    log = tmp_path / "log"
    log.write_text("the last words", encoding="utf-8")
    process = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], creationflags=NO_WINDOW)
    process.wait(timeout=60)
    with pytest.raises(ConnectionError), Server("http://127.0.0.1:1", process, log):
        raise ConnectionError("refused")
    said = capsys.readouterr().err
    assert "exit code 3" in said and "the last words" in said
