"""What the Python engine did, kept in ``tests/parity/recorded`` for the checks of the Rust program.

Each check has a ``record`` command, which runs Python and writes here, and a
``check`` command, which only reads. What the Python version did depends on the
system in some places (the order of files, separators): such a recording is
kept once for Windows and once for every other system.

Nothing here may name the computer it was recorded on: paths and ports become
placeholders, and ``save`` refuses what still holds one.
"""
from __future__ import annotations

import getpass
import hashlib
import io
import json
import lzma
import re
import socket
import sys
import tarfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Tuple

from scripts.parity.build_fixture import OUT

FOLDER = OUT / "recorded"
SYSTEM = "windows" if sys.platform == "win32" else "posix"


# ── files ─────────────────────────────────────────────────────────────


def save(name: str, data: bytes) -> None:
    """Writes ``recorded/NAME.xz``; the same bytes give the same file."""
    if found := traces_of_this_computer(data):
        raise RuntimeError(f"{name} holds {found}; nothing recorded")
    path = FOLDER / f"{name}.xz"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(lzma.compress(data, preset=9))
    print(f"recorded {path.relative_to(OUT.parent.parent).as_posix()}: {path.stat().st_size:,} bytes")


def has(name: str) -> bool:
    return (FOLDER / f"{name}.xz").is_file()


def load(name: str) -> bytes:
    path = FOLDER / f"{name}.xz"
    if not path.is_file():
        raise FileNotFoundError(f"{path}: nothing was recorded for this")
    return lzma.decompress(path.read_bytes())


def save_json(name: str, value: Any) -> None:
    save(name, json.dumps(value, ensure_ascii=False, indent=0).encode("utf-8"))


def load_json(name: str) -> Any:
    return json.loads(load(name))


def save_files(name: str, files: Mapping[str, Path]) -> None:
    """Several files or folders as one archive. Alike ones, such as copies of a store, take the space of one."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for inside, path in sorted(files.items()):
            for one in sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]:
                at = inside if one == path else f"{inside}/{one.relative_to(path).as_posix()}"
                info = tarfile.TarInfo(at)
                info.size = one.stat().st_size
                with open(one, "rb") as fh:
                    tar.addfile(info, fh)
    save(f"{name}.tar", raw.getvalue())


def load_files(name: str, folder: Path) -> Path:
    """Unpacks what ``save_files`` wrote into ``folder``."""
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


def traces_of_this_computer(data: bytes) -> List[str]:
    """The home folder, the project's folder, the computer's name or that of its user in ``data``."""
    home = Path.home()
    paths = {str(p) for p in (home, OUT.parents[1])} | {p.as_posix() for p in (home, OUT.parents[1])}
    paths |= {p.replace("\\", "\\\\") for p in paths}
    # As a word: a short name can be part of any other word.
    words = {socket.gethostname(), *({getpass.getuser()} if len(getpass.getuser()) > 3 else ())}
    lower = data.lower()
    return sorted({p for p in paths if p.lower().encode() in lower}
                  | {w for w in words if re.search(rb"(?<![a-z0-9])" + re.escape(w.lower().encode()) + rb"(?![a-z0-9])", lower)})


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
