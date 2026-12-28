"""What the Python version answered in a test, in the order it was asked.

``answer(key, live)`` gives the recorded answer to the next question of the
running test, with this computer's names where the recording has <USER> and the
like. With ``CYMATIX_RECORD=1`` it calls ``live`` and keeps what that
gives. There is one recording for each test file, and one more for a system
where Python answered otherwise.
"""
from __future__ import annotations

import atexit
import base64
import getpass
import json
import os
import re
import socket
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from scripts.parity import recorded

IS_RECORDING = os.environ.get("CYMATIX_RECORD") == "1"
SYSTEM = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")

_tapes: Dict[str, Dict[str, List[List[Any]]]] = {}
_at: Dict[str, int] = {}


def _test() -> tuple[str, str]:
    """``("test_parity_security", "test_sign_in[x]")``. One that sets up for several belongs to the first."""
    name = os.environ["PYTEST_CURRENT_TEST"].rsplit(" (", 1)[0]
    file, _, test = name.partition("::")
    return re.split(r"[\\/]", file)[-1].removesuffix(".py"), test


#: What is of this computer, and its name in a recording.
_HERE = {str(recorded.OUT.parents[1]): "<PROJECT>", str(Path.home()): "<HOME>", socket.gethostname(): "<COMPUTER>", getpass.getuser(): "<USER>"}

#: As Cymatix writes the computer's name when it stands for a party: that is shortened, if it is long.
_PARTY = socket.gethostname().strip().lower()[:64]
if _PARTY != socket.gethostname():
    _HERE[_PARTY] = "<PARTY>"
_THERE = {name: here for here, name in _HERE.items()} | {"<PARTY>": _PARTY}


def _named(value: Any, names: Dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {_named(k, names): _named(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [_named(v, names) for v in value]
    if isinstance(value, str):
        for old, new in names.items():
            # A short name can be part of any other word.
            value = re.sub(rf"(?<!\w){re.escape(old)}(?!\w)", lambda _: new, value)
    return value


def _tape(file: str) -> Dict[str, List[List[Any]]]:
    if file not in _tapes:
        here = f"tests/{file}-{SYSTEM}"
        _tapes[file] = {} if IS_RECORDING else recorded.load_json(here if recorded.has(here) else f"tests/{file}-linux")
    return _tapes[file]


def answer(key: Any, live: Optional[Callable[[], Any]] = None) -> Any:
    """The next answer in the running test, as it comes back from JSON. ``key`` says what was asked."""
    file, test = _test()
    kept, key = _tape(file), json.loads(json.dumps(key))
    if IS_RECORDING:
        assert live is not None
        value = json.loads(json.dumps(live()))
        kept.setdefault(test, []).append([key, _named(value, _HERE)])
        return value
    answers, at = kept.get(test, []), _at.get(f"{file}::{test}", 0)
    # Python may have been asked more or less often until it was ready.
    if at and answers[at - 1][0] == key and (at == len(answers) or answers[at][0] != key):
        return _named(answers[at - 1][1], _THERE)
    while at < len(answers) and answers[at][0] != key and at and answers[at][0] == answers[at - 1][0]:
        at += 1
    if at >= len(answers) or answers[at][0] != key:
        raise AssertionError(f"Python was never asked {key} here, but {answers[at][0] if at < len(answers) else 'nothing more'}")
    _at[f"{file}::{test}"] = at + 1
    return _named(answers[at][1], _THERE)


def file(key: Any, to: Path, live: Optional[Callable[[], bytes]] = None) -> Path:
    """Like ``answer`` for a file, written to ``to``."""
    def packed() -> str:
        assert live is not None
        data = live()
        if found := recorded.traces_of_this_computer(data):
            raise RuntimeError(f"{key} holds {found}")
        return base64.b64encode(data).decode()
    to.write_bytes(base64.b64decode(answer(key, packed)))
    return to


def _save() -> None:
    for file, tests in _tapes.items():
        recorded.save_json(f"tests/{file}-{SYSTEM}", tests)


if IS_RECORDING:
    atexit.register(_save)
