"""Record how Python splits files into blocks.

    python scripts/parity/chunk_vectors.py    # writes rust/cymatix-core/tests/data/chunk_vectors.json.gz

Blocks are recorded as ``[characters, is_fragment, SHA-256 of the text]``.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import random
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.cli.cmd_ingest import _content_type_for  # noqa: E402
from cymatix_context.codons import CodonChunker  # noqa: E402
from cymatix_context.encoding import tree_chunker  # noqa: E402
from scripts.parity.ingest_check import folder_files  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "chunk_vectors.json.gz"

SPACES = "\n \t\r\x0b\x0c\x1c\x1f\x85\u00a0\u2028\u3000\u200b"
TEXTS: List[str] = [
    "", " ", "\n", "\n\n", "one", "one\n\ntwo", "one\n \t\n\n\ntwo\n", "one\n\x1c\ntwo", "one\n\u200b\ntwo", "one\r\n\r\ntwo",
    "\n\n" + "a" * 4000,                      # the block before the cut is empty
    "\n\n" + "a" * 3999, "a" * 3999 + "\n\nb", "a" * 3997 + "\n\nb", "a" * 3996 + "\n\nbb", "a" * 8000, "a" * 8001 + "\n\n" + "b" * 10,
    " " * 4100, "x " * 2100, " x" * 2100, "a" * 2000 + "\n\n" + "b" * 1998, "a" * 2000 + "\n\n" + "b" * 1997,
    "\u00e9" * 4001, "\U0001f9ed" * 4000 + "\n\nend", "a" * 4000 + "\n\n\n\n" + " " * 4000 + "\n\nz",
]
CODES: List[str] = [
    "", "x = 1\n", "def a():\n    pass\n", "x = 1\ndef a():\n    pass\nclass B:\n    def c(self): ...\n", "  def indented(): ...\n",
    "type A = int\nexport const b = 2\ninterface C {}\nstruct D;\nasync def e(): ...\n", "define = 3\nclassy = 4\ndef\tx(): ...\n",
    "\r\ndef a(): ...\r\nclass B: ...\r\n", "def a(): ...\x85class B: ...\u2028def c(): ...\n",
    "".join(f"def f{n}():\n    return {n}\n\n" for n in range(400)), "def big():\n" + "    x = 1\n" * 900 + "def after(): ...\n",
    "# only a comment\n" * 300, "class A:\n" + " " * 4000 + "\n", "\u00e9" * 3995 + "\ndef a(): ...\n" + "\u00e9" * 4000,
]
BYTES: List[bytes] = [
    b"", b"plain", b"\xef\xbb\xbfmark", b"caf\xe9 cr\xe8me", b"\xff\xfe", b"\xe2\x82", b"\xe2\x82x", b"\xf0\x9f\xa7", b"\xf0\x9f\xa7\xad!",
    b"\xed\xa0\x80 surrogate", b"\xc0\x80 overlong", b"\xf4\x90\x80\x80", b"\x80\x80a\xc3", b"\xe2\xe2\x82\xac", b"a\r\nb\rc\nd\r", b"\r\r\n\n\r\n",
    b"nul\x00inside", b"\xf8\x88\x80\x80\x80",
]
FILES = ["a.py", "A.PY", "b.Rs", "notes.md", "noext", ".py", "dir.py/readme", "x.tar.kts", "x.tsx", "x.jsx", "x.mjs", "q.SQL", "m.mm", "h.hh",
         "a.json", "script.bash", "a.pyw", "trailing."]


def noise(rng: random.Random) -> str:
    """Paragraph breaks made of every kind of space."""
    return "".join(rng.choice(["w" * rng.randrange(1, 900), rng.choice(SPACES) * rng.randrange(1, 4), "\n", "word "])
                   for _ in range(rng.randrange(1, 40)))


def repository_files(rng: random.Random) -> List[List[str]]:
    """``[path, text]``: files as they are, damaged, and JavaScript read as TypeScript."""
    names = subprocess.run(["git", "ls-files", "*.py", "*.rs", "*.js"], cwd=REPO, capture_output=True, text=True, check=True,
                           timeout=60).stdout.split()
    by = {e: [n for n in names if n.endswith(e) and 4000 < (REPO / n).stat().st_size < 60_000] for e in (".py", ".rs", ".js")}
    out = []
    for extension, count in ((".py", 30), (".rs", 20), (".js", 12)):
        for name in rng.sample(by[extension], min(count, len(by[extension]))):
            text = (REPO / name).read_text(encoding="utf-8")
            out.append([name, text])
            lines = text.splitlines(keepends=True)
            for _ in range(rng.randrange(1, 9)):  # leaves brackets, strings and blocks open
                at = rng.randrange(len(lines))
                del lines[at:at + rng.randrange(1, 4)]
            out.append(["damaged/" + name, "".join(lines)])
            if extension == ".js":
                out += [[name[:-3] + e, text] for e in (".ts", ".tsx", ".jsx")]
    return out


def blocks(text: str, kind: str, path: Optional[str] = None) -> List[Any]:
    strands = CodonChunker().chunk(text, content_type=kind, metadata={"path": path} if path else None)
    assert [s.sequence_index for s in strands] == list(range(len(strands)))
    return [[len(s.content), s.is_fragment, hashlib.sha256(s.content.encode("utf-8")).hexdigest()] for s in strands]


def main() -> int:
    rng = random.Random(3)
    files = [d if isinstance(d, str) else d.decode("utf-8", errors="replace") for d in folder_files().values()]
    texts = [*TEXTS, *(t[:20_000] for t in files), *(noise(rng) for _ in range(200))]
    assert tree_chunker.is_available(), "needs pip install -e .[ast]"
    code = [[n, t] for n, t in zip(folder_files(), files) if n.startswith("code/")]
    code += [[f"edge.{e}", t] for t in CODES for e in ("py", "rs", "js", "ts", "tsx", "go", "unknown", "PYW")]
    code += [["", CODES[3]], [".py", CODES[3]], ["dir.py/file", CODES[3]], ["C:\\work\\A.PY", CODES[3]], *repository_files(rng)]
    syntax = [[path, text, blocks(text, "code", path)] for path, text in code]
    # Without a grammar: what every language but four gets.
    tree_chunker.is_available = lambda: False
    parts: Dict[str, Any] = {
        "text": [[t, blocks(t, "text")] for t in texts],
        "syntax": syntax,
        "patterns": [[t, blocks(t, "code")] for t in [*CODES, *(t[:20_000] for t in files)]],
        "bytes": [[list(b), io.TextIOWrapper(io.BytesIO(b), encoding="utf-8", errors="replace").read(),
                   b.decode("utf-8", errors="replace")] for b in BYTES],
        "files": [[f, _content_type_for(Path(f))] for f in FILES],
    }
    data = json.dumps(parts).encode("utf-8")
    with open(OUT, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as fh:
        fh.write(data)
    print({k: len(v) for k, v in parts.items()}, OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
