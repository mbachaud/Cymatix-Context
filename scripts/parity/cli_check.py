"""Run command lines that Python once ran: same output, exit code and store afterwards.

    python scripts/parity/cli_check.py record
    python scripts/parity/cli_check.py check --rust rust/target/debug/cymatix [--only TEXT]

Each command gets its own copy of a fixture store in a folder of its own, and an empty home folder. The clock stands
still. Two small servers stand in for the lanes of ``compare`` and for what ``status`` asks.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.parity import recorded
from scripts.parity.build_fixture import ENV, OUT, REPO
from scripts.parity.client import NO_WINDOW, clean_env, python_answers
from scripts.parity.goldens import REL_TOL
from scripts.parity.write_check import compare_stores, settle

#: Sections of features the Rust version does not have.
DROPPED_SECTIONS = {"headroom", "hardware", "plr", "vault"}
#: Settings that came after the Python version, by section, and what they may be. The second is the default, shown without a file.
NEW_SETTINGS = {"retrieval": {"fiscal_year_terms": (False,), "filing_search_enabled": (False,), "learn_from_questions": (False,), "packet_combinator": ("", "eps_band")}, "budget": {"matching_parts": (False, True)}, "ingestion": {"squeeze_tables": (False,)}, "know": {"self_calibrate": (False,), "require_marks": (False,)}}
#: Where Claude Desktop keeps its settings, below the home folder.
CLAUDE_DESKTOP = {"win32": "AppData/Roaming/Claude/claude_desktop_config.json", "darwin": "Library/Application Support/Claude/claude_desktop_config.json"}.get(
    sys.platform, ".config/Claude/claude_desktop_config.json")
#: How the two loggers begin a line. Warnings are not compared.
WARNING = re.compile(r"^\[(WARN|ERROR|INFO)")


@dataclass(frozen=True)
class Case:
    args: Tuple[str, ...]
    #: A file of ``tests/parity``, "junk" for a file that is no store, or None.
    store: Optional[str] = "store.db"
    config: str = "shipped"
    #: What only the exit code is compared of: the message names a cause in the words of each language.
    only_code: bool = False
    env: Mapping[str, str] = field(default_factory=dict)
    #: Settings of chat programs: a path in the project or under "home/", and the address in it.
    chats: Mapping[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        shown = " ".join(self.args) or "(nothing)"
        extra = [str(self.store)] * (self.store != "store.db") + [self.config] * (self.config != "shipped") + list(self.env) + list(self.chats)
        return shown + (f"  [{', '.join(extra)}]" if extra else "")


@dataclass
class Ran:
    code: int
    out: str
    err: str
    folder: Path


@dataclass
class Seen:
    """What is left of a run once its folder and its ports have names."""

    code: int
    out: str
    err: str
    #: What ``compare`` and ``trace export`` have written.
    files: Dict[str, Any]
    #: Every file and folder there is afterwards.
    left: List[str]
    #: "none", "start" if the command changed nothing, "junk", or the file it is kept in.
    store: str


# ── what is asked ─────────────────────────────────────────────────────


def _ids() -> Tuple[str, str]:
    """A document with text beyond ASCII, and the longest one."""
    with closing(sqlite3.connect(OUT / "store.db")) as conn:
        one = conn.execute("SELECT gene_id FROM genes WHERE content LIKE '%Straße%' ORDER BY gene_id").fetchone()
        long = conn.execute("SELECT gene_id FROM genes ORDER BY LENGTH(content) DESC, gene_id").fetchone()
    return one[0], long[0]


def cases() -> List[Case]:
    out: List[Case] = []

    def add(*args: str, both_ways: bool = False, **kw: Any) -> None:
        out.append(Case(args, **kw))
        if both_ways:
            out.append(Case((*args, "--json"), **kw))

    one, long = _ids()
    questions = ("what is the cache eviction policy?", "Which port does the server use?", "zzyzx", "tiegroup0", "Straße")
    for store in ("store.db", "store-parties.db"):
        for question in questions[:2]:
            add("query", question, both_ways=True, store=store)
            add("packet", question, both_ways=True, store=store)
            add("refresh-targets", question, both_ways=True, store=store)
        add("diag", "corpus", both_ways=True, store=store)
        add("diag", "bed", "--identity", both_ways=True, store=store)
        add("status", "--no-network", both_ways=True, store=store)
    for question in questions[2:]:
        for command in ("query", "packet", "refresh-targets"):
            add(command, question, both_ways=True)
    for config in ("canonical", "tight", "fulltext"):
        for command in (("query", questions[0]), ("packet", questions[0]), ("refresh-targets", questions[0]),
                        ("diag", "corpus"), ("diag", "bed"), ("document", "get", one), ("status", "--no-network")):
            add(*command, both_ways=True, config=config)
    for k in ("3", "1", "0", "40"):
        add("query", questions[0], "--k", k, "--json")
        add("packet", questions[0], "--max-genes", k, "--json")
    add("query", questions[0], "--k", "-2", "--json")
    add("query", questions[0], "--tier", "focused", both_ways=True)
    add("query", questions[0], "--learn", "--json", env={"CYMATIX_DISABLE_LEARN": "0"})
    add("query", "", "--json")
    add("query", " ", "--json")
    for task in ("plan", "explain", "review", "edit", "debug", "ops", "quote"):
        add("packet", questions[1], "--task-type", task, "--json")
        add("refresh-targets", questions[1], "--task-type", task, "--max-docs", "3")
    add("packet", questions[0], "--include-raw", both_ways=True)
    for name in ("document", "gene"):
        for wanted in (one, long, "0" * 16):
            add(name, "get", wanted, both_ways=True)
            add(name, "preview", wanted, both_ways=True)
        for chars in ("0", "10", "-5", "100000"):
            add(name, "preview", one, "--chars", chars, "--json")
    add("diag", "bed", "--db", "store.db", both_ways=True)
    add("diag", "bed", "--db", "stamped.db", both_ways=True)
    add("diag", "bed", "--db", "nowhere.db", both_ways=True, only_code=True)
    add("plugins", "list")
    add("config", "show")
    add("config", "show", "--text")
    add("config", "show", config="lanes", env={"CYMATIX_ADMIN_TOKEN": "s3cret", "CYMATIX_SERVER_PORT": "4711", "CYMATIX_SERVER_UPSTREAM": "http://me:p@w@far:1/v1?key=k"})
    add("config", "show", "--config", "nowhere.toml")
    add("status", both_ways=True, config="lanes")
    add("status", both_ways=True, env={"CYMATIX_STATUS_URL": "http://127.0.0.1:9", "CYMATIX_LAUNCHER_URL": "http://127.0.0.1:9"})
    add("status", both_ways=True, env={"CYMATIX_STATUS_URL": "http://example.org:80", "CYMATIX_LAUNCHER_URL": "ftp://x"})
    # The server a chat program is set up with comes first, if it is only one.
    two, far = "http://127.0.0.1:PORT/", "http://example.org:1"
    for chats in ({".mcp.json": two}, {"home/.claude.json": two}, {"home/.codex/config.toml": two}, {".mcp.json": two, "home/.codex/config.toml": far},
                  {"home/.claude.json": two, "home/.codex/config.toml": two}, {"home/.gemini/config/mcp_config.json": two, "home/.gemini/config/plugins/"
                  "cymatix-context/mcp_config.json": far}, {".mcp.json": far}, {".mcp.json": ""}, {".mcp.json": "http://a:b@127.0.0.1/?x"},
                  {"home/.cursor/mcp.json": two}, {"CLAUDE_DESKTOP": two}, {"CLAUDE_DESKTOP": far, "home/.claude.json": two}):
        add("status", both_ways=True, chats=chats)
    add("compare", "--lanes", "one,two", "--queries", "questions.txt", "--out", "receipt.json", config="lanes")
    add("compare", "--lanes", "one,two", "--queries", "questions.jsonl", "--max-docs", "3", "--out", "a/b/receipt.json", config="lanes")
    add("compare", "--lanes", "two,one", "--queries", "questions.json", "--out", "receipt.json", "--token", "t", config="lanes")
    add("compare", "--lanes", "one,two", "--queries", "questions.txt", config="lanes")
    for lanes in ("one", "one,one", "one,three", "one,two,stable"):
        add("compare", "--lanes", lanes, "--queries", "questions.txt", config="lanes")
    add("compare", "--lanes", "one,stable", "--queries", "questions.txt", config="lanes", only_code=True,
        env={"CYMATIX_SERVER_PORT": "9"})
    add("compare", "--lanes", "one,two", "--queries", "nowhere.txt", config="lanes", only_code=True)
    add("compare", "--lanes", "one,two", "--queries", "empty.txt", config="lanes")
    add("trace", "export", "--in", "traces", "--out", "shared")
    add("trace", "export", "--in", "traces/packets.jsonl", "--out", "shared")
    add("trace", "export", "--in", "full.jsonl", "--out", "shared")
    add("trace", "export", "--in", "secret.jsonl", "--out", "shared")
    add("trace", "export", "--in", "nowhere", "--out", "shared")
    add("trace", "export", "--in", "shared-empty", "--out", "shared")

    # Nothing there: a question makes an empty store, as Python does.
    for args in (("query", "cache"), ("packet", "cache"), ("refresh-targets", "cache"), ("document", "get", one),
                 ("diag", "corpus"), ("status", "--no-network")):
        add(*args, both_ways=True, store=None)
        add(*args, both_ways=True, store="junk", only_code=True)
    add("diag", "bed", both_ways=True, store=None, only_code=True)
    # What does not fit: only that both refuse.
    for args in ((), ("query",), ("query", "x", "--nope"), ("query", "x", "--k", "many"), ("query", "x", "--tier", "broad"),
                 ("packet", "x", "--task-type", "nope"),
                 ("packet", "x", "--max-genes", "-2"), ("refresh-targets", "x", "--max-docs", "-2"), ("document",), ("document", "get"), ("document", "nope", "x"),
                 ("diag",), ("diag", "nope"), ("config",), ("config", "nope"), ("plugins",), ("plugins", "nope"), ("status", "--nope"), ("compare",),
                 ("trace",), ("trace", "export"), ("nope",)):
        add(*args, only_code=True)
    return out


# ── how it runs ───────────────────────────────────────────────────────


PACKETS = {
    "one": {"verified": [{"gene_id": "a"}, {"gene_id": "b"}], "stale_risk": [{"gene_id": "c"}, {"gene_id": "a"}], "know": {"confidence": 0.75}},
    "two": {"verified": [{"gene_id": "b"}], "stale_risk": [{"gene_id": "a"}, {"gene_id": "d"}], "miss": {"reason": "sparse"}},
}


@contextmanager
def lanes() -> Iterator[Dict[str, int]]:
    """Two servers that answer the same question in different ways, except for one about "same"."""
    servers = {}

    def handler(name: str):
        class Handler(BaseHTTPRequestHandler):
            def answer(self, body: Any) -> None:
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/admin/config-dump":
                    self.answer({"lane": name, "token": self.headers.get("Authorization"), "size": 1e-07, "text": "Straße"})
                elif self.path == "/health":
                    self.answer({"status": "ok"})
                else:
                    self.answer({"cymatix": {"running": name == "one"}})

            def do_POST(self) -> None:
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert asked["ignore_delivered"] is True
                packet = dict(PACKETS["one" if "same" in asked["query"] else name])
                packet["verified"] = packet["verified"][:asked["max_genes"] - 2]
                self.answer(packet)

            def log_message(self, *args: Any) -> None:
                pass
        return Handler

    for name in ("one", "two"):
        servers[name] = ThreadingHTTPServer(("127.0.0.1", 0), handler(name))
        Thread(target=servers[name].serve_forever, daemon=True).start()
    try:
        yield {name: server.server_address[1] for name, server in servers.items()}
    finally:
        for server in servers.values():
            server.shutdown()
            server.server_close()


def _configs(out: Path, ports: Mapping[str, int]) -> Dict[str, Path]:
    shipped = python_answers((REPO / "cymatix.toml").read_text(encoding="utf-8"))
    declared = "".join(f'\n[[lanes]]\nname = "{name}"\nport = {port}\ngenome_path = "{name}/store.db"\n' for name, port in ports.items())
    broken = '\n[[lanes]]\nname = "half"\n\n[[lanes]]\nname = "odd"\nport = "many"\ngenome_path = "x"\n'
    (out / "shipped.toml").write_text(shipped, encoding="utf-8")
    (out / "lanes.toml").write_text(shipped + declared + broken, encoding="utf-8")
    recorded_with = ("canonical", "tight", "fulltext")
    for name in recorded_with:
        (out / f"{name}.toml").write_text(python_answers((OUT / f"config-{name}.toml").read_text(encoding="utf-8")), encoding="utf-8")
    return {name: out / f"{name}.toml" for name in ("shipped", "lanes", *recorded_with)}


def _record(n: int, **more: Any) -> dict:
    return {"schema_version": 0, "event": "packet", "level": "metadata", "packet_id": f"P{n}", "session_id": f"chat{n % 2}",
            "ts": 1700000000.5 + n, "query_hash": f"q{n % 2}", "query_len_terms": 4, "query": None, "prev_hash": "x",
            "replay": {"config_hash": "c", "index_fingerprint": "", "doc_count": 3, "cymatix_version": "1"},
            "chunks": [{"chunk_id": "k", "doc_id": "k", "gene_id": "k", "parent_id": None, "content_hash": "h", "rank": r, "score": 1e-05 * r,
                        "text": None} for r in range(2)],
            "verdict": {"kind": "miss", "reason": "Straße"}, "trace": {"trace_id": "t", "parent_span_id": None, "trace_flags": "01"}, **more}


def _furnish(folder: Path, stores: Mapping[str, Path], case: Case, ports: Mapping[str, int]) -> None:
    """What the commands find in their folder."""
    folder.mkdir(parents=True)
    (folder / "home").mkdir()
    for name, url in case.chats.items():
        if name == "CLAUDE_DESKTOP":
            name = "home/" + CLAUDE_DESKTOP
        path, url = folder / name, url.replace("PORT", str(ports["two"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"command": "x", "env": {"CYMATIX_MCP_URL": url}}
        path.write_text(f'[mcp_servers.cymatix-context.env]\nCYMATIX_MCP_URL = "{url}"\n' if name.endswith("toml")
                        else json.dumps({"mcpServers": {"cymatix-context": entry}}), encoding="utf-8")
    if case.store == "junk":
        (folder / "store.db").write_bytes(b"This is no store. " * 500)
    elif case.store:
        shutil.copy2(stores[case.store], folder / "store.db")
    if "stamped.db" in case.args:
        shutil.copy2(stores["stamped.db"], folder / "stamped.db")
    if case.args[:1] == ("compare",):
        questions = ["how is the cache emptied", "the same for both", "Straße"]
        (folder / "questions.txt").write_text("# a comment\n\n" + "\n".join(questions) + "\n", encoding="utf-8")
        rows = [questions[0], {"question": f"  {questions[1]} "}, {"query": questions[2]}, {"other": 1}, "", 3]
        (folder / "questions.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
        (folder / "questions.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        (folder / "empty.txt").write_text("# nothing\n", encoding="utf-8")
    if case.args[:1] == ("trace",):
        (folder / "traces").mkdir()
        (folder / "shared-empty").mkdir()
        action = {"schema_version": "0", "event": "action", "packet_id": "P2", "orphan": False, "session_id": "chat0", "ts": 1.5, "level": "metadata",
                  "tool_name": "Edit", "args_hash": "a" * 64, "args_keys": ["path"], "trace": {"trace_id": "t"}, "org_id": "acme"}
        lines = {"traces/packets-20260101.jsonl": [_record(1)], "traces/packets.jsonl": [_record(2), action, _record(3)],
                 "full.jsonl": [_record(1), _record(2, level="full", query="who")],
                 "secret.jsonl": [_record(1, verdict={"kind": "ask someone@example.org at 10.0.0.1"})]}
        for name, records in lines.items():
            (folder / name).write_text("\n".join(map(json.dumps, records)) + "\n\n", encoding="utf-8")


def _run(program: Sequence[str], case: Case, folder: Path, config: Path, ports: Mapping[str, int]) -> Ran:
    home = str(folder / "home")
    # ``status`` says when another ``cymatix`` comes first there.
    path = [p for p in os.environ["PATH"].split(os.pathsep) if not any((Path(p) / name).exists() for name in ("cymatix", "cymatix.exe"))]
    env = {**ENV, "CYMATIX_CONFIG": str(config), "CYMATIX_GENOME_PATH": "store.db", "PYTHONPATH": str(REPO), "HOME": home, "USERPROFILE": home,
           "PATH": os.pathsep.join(path),
           "CYMATIX_STATUS_URL": f"http://127.0.0.1:{ports['one']}", "CYMATIX_LAUNCHER_URL": f"http://127.0.0.1:{ports['two']}", **case.env}
    done = subprocess.run([*program, *case.args], cwd=folder, env=clean_env(env), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120, creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)
    return Ran(done.returncode, done.stdout, done.stderr, folder)


# ── what is compared ──────────────────────────────────────────────────


HEX = re.compile(r"\b[0-9a-f]{64}\b")


def _renamed(text: str) -> str:
    """Hashes under a random key, numbered in the order they come."""
    seen: Dict[str, str] = {}
    return HEX.sub(lambda m: seen.setdefault(m.group(0), f"<hash {len(seen)}>"), text)


#: The time in the name ``compare`` makes up.
NAMED = re.compile(r"(?<=-)\d{8}-\d{6}(?=\.json)")


def _files(ran: Ran) -> Dict[str, Any]:
    """What ``compare`` and ``trace export`` have written."""
    out = {}
    for path in sorted([*ran.folder.rglob("*receipt.json"), *ran.folder.glob("compare-*.json"), *(ran.folder / "shared").glob("*")]):
        if path.suffix == ".parquet":
            continue  # only Python writes it, and only with pyarrow
        text = path.read_text(encoding="utf-8")
        if path.name == "manifest.json":
            text = re.sub(r'"parquet": "[^"]*"', '"parquet": "?"', text).replace(',\n    "packets.parquet"', "")
        elif path.name == "receipt.json" or path.name.startswith("compare-"):
            text = re.sub(r'"created_at": [\d.]+', '"created_at": 0', text).replace(json.dumps(str(ran.folder.resolve()))[1:-1], "HERE")
        else:
            text = _renamed(text)
        out[NAMED.sub("TIME", path.relative_to(ran.folder).as_posix())] = text
    return out


def _shown_config(text: str, as_text: bool) -> Any:
    if as_text:
        new = {f"{section}.{key} = {json.dumps(value)}" for section, keys in NEW_SETTINGS.items() for key, values in keys.items() for value in values}
        return sorted(line for line in text.splitlines()
                      if line not in new and line.split(".")[0] not in DROPPED_SECTIONS and not line.startswith("know.lanes_"))
    text = re.sub(r"(?<=: )(PORT_\w+)(?=,?$)", r'"\1"', text, flags=re.M)  # a number until it got a name
    shown = {k: v for k, v in json.loads(text).items() if k not in DROPPED_SECTIONS}
    # The model these belong to is refused by the Rust version.
    shown["know"] = {k: v for k, v in shown["know"].items() if not k.startswith("lanes_")}
    for section, keys in NEW_SETTINGS.items():
        shown[section] = {k: v for k, v in shown[section].items() if v not in keys.get(k, ())}
    return shown


def _see(case: Case, ran: Ran, names: recorded.Names) -> Seen:
    left = {NAMED.sub("TIME", p.relative_to(ran.folder).as_posix()) for p in ran.folder.rglob("*") if p.suffix != ".parquet"}
    # Its folders too have other names on each system.
    parts = [f"home/{CLAUDE_DESKTOP}".rsplit("/", n)[0] for n in range(CLAUDE_DESKTOP.count("/") + 1)]
    if "CLAUDE_DESKTOP" in case.chats:
        left = (left - set(parts)) | {"CLAUDE_DESKTOP"}
    store = ran.folder / "store.db"
    kind = "none" if not store.exists() else "junk" if case.store == "junk" else str(store)
    if kind == str(store):
        with closing(sqlite3.connect(store)) as conn:
            conn.execute("UPDATE session_delivery_log SET session_id = 'sess' WHERE session_id LIKE 'sess-%'")
            conn.commit()
    return Seen(ran.code, names(ran.out), names(ran.err), {k: names(v) for k, v in _files(ran).items()}, sorted(left), kind)


#: What a program without Python's commands has to say instead.
RENAMED = (("`cymatix-server` / `cymatix-launcher`", "`cymatix serve` / `cymatix launcher`"),)


def _with_new_names(ran: Seen) -> Seen:
    for old, new in RENAMED:
        ran.out = ran.out.replace(old, new)
    return ran


def differences(case: Case, python: Seen, rust: Seen, stores: Mapping[str, Path]) -> List[str]:
    """``stores`` has the start of each store; the names in ``python.store`` and ``rust.store`` are files otherwise."""
    if python.code != rust.code:
        return [f"exit code {python.code} against {rust.code}: {rust.err[-300:]}"]
    if case.only_code:
        said = [bool((ran.out + ran.err).strip()) for ran in (python, rust)]
        return [] if all(said) else [f"says something: {said}"]
    found = []
    a, b = (NAMED.sub("TIME", re.sub(r"parquet [^)]*\)", "parquet ?)", ran.out)) for ran in (python, rust))
    if case.args[:2] == ("config", "show") and python.code == 0:
        a, b = (_shown_config(ran.out, "--text" in case.args) for ran in (python, rust))
    if not is_same_text(a, b):
        found.append(f"output\n--- python\n{_part(a, b)}\n--- rust\n{_part(b, a)}")
    errors = [[line for line in ran.err.splitlines() if not WARNING.match(line)] for ran in (python, rust)]
    # Python's warnings look like any other line; what a command says itself comes last, or with --json in the output.
    if python.code and "--json" not in case.args and errors[0][-1:] != errors[1][-1:]:
        found.append(f"error {errors[0][-1:]} against {errors[1][-1:]}")
    for name in sorted(set(python.files) | set(rust.files)):
        a, b = python.files.get(name), rust.files.get(name)
        if not is_same_text(a, b):
            found.append(f"{name}\n--- python\n{_part(a, b)}\n--- rust\n{_part(b, a)}")
    left = [set(ran.left) for ran in (python, rust)]
    if left[0] != left[1]:
        found.append(f"files of one only: {sorted(left[0] - left[1])} against {sorted(left[1] - left[0])}")
    kinds = [ran.store if ran.store in ("none", "junk") else "store" for ran in (python, rust)]
    if kinds[0] != kinds[1]:
        found.append(f"a store is there: {kinds}")
    elif kinds[0] == "store":
        files = [stores[str(case.store)] if ran.store == "start" else Path(ran.store) for ran in (python, rust)]
        found += [f"store: {d}" for d in compare_stores(*files)]
    return found


#: A number with a fraction, but no version or address.
FRACTION = re.compile(r"(?<![\w.])-?\d+\.\d+(?:e[+-]?\d+)?(?![\w.]*\w)")


def is_same_text(a: Any, b: Any) -> bool:
    """Equal but for the last digits of a fraction, which systems round differently."""
    if a == b or not (isinstance(a, str) and isinstance(b, str)):
        return bool(a == b)
    if FRACTION.split(a) != FRACTION.split(b):
        return False
    return all(math.isclose(float(x), float(y), rel_tol=REL_TOL, abs_tol=1e-15) for x, y in zip(FRACTION.findall(a), FRACTION.findall(b)))


def _part(text: Any, other: Any, around: int = 200) -> str:
    """Where the first difference is."""
    text, other = (t if isinstance(t, str) else json.dumps(t, indent=1, ensure_ascii=False) for t in (text, other))
    at = next((n for n, (x, y) in enumerate(zip(text, other)) if x != y), min(len(text), len(other)))
    return text[max(0, at - around):at + around]


# ── the check ─────────────────────────────────────────────────────────


START = ("store.db", "store-parties.db", "stamped.db")


def _record_stamped(out: Path) -> None:
    """A store that knows how it was built."""
    from cymatix_context.config import CymatixConfig
    from cymatix_context.storage import provenance

    store = recorded.start_store("store.db", out / "stamped.db")
    config = CymatixConfig()
    with closing(sqlite3.connect(store)) as conn:
        provenance.record_event(conn, "build", config=config, ingest_c=1, with_identity=True, corpus_id="fixture")
        config.ingestion.entity_graph = not config.ingestion.entity_graph
        provenance.record_event(conn, "ingest", config=config, notes="a note: Straße")
        provenance.record_event(conn, "compact")
    recorded.save("start/stamped.db", settle(store).read_bytes())


def _run_all(program: Sequence[str], chosen: Sequence[Tuple[int, Case]], out: Path, workers: int) -> Tuple[List[Seen], Dict[str, Path]]:
    with lanes() as ports:
        stores, configs = {name: recorded.start_store(name, out / name) for name in START}, _configs(out, ports)

        def one(numbered: Tuple[int, Case]) -> Seen:
            n, case = numbered
            folder = out / str(n)
            _furnish(folder, stores, case, ports)
            ran = _run(program, case, folder, configs[case.config], ports)
            places = [(folder, "FOLDER"), (folder.resolve(), "FOLDER"), (out, "CONFIGS"), (out.resolve(), "CONFIGS"), (REPO, "PROJECT")]
            return _see(case, ran, recorded.Names(places, {port: f"PORT_{name.upper()}" for name, port in ports.items()}))

        with ThreadPoolExecutor(workers) as pool:
            return list(pool.map(one, chosen)), stores


def record(workers: int = 8) -> None:
    """Runs every command line with Python. A store it did not change is not kept again."""
    all_cases = cases()
    with tempfile.TemporaryDirectory(prefix="cymatix-cli-", ignore_cleanup_errors=True) as temp:
        out = Path(temp)
        if not (recorded.FOLDER / "start/stamped.db.xz").exists():
            _record_stamped(out)  # once, for every system: it holds random ids
        seen, stores = _run_all([sys.executable, "-m", "cymatix_context.cli"], list(enumerate(all_cases)), out / "runs", workers)

        def settled(one: Tuple[Case, Seen]) -> bool:
            case, ran = one
            if ran.store in ("none", "junk"):
                return True
            settle(Path(ran.store))
            return bool(case.store) and not compare_stores(stores[str(case.store)], Path(ran.store))

        with ThreadPoolExecutor(workers) as pool:
            unchanged = list(pool.map(settled, zip(all_cases, seen)))
        changed = {}
        for n, (ran, same) in enumerate(zip(seen, unchanged)):
            if not same:
                changed[f"{n}.db"], ran.store = Path(ran.store), f"{n}.db"
            elif ran.store not in ("none", "junk"):
                ran.store = "start"
        recorded.save_json(f"commands-{recorded.SYSTEM}", [{"name": case.name, **asdict(ran)} for case, ran in zip(all_cases, seen)])
        recorded.save_files(f"commands-stores-{recorded.SYSTEM}", changed)


def check(rust: Path, only: str = "", workers: int = 8) -> int:
    """How many command lines differ from what Python did."""
    numbered = list(enumerate(cases()))
    kept = recorded.load_json(f"commands-{recorded.SYSTEM}")
    if [case.name for _, case in numbered] != [one.pop("name") for one in kept]:
        raise SystemExit("the command lines are not those that were recorded")
    chosen = [(n, case) for n, case in numbered if only in case.name]
    if not chosen:
        raise SystemExit(f"no case holds {only!r}")
    with tempfile.TemporaryDirectory(prefix="cymatix-cli-", ignore_cleanup_errors=True) as temp:
        out = Path(temp)
        recorded.load_files(f"commands-stores-{recorded.SYSTEM}", out / "recorded")
        seen, stores = _run_all([str(rust.resolve())], chosen, out / "runs", workers)

        def one(at: int) -> List[str]:
            n, case = chosen[at]
            python = _with_new_names(Seen(**kept[n]))
            if python.store.endswith(".db"):
                python.store = str(out / "recorded" / python.store)
            return differences(case, python, seen[at], stores)

        with ThreadPoolExecutor(workers) as pool:
            results = list(pool.map(one, range(len(chosen))))
    wrong = 0
    for (_, case), found in zip(chosen, results):
        if found:
            wrong += 1
            print(f"DIFFERS: {case.name}")
            for line in found:
                print("  " + line.replace("\n", "\n  "))
    print(f"{len(chosen)} command lines, {wrong} differences")
    return wrong


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    checker = actions.add_parser("check")
    checker.add_argument("--rust", type=Path, required=True)
    checker.add_argument("--only", default="", help="only command lines that hold this")
    actions.add_parser("record", help="run Python and keep what it does")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    if args.action == "record":
        record()
        return 0
    return 1 if check(args.rust, args.only) else 0


if __name__ == "__main__":
    raise SystemExit(main())
