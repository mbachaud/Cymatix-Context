"""The commands of ``cymatix`` have the flags of ``cymatix``, and those that are gone say so.

What they print is compared by ``scripts/parity/cli_check.py``.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

import pytest

from scripts.parity import tape
from scripts.parity.build_fixture import REPO
from scripts.parity.client import NO_WINDOW, clean_env
from tests.test_rust_ingest_command import BINARY

pytestmark = pytest.mark.skipif(BINARY is None, reason="no cymatix program")

PYTHON = [sys.executable, "-m", "cymatix_context.cli"]
RUST = [str(BINARY)]
READING = [["query"], ["packet"], ["refresh-targets"], ["document", "get"], ["document", "preview"], ["gene", "get"], ["gene", "preview"],
           ["diag", "corpus"], ["diag", "bed"], ["config", "show"], ["status"], ["trace", "export"], ["compare"],
           ["mcp", "install"], ["mcp", "install-skill"], ["mcp", "install-plugin"], ["mcp", "remove"]]


def ran(program, *args, cwd=None):
    env = clean_env({"PYTHONPATH": str(REPO), "PYTHONUTF8": "1", "COLUMNS": "200"})
    return subprocess.run([*program, *args], capture_output=True, text=True, encoding="utf-8", timeout=60, env=env, cwd=cwd, creationflags=NO_WINDOW)


def flags(text: str) -> set:
    return set(re.findall(r"(?<![\w-])--[a-z][a-z-]+", text))


@pytest.mark.parametrize("command", READING, ids=" ".join)
def test_same_flags(command):
    def known():
        python = ran(PYTHON, *command, "--help")
        assert python.returncode == 0
        # In the lines of the flags only: descriptions name flags of other commands.
        return sorted({flag for line in python.stdout.splitlines() if re.match(r"\s+-", line) for flag in flags(line)})
    rust = ran(RUST, *command, "--help")
    assert rust.returncode == 0, rust.stderr
    assert sorted(flags(rust.stdout)) == tape.answer(command, known)


@pytest.mark.parametrize("command", ["neighbors", "bench"])
def test_what_is_gone_says_so(command, tmp_path):
    for args in ([], ["a question", "--k", "3", "--json"], ["--help"]):
        done = ran(RUST, command, *args, cwd=tmp_path)
        assert done.returncode == 2
        assert done.stdout == ""
        assert re.fullmatch(rf"cymatix {command} is gone: .+\n", done.stderr)
    assert not os.listdir(tmp_path)


def test_without_a_command_it_shows_all_of_them(tmp_path):
    done = ran(RUST, cwd=tmp_path)
    assert done.returncode == 1
    listed = set(re.findall(r"^  ([a-z-]+)  ", done.stderr, re.M))
    assert {command[0] for command in READING} - {"gene"} <= listed
    assert not listed & {"neighbors", "bench"}
