"""Edit ``[plugins] disabled`` in cymatix.toml without touching anything else.

A text edit of that one key: comments, ordering and every other setting stay
as written. The result is re-parsed and compared with the original before
it is written (atomically); if anything but ``plugins.disabled`` would
change, nothing is written and ValueError is raised.
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import tomllib
from pathlib import Path
from typing import List, Optional, Tuple

_HEADER_RE = re.compile(r"^\s*\[\s*plugins\s*\]\s*(#.*)?$")
_ANY_HEADER_RE = re.compile(r"^\s*\[")
_KEY_RE = re.compile(r"^\s*disabled\s*=")


def config_path() -> Path:
    """The cymatix.toml the running process reads (see config.load_config)."""
    return Path(os.environ.get("CYMATIX_CONFIG") or "cymatix.toml")


def read_plugins_disabled(path: Path) -> List[str]:
    try:
        raw = tomllib.loads(Path(path).read_text("utf-8"))
    except FileNotFoundError:
        return []
    section = raw.get("plugins")
    if not isinstance(section, dict) or not isinstance(section.get("disabled"), list):
        return []
    return [str(n) for n in section["disabled"]]


def _value_end(lines: List[str], start: int) -> Tuple[int, int]:
    """(line index, column) just past the array value that begins on
    ``lines[start]`` after its '='. Strings and comments are skipped."""
    depth = 0
    began = False
    i = start
    col = lines[start].index("=") + 1
    while i < len(lines):
        line = lines[i]
        j = col
        while j < len(line):
            c = line[j]
            if c == "#":
                break
            if c in ('"', "'"):
                quote = c
                j += 1
                while j < len(line) and line[j] != quote:
                    j += 2 if (quote == '"' and line[j] == "\\") else 1
            elif c == "[":
                depth += 1
                began = True
            elif c == "]":
                depth -= 1
                if began and depth == 0:
                    return i, j + 1
            elif not began and not c.isspace():
                raise ValueError("[plugins] disabled is not an array; edit cymatix.toml by hand")
            j += 1
        i += 1
        col = 0
    raise ValueError("[plugins] disabled has no closing ']'; edit cymatix.toml by hand")


def _render(names: List[str]) -> str:
    return "disabled = [" + ", ".join(json.dumps(n) for n in names) + "]"


def _strip_disabled(doc: dict) -> dict:
    out = copy.deepcopy(doc)
    sec = out.get("plugins")
    if isinstance(sec, dict):
        sec.pop("disabled", None)
        if not sec:
            out.pop("plugins")
    return out


def set_plugins_disabled(path: Path, names: List[str]) -> None:
    path = Path(path)
    names = [str(n) for n in names]
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = b""
    text = raw.decode("utf-8")
    original = tomllib.loads(text)  # invalid TOML raises ValueError: refuse to edit
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()

    header: Optional[int] = next((i for i, ln in enumerate(lines) if _HEADER_RE.match(ln)), None)
    if header is None and "plugins" in original:
        raise ValueError("[plugins] is not written as a table header; edit cymatix.toml by hand")

    if header is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines += ["[plugins]", _render(names)]
    else:
        end = next((i for i in range(header + 1, len(lines)) if _ANY_HEADER_RE.match(lines[i])), len(lines))
        key = next((i for i in range(header + 1, end) if _KEY_RE.match(lines[i])), None)
        if key is None:
            last = header
            for i in range(header + 1, end):
                if lines[i].strip():
                    last = i
            lines.insert(last + 1, _render(names))
        else:
            stop_line, stop_col = _value_end(lines, key)
            indent = lines[key][: len(lines[key]) - len(lines[key].lstrip())]
            tail = lines[stop_line][stop_col:]
            lines[key: stop_line + 1] = [indent + _render(names) + tail]

    new_text = newline.join(lines) + newline
    updated = tomllib.loads(new_text)
    if (updated.get("plugins") or {}).get("disabled") != names or _strip_disabled(updated) != _strip_disabled(original):
        raise ValueError("could not edit [plugins] disabled safely; edit cymatix.toml by hand")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cymatix-toml-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(new_text.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
