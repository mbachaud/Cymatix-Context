"""Run one sequence of requests on an engine, and compare what two runs stored.

    python scripts/parity/write_check.py run --engine python --store STORE --out DIR
    python scripts/parity/write_check.py run --engine rust --rust BINARY --store STORE --out DIR
    python scripts/parity/write_check.py compare DIR DIR
    python scripts/parity/write_check.py check --rust BINARY [--store STORE ...]

``check`` does all of it, for both fixture stores unless others are named: it
compares Rust with Python, and as a control Python with itself under another
hash seed.

``run`` works on a copy of STORE and writes ``store.db`` and ``answers.jsonl``
into DIR. Each line of ``tests/parity/sequence.jsonl`` is one request:

    {"at": seconds, "method": "POST", "path": "/context", "body": {...}}

``at`` moves the clock both engines read, counted from ``build_fixture.NOW``.
``"save": {"NAME": "json.path"}`` keeps a value from the answer; a later
``"$NAME"`` in a path or body is replaced with it. ``"stores": true`` waits
until the exchange, which is saved after the answer, is in the store.

Rows match by primary key, or by position in a table without one. Numbers may
differ by a relative 1e-9 and JSON by its spacing, nothing else. Ids that are
random in every run are matched by the order they appear in.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import islice
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cymatix_context.storage.indexes import COMPRESSED_PREFIX
from scripts.parity.build_fixture import ENV, NOW, OUT, REPO
from scripts.parity.client import request, start_python_server, start_rust_server
from scripts.parity.goldens import _MISSING as MISSING
from scripts.parity.goldens import Difference, _first_difference, compare
from scripts.parity.stub_upstream import StubUpstream

SEQUENCE = OUT / "sequence.jsonl"
#: Only the trainer reads these, and it is not part of the Rust engine.
SKIPPED_COLUMNS = {"cwola_log": {"bucket", "bucket_assigned_at", "requery_delta_s"}}
#: Ids the engines draw at random.
RANDOM_IDS = (("participants", "participant_id"), ("hitl_events", "event_id"), ("agents", "agent_id"))
#: Differences reported per table.
SHOWN = 20


# ── the sequence ──────────────────────────────────────────────────────


def load_sequence(path: Path = SEQUENCE) -> List[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def save_values(wanted: Mapping[str, str], body: Any, values: Dict[str, str]) -> None:
    for name, path in wanted.items():
        value = body
        for part in path.split("."):
            value = value[int(part)] if isinstance(value, list) else value[part]
        values[name] = value


def fill(value: Any, values: Mapping[str, str]) -> Any:
    """``value`` with every ``$NAME`` replaced. An unknown name is an error."""
    if isinstance(value, dict):
        return {k: fill(v, values) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, values) for v in value]
    return re.sub(r"\$([A-Z_]+)", lambda m: str(values[m[1]]), value) if isinstance(value, str) else value


# ── running ───────────────────────────────────────────────────────────


def store_of(run_dir: Path) -> Path:
    return run_dir / "store.db"


def _set_clock(path: Path, at: float) -> None:
    # Always the same length and never truncated: a thread of the engine that
    # reads the clock right now sees the old moment or the new one.
    data = f"{NOW + at:020.3f}".encode("ascii")
    with open(path, "r+b" if path.exists() else "wb", buffering=0) as fh:
        fh.write(data)


def _config(out: Path) -> Path:
    """The shipped settings, with no compaction when the clock jumps an hour."""
    text = (REPO / "cymatix.toml").read_text(encoding="utf-8")
    text, changed = re.subn(r"(?m)^compact_interval = \d+", "compact_interval = 1000000000", text)
    if changed != 1:
        raise RuntimeError("cymatix.toml has no compact_interval to replace")
    path = out / "cymatix.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _bring_up_to_date(store: Path) -> None:
    """Open the store once with Python, which adds and repairs what an older
    version left out. The Rust engine asks for such a store."""
    from cymatix_context.knowledge_store import KnowledgeStore

    KnowledgeStore(path=str(store), cover_index_autobuild=False).close()


def _wait_until_stored(store: Path, at: float, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    with closing(sqlite3.connect(f"{store.resolve().as_uri()}?mode=ro", uri=True, timeout=10)) as conn:
        while not conn.execute("SELECT 1 FROM genes WHERE last_seen = ? LIMIT 1", (NOW + at,)).fetchone():
            if time.monotonic() > deadline:
                raise RuntimeError(f"the exchange at {at} was not stored within {timeout:.0f} s")
            time.sleep(0.01)


def run(engine: str, store: Path, out: Path, rust: Optional[Path] = None, hash_seed: str = "0",
        sequence: Path = SEQUENCE) -> Path:
    """Send the sequence to ``engine`` on a copy of ``store``; return ``out``."""
    out.mkdir(parents=True)
    copy, moment = store_of(out), out / "now"
    shutil.copy2(store, copy)
    _bring_up_to_date(copy)
    _set_clock(moment, 0)
    with StubUpstream() as upstream:
        env = {k: v for k, v in ENV.items() if k != "CYMATIX_DISABLE_LEARN"}
        # Ingests are filed under these; the time zone's name depends on the packages Python finds.
        env.update(CYMATIX_USER="parity-user", CYMATIX_TZ="Europe/Berlin")
        env.update(CYMATIX_TEST_NOW=f"@{moment.resolve()}", CYMATIX_SERVER_UPSTREAM=upstream.url,
                   PYTHONHASHSEED=hash_seed)
        start = (lambda *a, **kw: start_rust_server(rust.resolve(), *a, read_only=False, **kw)) if engine == "rust" \
            else start_python_server
        values: Dict[str, str] = {}
        with start(copy, _config(out), env, log=out / "engine.log") as server, \
                open(out / "answers.jsonl", "w", encoding="utf-8", newline="\n") as answers:
            for n, line in enumerate(load_sequence(sequence), 1):
                _set_clock(moment, line["at"])
                answer = request(server.url + fill(line["path"], values), fill(line.get("body"), values),
                                 method=line["method"])
                answers.write(json.dumps({"id": f"w{n:03d}", **answer}, ensure_ascii=False) + "\n")
                if "save" in line:
                    save_values(line["save"], answer["body"], values)
                if line.get("stores"):
                    _wait_until_stored(copy, line["at"])
        (out / "upstream.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in upstream.received), encoding="utf-8", newline="\n")
    return out


# ── comparing ─────────────────────────────────────────────────────────


class _Translate:
    """Turns the random ids of one run into those of the other."""

    def __init__(self, a: sqlite3.Connection, b: sqlite3.Connection) -> None:
        self.ids: Dict[str, str] = {}
        people: List[Tuple[str, str]] = []
        for table, column in RANDOM_IDS:
            both = [[r[0] for r in c.execute(f"SELECT {column} FROM {table} ORDER BY rowid")] if table in _tables(c)
                    else [] for c in (a, b)]
            self.ids.update(zip(*both))
            if table == "participants":
                people = list(zip(*both))
        # Answers show the first 12 characters of a document id, which for a
        # presence note end inside the participant's id. Another id can begin
        # with the same three.
        self._short = {f"presence:{x[:3]}": f"presence:{y[:3]}" for x, y in people}
        whole = "|".join(map(re.escape, self.ids))
        short = "|".join(map(re.escape, self._short))
        short = f"|(?:{short})(?![0-9a-f])" if short else ""
        self._pattern = re.compile(whole + short) if self.ids else None

    def __call__(self, value: Any) -> Any:
        if self._pattern is None or not isinstance(value, str):
            return value
        return self._pattern.sub(lambda m: self.ids.get(m[0]) or self._short[m[0]], value)


def _tables(conn: sqlite3.Connection) -> List[str]:
    """Tables with rows of their own: no virtual table and nothing behind one."""
    rows = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall()
    virtual = [name for name, sql in rows if (sql or "").upper().startswith("CREATE VIRTUAL")]
    return [name for name, _ in rows
            if name not in virtual and not any(name.startswith(f"{v}_") for v in virtual)]


def _columns(conn: sqlite3.Connection, table: str) -> Tuple[List[str], List[str]]:
    """All columns, and those of the primary key."""
    info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [c[1] for c in info], [c[1] for c in sorted((c for c in info if c[5]), key=lambda c: c[5])]


def _parsed(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in ("{", "["):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _compare_row(table: str, key: str, columns: Sequence[str], a: Sequence[Any], b: Sequence[Any],
                 translate: _Translate) -> Optional[Difference]:
    if tuple(a) == tuple(b):
        return None
    skipped = SKIPPED_COLUMNS.get(table, set())
    if table == "session_delivery_log" and any(str(v).startswith("presence:") for v in a):
        skipped = {*skipped, "content_hash"}  # of a text that holds a random id
    for column, x, y in zip(columns, map(translate, a), b):
        if x == y or column in skipped:
            continue
        found = _first_difference(_parsed(x), _parsed(y))
        if found:
            return Difference(key, table, f"{column}{found[0]}", found[1], found[2])
    return None


def _compare_table(table: str, a: sqlite3.Connection, b: sqlite3.Connection,
                   translate: _Translate) -> Iterator[Difference]:
    columns, key = _columns(a, table)
    if columns != _columns(b, table)[0]:
        yield Difference("-", table, "columns", columns, _columns(b, table)[0])
        return
    names = ", ".join(f'"{c}"' for c in columns)
    if not key:
        rows = [c.execute(f'SELECT {names} FROM "{table}" ORDER BY rowid').fetchall() for c in (a, b)]
        for n in range(max(map(len, rows))):
            x, y = (r[n] if n < len(r) else None for r in rows)
            if x is None or y is None:
                yield Difference(f"row {n + 1}", table, "row", MISSING if x is None else "a row",
                                 MISSING if y is None else "a row")
            else:
                found = _compare_row(table, f"row {n + 1}", columns, x, y, translate)
                if found:
                    yield found
        return
    where = " AND ".join(f'"{c}" IS ?' for c in key)
    at = [columns.index(c) for c in key]
    matched = 0
    for x in a.execute(f'SELECT {names} FROM "{table}"'):
        wanted = [translate(x[i]) for i in at]
        y = b.execute(f'SELECT {names} FROM "{table}" WHERE {where}', wanted).fetchone()
        if y is None:
            yield Difference(str(wanted), table, "row", "a row", MISSING)
            continue
        matched += 1
        found = _compare_row(table, str(wanted), columns, x, y, translate)
        if found:
            yield found
    if matched < b.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]:
        known = {tuple(translate(v) for v in r) for r in a.execute(
            f'SELECT {", ".join(key)} FROM "{table}"')}
        for y in b.execute(f'SELECT {", ".join(key)} FROM "{table}"'):
            if tuple(y) not in known:
                yield Difference(str(list(y)), table, "row", MISSING, "a row")


def _compare_order(a: sqlite3.Connection, b: sqlite3.Connection, translate: _Translate) -> Iterator[Difference]:
    """Equal scores are answered in the order documents were stored in."""
    pairs = zip(*(c.execute("SELECT gene_id FROM genes ORDER BY rowid") for c in (a, b)))
    for n, ((x,), (y,)) in enumerate(pairs, 1):
        if translate(x) != y:
            yield Difference(f"row {n}", "genes", "order", x, y)
            return


def _compare_text_index(a: sqlite3.Connection, b: sqlite3.Connection, translate: _Translate) -> Iterator[Difference]:
    counts = [c.execute("SELECT COUNT(*) FROM genes_fts_docsize").fetchone()[0] for c in (a, b)]
    if counts[0] != counts[1]:
        yield Difference("-", "genes_fts", "rows", *counts)
    for conn, side in ((a, "expected"), (b, "actual")):
        try:
            # 1: also compare the index with the text it was made from. A shrunk
            # document fails that by design: only the index has its full text.
            shrunk = conn.execute("SELECT EXISTS (SELECT 1 FROM genes WHERE substr(content, 1, ?) = ?)",
                                  (len(COMPRESSED_PREFIX), COMPRESSED_PREFIX)).fetchone()[0]
            conn.execute("INSERT INTO genes_fts(genes_fts, rank) VALUES ('integrity-check', ?)", (1 - shrunk,))
            conn.rollback()
        except sqlite3.DatabaseError as exc:
            yield Difference(side, "genes_fts", "integrity-check", "an intact index", str(exc))
            return
    yield from islice(_compare_words(a, b, translate), SHOWN)


def _compare_words(a: sqlite3.Connection, b: sqlite3.Connection, translate: _Translate) -> Iterator[Difference]:
    """Every indexed word, in how many documents and how often."""
    if translate.ids:
        return  # a random id is indexed as words that differ between the runs
    for conn in (a, b):
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.words USING fts5vocab(main, genes_fts, row)")
    left, right = (conn.execute("SELECT term, doc, cnt FROM temp.words ORDER BY term") for conn in (a, b))
    x, y = left.fetchone(), right.fetchone()
    while x or y:
        if x == y:
            x, y = left.fetchone(), right.fetchone()
        elif y is None or (x and x[0].encode() < y[0].encode()):
            yield Difference(x[0], "genes_fts", "word", list(x[1:]), MISSING)
            x = left.fetchone()
        elif x is None or y[0].encode() < x[0].encode():
            yield Difference(y[0], "genes_fts", "word", MISSING, list(y[1:]))
            y = right.fetchone()
        else:
            yield Difference(x[0], "genes_fts", "word", list(x[1:]), list(y[1:]))
            x, y = left.fetchone(), right.fetchone()


def compare_stores(a: Path, b: Path) -> List[Difference]:
    """At most ``SHOWN`` differences per table, table by table."""
    for path in (a, b):
        if not path.is_file():
            raise FileNotFoundError(path)
    out: List[Difference] = []
    with closing(sqlite3.connect(a)) as left, closing(sqlite3.connect(b)) as right:
        translate = _Translate(left, right)
        tables = [_tables(left), _tables(right)]
        for table in sorted({*tables[0], *tables[1]}):
            if table not in tables[0] or table not in tables[1]:
                out.append(Difference("-", table, "table", *("a table" if table in t else MISSING for t in tables)))
                continue
            out += [d for d, _ in zip(_compare_table(table, left, right, translate), range(SHOWN))]
        out += _compare_order(left, right, translate)
        out += _compare_text_index(left, right, translate)
    return out


def compare_runs(a: Path, b: Path) -> List[Difference]:
    """Answers, what the model server received, and the stores."""
    with closing(sqlite3.connect(store_of(a))) as left, closing(sqlite3.connect(store_of(b))) as right:
        translate = _Translate(left, right)

    def lines(run_dir: Path, name: str) -> List[Any]:
        text = (run_dir / name).read_text(encoding="utf-8")
        return [json.loads(line) for line in (translate(text) if run_dir is a else text).splitlines()]

    out = compare(lines(a, "answers.jsonl"), lines(b, "answers.jsonl"))
    found = _first_difference(lines(a, "upstream.jsonl"), lines(b, "upstream.jsonl"))
    if found:
        out.append(Difference("-", "upstream", *found))
    return out + compare_stores(store_of(a), store_of(b))


def check(rust: Path, stores: Sequence[Path], out: Path) -> int:
    """How many differences there are in both comparisons, printed per store."""
    kinds = {"python": ("python", "0"), "rust": ("rust", "0"), "control": ("python", "4711")}
    jobs = [(store, kind) for store in stores for kind in kinds]

    def one(job: Tuple[Path, str]) -> Path:
        store, kind = job
        engine, seed = kinds[kind]
        return run(engine, store, out / f"{store.stem}-{kind}", rust if engine == "rust" else None, seed)

    with ThreadPoolExecutor(3) as pool:
        done = dict(zip(jobs, pool.map(one, jobs)))
    total = 0
    for store in stores:
        for kind in ("rust", "control"):
            differences = compare_runs(done[store, "python"], done[store, kind])
            total += len(differences)
            print(f"{store.stem}: python against {kind}, {len(load_sequence())} requests, "
                  f"{len(differences)} differences")
            for d in differences[:SHOWN]:
                print(d)
    return total


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    runner = actions.add_parser("run")
    runner.add_argument("--engine", choices=("python", "rust"), required=True)
    runner.add_argument("--rust", type=Path, metavar="BINARY")
    runner.add_argument("--store", type=Path, required=True, help="copied, never changed")
    runner.add_argument("--out", type=Path, required=True, help="a folder that does not exist yet")
    runner.add_argument("--hash-seed", default="0")
    runner.add_argument("--sequence", type=Path, default=SEQUENCE)
    comparer = actions.add_parser("compare")
    comparer.add_argument("a", type=Path)
    comparer.add_argument("b", type=Path)
    checker = actions.add_parser("check")
    checker.add_argument("--rust", type=Path, metavar="BINARY", required=True)
    checker.add_argument("--store", type=Path, action="append", help="default: both fixture stores")
    checker.add_argument("--out", type=Path, help="keep the runs in this new folder")
    args = parser.parse_args(argv)
    if args.action == "check":
        stores = args.store or [OUT / "store.db", OUT / "store-parties.db"]
        if args.out:
            args.out.mkdir(parents=True)
            return 1 if check(args.rust, stores, args.out) else 0
        with tempfile.TemporaryDirectory(prefix="cymatix-writes-", ignore_cleanup_errors=True) as tmp:
            return 1 if check(args.rust, stores, Path(tmp)) else 0
    if args.action == "run":
        if (args.engine == "rust") != bool(args.rust):
            parser.error("--rust goes with --engine rust")
        run(args.engine, args.store, args.out, args.rust, args.hash_seed, args.sequence)
        print(f"{args.engine}: {len(load_sequence(args.sequence))} requests, {args.out}")
        return 0
    differences = compare_runs(args.a, args.b)
    print(f"{len(differences)} differences")
    for d in differences:
        print(d)
    return 1 if differences else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
