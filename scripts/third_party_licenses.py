"""Writes THIRD-PARTY-LICENSES.txt: the libraries inside ``cymatix`` and their licenses.

    python scripts/third_party_licenses.py

Run it after a change of ``rust/Cargo.lock``; a test fails when it is out of
date. The file goes into every archive and wheel, as those licenses ask for.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "THIRD-PARTY-LICENSES.txt"
NAMES = ("license", "licence", "copying", "copyright", "notice", "unlicense")
LINE = "=" * 80
HEAD = """Cymatix contains the libraries below. Some are only used for one system, for
building or for tests. SQLite, which is in libsqlite3-sys, is in the public
domain. Written by scripts/third_party_licenses.py.
"""


def _texts(folder: Path) -> List[str]:
    found = [p for p in sorted(folder.iterdir()) if p.is_file() and p.name.lower().startswith(NAMES) and p.suffix not in (".rs", ".html")]
    texts = [p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n") for p in found]
    return ["\n".join(line.rstrip() for line in text.strip("\n\f").split("\n")) for text in texts]


def text() -> str:
    asked = ["cargo", "metadata", "--locked", "--format-version", "1", "--manifest-path", str(ROOT / "rust" / "Cargo.toml")]
    packages = json.loads(subprocess.run(asked, capture_output=True, check=True).stdout)["packages"]
    alike: Dict[str, List[str]] = {}
    lines = []
    for package in sorted((p for p in packages if p["source"]), key=lambda p: (p["name"], p["version"])):
        name = f"{package['name']} {package['version']}"
        texts = _texts(Path(package["manifest_path"]).parent)
        lines.append(f"{name}: {package['license'] or 'see its text'}" + (f", {package['repository']}" if package["repository"] else ""))
        if not texts and package["authors"]:
            lines.append(f"    by {', '.join(package['authors'])}; it comes without a text")
        for one in texts:
            alike.setdefault(one, []).append(name)
    parts = [f"{LINE}\n{', '.join(dict.fromkeys(names))}\n{LINE}\n\n{one}\n" for one, names in alike.items()]
    return "\n".join([HEAD, *lines, "", *parts])


if __name__ == "__main__":
    TARGET.write_text(text(), encoding="utf-8", newline="\n")
    print(f"{TARGET.name}: {TARGET.stat().st_size:,} bytes")
