"""What the Python version did, kept in ``tests/parity/recorded`` for the checks of the Rust program.

Nothing is added here any more: the last Python version is at the tag
``tombstone/python-engine``, with the commands that recorded this. What it did
depends on the system in some places (the order of files, separators): such a
recording is there once for Windows and once for every other system.

Paths, ports and names of the computer it was recorded on are placeholders.
"""
from __future__ import annotations

import hashlib
import io
import json
import lzma
import re
import sys
import tarfile
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Tuple

from scripts.parity.fixture import OUT

FOLDER = OUT / "recorded"
SYSTEM = "windows" if sys.platform == "win32" else "posix"


# ── files ─────────────────────────────────────────────────────────────


def has(name: str) -> bool:
    return (FOLDER / f"{name}.xz").is_file()


def load(name: str) -> bytes:
    path = FOLDER / f"{name}.xz"
    if not path.is_file():
        raise FileNotFoundError(f"{path}: nothing was recorded for this")
    return lzma.decompress(path.read_bytes())


def load_json(name: str) -> Any:
    return json.loads(load(name))


def load_files(name: str, folder: Path) -> Path:
    """Unpacks an archive of several files into ``folder``."""
    with tarfile.open(fileobj=io.BytesIO(load(f"{name}.tar")), mode="r") as tar:
        for member in tar.getmembers():
            path = (folder / member.name).resolve()
            if not member.isfile() or not path.is_relative_to(folder.resolve()):
                raise RuntimeError(f"{name}: {member.name} is no file, or outside the folder")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(tar.extractfile(member).read())  # type: ignore[union-attr]
    return folder


def start_store(name: str, to: Path) -> Path:
    """A fixture store as Python leaves it after opening it once."""
    to.parent.mkdir(parents=True, exist_ok=True)
    to.write_bytes(load(f"start/{name}"))
    return to


# ── what may differ ───────────────────────────────────────────────────


class Names:
    """Puts names in place of the folders and ports of one run."""

    def __init__(self, folders: Iterable[Tuple[Path, str]], ports: Mapping[int, str]) -> None:
        self._folders: Dict[str, str] = {}
        for folder, name in folders:
            for path in (str(folder), folder.as_posix()):
                self._folders[path.replace("\\", "\\\\")] = self._folders[path] = name
        self._ports = dict(ports)

    def __call__(self, text: str) -> str:
        for path in sorted(self._folders, key=len, reverse=True):
            text = text.replace(path, self._folders[path])
        for port, name in self._ports.items():
            text = re.sub(rf"(?<!\d){port}(?!\d)", name, text)
        return text


def plain(value: Any) -> Any:
    """``value`` as it comes back from JSON, with bytes as their hash."""
    if isinstance(value, bytes):
        return f"sha256:{hashlib.sha256(value).hexdigest()}"
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    return [plain(v) for v in value] if isinstance(value, (list, tuple)) else value
