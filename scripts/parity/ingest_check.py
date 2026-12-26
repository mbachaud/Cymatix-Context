"""Ingest one folder with two engines and compare the stores, row by row.

    python scripts/parity/ingest_check.py folder DIR
    python scripts/parity/ingest_check.py build --engine python --folder DIR --out STORE
    python scripts/parity/ingest_check.py build --engine rust --rust BINARY --folder DIR --out STORE
    python scripts/parity/ingest_check.py compare STORE STORE
    python scripts/parity/ingest_check.py record [--place macos]
    python scripts/parity/ingest_check.py check --rust BINARY

``folder`` writes the awkward files: they are made here and not kept in git,
which would change line ends and bytes that are no text. ``record`` keeps the
store Python makes of them, if Python under another hash seed makes the same
one. ``check`` compares Rust with it and needs no Python engine.

Both engines have to read the same folder: its path is in the store, and the
ids of some documents are made from it. So there is one fixed ``PLACES`` for
each system. On macOS the path differs from the one it is recorded on:
``record --place macos`` runs on Linux where ``/private/tmp`` can be written.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Union

if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.parity import recorded
from scripts.parity.build_fixture import ENV, NOW, REPO, TOPICS
from scripts.parity.client import NO_WINDOW, clean_env
from scripts.parity.write_check import MISSING, compare_stores, settle

__all__ = ["MISSING", "build", "write_folder"]

PLACES = {"windows": Path("C:/Users/Public/cymatix-parity"), "linux": Path("/tmp/cymatix-parity"), "macos": Path("/private/tmp/cymatix-parity")}
PLACE = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
#: Every kind of file in the folder; the command leaves some out by default.
EXTENSIONS = (".md", ".txt", ".json", ".toml", ".yaml", ".py", ".rs", ".js", ".ts", ".tsx", ".go", ".sql")

# ── the folder ────────────────────────────────────────────────────────

PLAIN = ("The path went past the old wall and down to the water where the grass was long and wet. "
         "Nobody had walked there for a while and the gate hung open in the wind. ")
#: Long and with next to no topics, names or facts: the gate shrinks it.
MEADOW = " ".join(["the meadow was quiet and the light went slowly over it while the birds sat in the hedge"] * 14) + "."

PYTHON = '''"""Keep recent answers in memory."""
import time


class AnswerCache:
    """Entries expire after ``ttl`` seconds."""

    ttl = 30
    max_entries: int = 500

    def __init__(self, clock=time.time):
        self.clock = clock
        self.entries = {}

    @property
    def size(self):
        return len(self.entries)

    def get(self, key):
        found = self.entries.get(key)
        return found[1] if found and self.clock() - found[0] < self.ttl else None


def evict(cache, key):
    # def not_a_function(): only a comment
    cache.entries.pop(key, None)
'''
RUST = '''//! Reads the port from the settings.
use std::collections::HashMap;

pub struct Settings { pub port: u16, pub host: String }

impl Settings {
    pub fn read(values: &HashMap<String, String>) -> Option<Self> {
        let port = values.get("port")?.parse().ok()?;
        Some(Self { port, host: values.get("host").cloned().unwrap_or_default() })
    }
}

pub enum Mode { Quiet, Loud(u8) }
'''
JAVASCRIPT = '''const TIMEOUT = 5000;

export function connect(url) {
  return new Promise((resolve) => setTimeout(() => resolve(url), TIMEOUT));
}

class Socket {
  open() { return connect(this.url); }
}

export default Socket;
'''
TYPESCRIPT = '''export interface Invoice { id: string; total: number }
type Currency = "EUR" | "USD";

export class Ledger {
  private rows: Invoice[] = [];
  add(row: Invoice): void { this.rows.push(row); }
  total(currency: Currency = "EUR"): number { return this.rows.reduce((sum, r) => sum + r.total, 0); }
}
'''
TSX = '''export function Badge({ label }: { label: string }) {
  return <span className="badge">{label}</span>;
}

export const Row = (props: { items: string[] }) => <ul>{props.items.map((i) => <li key={i}>{i}</li>)}</ul>;
'''
GO = '''package main

import "fmt"

type Server struct{ Port int }

func (s Server) Run() { fmt.Println("listening on", s.Port) }

func main() { Server{Port: 8080}.Run() }
'''
SQL = "CREATE TABLE invoices (id INTEGER PRIMARY KEY, total REAL, currency TEXT);\nCREATE INDEX by_currency ON invoices(currency);\n"


def _prose(seed: str, paragraphs: int) -> str:
    """Seeded sentences with topics, names, numbers and settings."""
    rng = random.Random(seed)
    names = ["Jeff Skilling", "Bank of America", "Acme Corp.", "Dr. Ada Byron", "NASA", "ProfileCache", "Zürich"]
    out = []
    for n in range(paragraphs):
        words = rng.choice(list(TOPICS.values()))
        sentences = [f"{rng.choice(names)} moved the {rng.choice(words)} {rng.choice(words)} to {rng.randrange(2, 900)} units."
                     f" The {rng.choice(words)} and the {rng.choice(words)} follow, e.g. in step {n}."
                     for _ in range(rng.randrange(2, 7))]
        if n % 5 == 0:
            sentences.append(f"\n- timeout = {rng.randrange(5, 90)}\n- host: 127.0.0.{n % 250}\n- see https://example.com/{words[0]}/{n}")
        out.append(" ".join(sentences))
    return "\n\n".join(out) + "\n"


def folder_files() -> Dict[str, Union[str, bytes]]:
    """Path in the folder -> its text, or its bytes."""
    long_class = "class Ledger:\n    \"\"\"Too big for one block.\"\"\"\n\n" + "\n".join(
        f"    def entry_{n}(self, amount, currency='EUR'):\n        total = amount * {n}\n        return self.post(total, currency)\n"
        for n in range(60))
    deep = "value = " + "[" * 40 + "1" + "]" * 40 + "\n"
    same = "# Shared note\n\nBoth files hold this text about the redis cache and the sqlite index.\n"
    return {
        "guide.md": "# Cache guide\n\nUse redis, then sqlite, then docker. The ttl = 30 seconds.\n\n" + _prose("guide", 6),
        "big.md": _prose("big", 260),
        "windows.md": (_prose("windows", 30).replace("\n", "\r\n")).encode("utf-8"),
        "bom.md": b"\xef\xbb\xbf# Starts with a mark\n\nThe parser keeps it in the text of the first block.\n",
        "latin1.txt": "Caf\u00e9 cr\u00e8me br\u00fbl\u00e9e, 12 \u20ac for the ticket to M\u00fcnchen.\n".encode("cp1252"),
        "broken-end.txt": "Ends inside a character: ".encode() + "\U0001f9ed".encode()[:3],
        "scripts.txt": "\u0130stanbul and \u00c5ngstr\u00f6m. \u6e2c\u8a66\u6587\u5b57\u3002 \U0001f9ed Compass \u00df \u017fecret. Total\u0301 sum\u00b2.\n",
        "separators.txt": "one\x0btwo\x0cthree\x1cfour\x85five\u2028six\u2029seven\n \t\n\u00a0\neight\n",
        "empty.txt": b"",
        "spaces.txt": b"  \n\t\n   \n",
        "tiny.txt": "ok",
        "line-3999.txt": "a" * 3999,
        "line-4000.txt": "b" * 4000,
        "line-4001.txt": "c" * 4001,
        "wide-line.txt": "\u6e2c" * 9000,
        "fields/meadow.txt": MEADOW,
        "plain.txt": PLAIN * 60,
        "same-one.md": same,
        "same-two.md": same,
        "sorted/a1.txt": "Lower a, about the network socket.\n",
        "sorted/B2.txt": "Upper b, about the billing invoice.\n",
        "sorted/A3.txt": "Upper a, about the compiler parser.\n",
        "sorted/b4.txt": "Lower b, about the orbit payload.\n",
        "settings.json": json.dumps({"server": {"port": 11437, "host": "127.0.0.1"}, "model": "gemma4:e4b", "names": ["Ada", "Bo"]}, indent=2),
        "package-lock.json": json.dumps({"name": "demo", "lockfileVersion": 3, "packages": {"": {"version": "1.2.3"}}}, indent=2),
        "settings.toml": "[server]\nport = 8080\ntimeout = 12.5\n\n[cache]\nmax_entries = 500\nenabled = true\n",
        "deploy.yaml": "service: billing\nreplicas: 3\nimage: example/billing:1.4.2\nenv:\n  - name: LOG_LEVEL\n    value: debug\n",
        "mail.txt": "From: Ada Byron <ada@example.com>\nTo: ops@example.com\nSubject: Re: outage\nX-Mailer: test\nDate: Mon, 4 May 2026\n\n"
                    "Hi Jeff,\n\nThe gateway was down for 12 minutes. Please restart the proxy.\n\nThanks,\nAda\n",
        "code/cache.py": PYTHON,
        "code/ledger.py": long_class,
        "code/deep.py": deep,
        "code/broken.py": "def half(:\n    return (1,\n\nclass Fine:\n    pass\n",
        "code/literal.py": 'TEXT = """' + "x" * 9000 + '"""\n',
        "code/umlaut.py": "# " + "\u00fc" * 5000 + "\nname = 'Gr\u00fc\u00dfe'\n",
        "code/settings.rs": RUST,
        "code/socket.js": JAVASCRIPT,
        "code/ledger.ts": TYPESCRIPT,
        "code/badge.tsx": TSX,
        "code/server.go": GO,
        "code/server_long.go": GO + "\n".join(f"func step{n}() int {{ return {n} }}\n" for n in range(200)),
        "code/schema.sql": SQL,
    }


def write_folder(folder: Path) -> Path:
    for name, data in folder_files().items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        os.utime(path, (NOW - 86400, NOW - 86400))
    return folder


# ── building ──────────────────────────────────────────────────────────


def build(engine: str, folder: Path, out: Path, rust: Optional[Path] = None, hash_seed: str = "0", workers: int = 1,
          timeout: float = 7200.0) -> Path:
    """Ingest ``folder`` into a new store at ``out`` with the shipped settings and a frozen clock."""
    if out.exists():
        raise FileExistsError(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    env = clean_env({k: ENV[k] for k in ("CYMATIX_TEST_NOW", "CYMATIX_COVER_INDEX_AUTOBUILD", "PYTHONUTF8")})
    env.update(PYTHONHASHSEED=hash_seed, CYMATIX_CONFIG=str(REPO / "cymatix.toml"), CYMATIX_GENOME_PATH=str(out.resolve()),
               PYTHONPATH=str(REPO))
    program = [str(rust.resolve())] if engine == "rust" else [sys.executable, "-m", "cymatix_context.cli"]
    command = [*program, "ingest", str(folder.resolve()), "--recursive", "--json", "--workers", str(workers)]
    for extension in EXTENSIONS:
        command += ["--ext", extension]
    done = subprocess.run(command, cwd=out.parent, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, creationflags=NO_WINDOW)
    if done.returncode or not out.is_file():
        raise RuntimeError(f"{engine} ingest failed ({done.returncode})\n{done.stdout[-2000:]}\n{done.stderr[-2000:]}")
    # The command leaves its last writes in the -wal file; a copy of the store alone would lack them.
    with closing(sqlite3.connect(out)) as conn:
        if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise RuntimeError(f"{out} is still in use")
    return out


# ── the command ───────────────────────────────────────────────────────


def show(name: str, a: Path, b: Path) -> int:
    found = compare_stores(a, b)
    for difference in found:
        print(difference)
    print(f"{name}: {len(found)} differences")
    return len(found)


@contextmanager
def _place(name: str) -> Iterator[Path]:
    """The fixed folder with the files in it, for as long as this takes."""
    base = PLACES[name]
    try:
        base.mkdir()
    except FileExistsError:
        raise SystemExit(f"{base} exists: another check runs, or one was stopped. Remove it if none runs") from None
    try:
        yield write_folder(base / "files")
    finally:
        shutil.rmtree(base)


def record(place: str) -> None:
    with tempfile.TemporaryDirectory(prefix="cymatix-ingest-") as tmp, _place(place) as folder:
        python = build("python", folder, Path(tmp) / "python.db")
        if show("Python under another hash seed", python, build("python", folder, Path(tmp) / "control.db", hash_seed="7")):
            raise RuntimeError("Python differs from itself; nothing recorded")
        recorded.save(f"ingest-{place}.db", settle(python).read_bytes())


def check(rust: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="cymatix-ingest-") as tmp, _place(PLACE) as folder:
        python = Path(tmp) / "python.db"
        python.write_bytes(recorded.load(f"ingest-{PLACE}.db"))
        return 1 if show("Rust against recorded Python", python, build("rust", folder, Path(tmp) / "rust.db", rust=rust)) else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("folder").add_argument("folder", type=Path)
    one = sub.add_parser("build")
    one.add_argument("--engine", choices=("python", "rust"), required=True)
    one.add_argument("--rust", type=Path)
    one.add_argument("--folder", type=Path, required=True)
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--workers", type=int, default=1)
    two = sub.add_parser("compare")
    two.add_argument("stores", type=Path, nargs=2)
    both = sub.add_parser("check")
    both.add_argument("--rust", type=Path, required=True)
    keeper = sub.add_parser("record")
    keeper.add_argument("--place", choices=tuple(PLACES), default=PLACE)
    args = parser.parse_args(argv)
    if args.command == "folder":
        print(write_folder(args.folder))
        return 0
    if args.command == "build":
        if args.engine == "rust" and not args.rust:
            parser.error("--engine rust needs --rust BINARY")
        print(build(args.engine, args.folder, args.out, rust=args.rust, workers=args.workers))
        return 0
    if args.command == "compare":
        return 1 if show(f"{args.stores[1]} against {args.stores[0]}", *args.stores) else 0
    if args.command == "record":
        record(args.place)
        return 0
    return check(args.rust)


if __name__ == "__main__":
    raise SystemExit(main())
