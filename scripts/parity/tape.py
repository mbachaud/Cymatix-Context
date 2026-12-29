"""What the Python version answered in a test, in the order it was asked.

``answer(key)`` gives the recorded answer to the next question of the running
test, with this computer's names where the recording has <USER> and the like.
There is one recording for each test file, and one more for a system where
Python answered otherwise.
"""
from __future__ import annotations

import base64
import getpass
import json
import os
import re
import socket
import sys
from pathlib import Path
from typing import Any, Dict, List

from scripts.parity import recorded

SYSTEM = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
#: What is of this computer, by its name in a recording.
_HERE = {"<PROJECT>": str(recorded.OUT.parents[1]), "<HOME>": str(Path.home()), "<COMPUTER>": socket.gethostname(), "<USER>": getpass.getuser(),
         # The computer as a party: Cymatix shortens a long name.
         "<PARTY>": socket.gethostname().strip().lower()[:64]}

_tapes: Dict[str, Dict[str, List[List[Any]]]] = {}
_at: Dict[str, int] = {}


def _test() -> tuple[str, str]:
    """``("test_parity_security", "test_sign_in[x]")``. One that sets up for several belongs to the first."""
    name = os.environ["PYTEST_CURRENT_TEST"].rsplit(" (", 1)[0]
    file, _, test = name.partition("::")
    return re.split(r"[\\/]", file)[-1].removesuffix(".py"), test


def _here(value: Any) -> Any:
    if isinstance(value, dict):
        return {_here(k): _here(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_here(v) for v in value]
    if isinstance(value, str):
        for name, here in _HERE.items():
            value = value.replace(name, here)
    return value


def _tape(file: str) -> Dict[str, List[List[Any]]]:
    if file not in _tapes:
        own = f"tests/{file}-{SYSTEM}"
        _tapes[file] = recorded.load_json(own if recorded.has(own) else f"tests/{file}-linux")
    return _tapes[file]


def answer(key: Any) -> Any:
    """The next answer in the running test, as it comes back from JSON. ``key`` says what was asked."""
    file, test = _test()
    key = json.loads(json.dumps(key))
    answers, at = _tape(file).get(test, []), _at.get(f"{file}::{test}", 0)
    # Python may have been asked more or less often until it was ready.
    if at and answers[at - 1][0] == key and (at == len(answers) or answers[at][0] != key):
        return _here(answers[at - 1][1])
    while at < len(answers) and answers[at][0] != key and at and answers[at][0] == answers[at - 1][0]:
        at += 1
    if at >= len(answers) or answers[at][0] != key:
        raise AssertionError(f"Python was never asked {key} here, but {answers[at][0] if at < len(answers) else 'nothing more'}")
    _at[f"{file}::{test}"] = at + 1
    return _here(answers[at][1])


def file(key: Any, to: Path) -> Path:
    """Like ``answer`` for a file, written to ``to``."""
    to.write_bytes(base64.b64decode(answer(key)))
    return to
