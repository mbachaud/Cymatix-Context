"""The tools the model gets, served to Claude Code over MCP (streamable HTTP, JSON replies). Address: /<question>/<run id>.
Every call is written to calls.jsonl with its time and the files it showed."""
import bisect
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WORK = Path(os.environ.get("WORK", "work")).resolve()
CORPUS, ROOT = WORK / "corpus", Path(os.environ["ERB_ROOT"]).resolve() / "generated_data/sources"
RG = os.environ.get("RG_EXE", "rg")
LIMIT = 10            # tool calls per question
SHOWN, SNIPPETS, AROUND, PAGE = 25, 2, 140, 20_000
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
S = {"type": "string"}
N = {"type": "integer"}
TOOLS = {
    "search_again": ("Search the store again with Cymatix. Give the question in new words, or ask for the missing part alone. Words that the wanted "
                     "document itself would use work best. Up to three other wordings may go along. Documents you already have are only named.",
                     {"query": S, "rephrasings": {"type": "array", "items": S}}, ["query"]),
    "grep": (f"Search the full text of all 500,000 files with a regular expression (ripgrep syntax, upper and lower case alike). Each file counts as one line, "
             f"so 'a.*b' finds files with a before b. Returns the number of matching files and {SHOWN} of them in path order, with the text around the match. "
             "`path` keeps only files whose path contains that text, such as 'slack/' or 'jira/'. `skip` shows later matches.",
             {"pattern": S, "path": S, "skip": N}, ["pattern"]),
    "find_files": ("Find files whose path matches a regular expression. Returns up to 60 paths.", {"pattern": S}, ["pattern"]),
    "open_file": (f"Read one whole file by its path. Long files come in pages of {PAGE} characters; `offset` is the character to start from.",
                  {"path": S, "offset": N}, ["path"]),
}
lock = threading.Lock()


class State:
    paths, tails, search = [], [], None           # search(query, rephrasings) -> (blocks, full paths), set by run.py
    runs = {}
    log = WORK / "calls.jsonl"


def load():
    State.paths = (CORPUS / "paths.list").read_text(encoding="utf-8").splitlines()
    State.tails = sorted(("/".join(reversed(p.lower().split("/"))), p) for p in State.paths)


def resolve(path):
    """The full path behind a path as the packet or a model writes it (packets shorten long ones)."""
    want = path.strip().replace("\\", "/").strip("/").lower()
    want = want.split("sources/")[-1]
    key = "/".join(reversed(want.split("/")))
    i, found = bisect.bisect_left(State.tails, (key, "")), []
    while i < len(State.tails) and State.tails[i][0].startswith(key):
        if State.tails[i][0] == key or State.tails[i][0][len(key)] == "/":
            found.append(State.tails[i][1])
        i += 1
    return found


def rg(pattern, *flags, timeout=60):
    done = subprocess.run([str(RG), "-i", "--no-config", "-H", *flags, "-e", pattern, *map(str, sorted(CORPUS.glob("*.txt")))],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WINDOW)
    if done.returncode == 2:
        raise ValueError(done.stderr.strip()[:400])
    return done.stdout


def grep(run, pattern, path="", skip=0):
    full = pattern if not path else rf"^[^\t]*{re.escape(path)}[^\t]*\t.*(?:{pattern})"
    skip = max(0, int(skip or 0))
    # counting is parallel; only the lines asked for are printed
    per = dict(x.rsplit(":", 1) for x in rg(full, "-c", "--include-zero").splitlines())
    counts = [int(per[str(p)]) for p in sorted(CORPUS.glob("*.txt"))]
    total = sum(counts)
    if not total:
        return "No file matches.", []
    out, before, shards = [], 0, sorted(CORPUS.glob("*.txt"))
    for shard, n in zip(shards, counts):
        if before + n > skip and len(out) < SHOWN:
            first = max(0, skip - before)
            got = subprocess.run([str(RG), "-i", "--no-config", "-I", "-N", "-m", str(first + SHOWN - len(out)), "-e", full, str(shard)],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, creationflags=NO_WINDOW).stdout.splitlines()
            out += got[first:]
        before += n
    try:
        inner = re.compile(pattern, re.I)
    except re.error:
        inner = None
    rows, files = [], []
    for row in out[:SHOWN]:
        name, _, text = row.partition("\t")
        files.append(name)
        bits, end = [], -1
        for m in (inner.finditer(text) if inner else ()):
            if m.start() < end:
                continue
            a, b = max(0, m.start() - AROUND), m.end() + AROUND
            long = m.end() - m.start() > 300           # a.*b far apart: both ends
            bits.append("..." + (text[a:m.start() + AROUND] + " [...] " + text[m.end() - AROUND:b] if long else text[a:b]) + "...")
            end = b
            if len(bits) == SNIPPETS:
                break
        rows.append(name + "".join("\n    " + x for x in bits))
    return f"{total} files match, shown {skip + 1} to {skip + len(rows)}:\n" + "\n".join(rows), files


def find_files(run, pattern):
    try:
        rx = re.compile(pattern, re.I)
    except re.error as exc:
        raise ValueError(f"bad pattern: {exc}") from exc
    hit = [p for p in State.paths if rx.search(p)]
    return (f"{len(hit)} files" + (", the first 60" if len(hit) > 60 else "") + ":\n" + "\n".join(hit[:60])) if hit else "No file matches.", hit[:60]


def open_file(run, path, offset=0):
    found = resolve(path)
    if not found:
        return "No such file. find_files looks for paths.", []
    if len(found) > 1:
        return "Several files end with that path:\n" + "\n".join(found[:20]), []
    text, offset = (ROOT / found[0]).read_text(encoding="utf-8"), max(0, int(offset or 0))
    rest = len(text) - offset - PAGE
    return f"{found[0]}\n{text[offset:offset + PAGE]}" + (f"\n[{rest} more characters: offset={offset + PAGE}]" if rest > 0 else ""), found


def search_again(run, query, rephrasings=None):
    blocks, files = State.search(query, [r for r in (rephrasings or []) if isinstance(r, str) and r.strip()][:3])
    new = [(b, f) for b, f in zip(blocks, files) if b[0] not in run["have"]]
    old = [f for b, f in zip(blocks, files) if b[0] in run["have"]]
    run["have"].update(b[0] for b, _ in new)
    note = ("\nFound again, already above: " + "; ".join(dict.fromkeys(old))) if old else ""
    return ("\n---\n".join(b[1] for b, _ in new) or "Nothing new.") + note, [f for _, f in new]


def call(key, name, args):
    run = State.runs[key]
    with lock:
        run["n"] += 1
        n = run["n"]
    t = time.perf_counter()
    if name not in TOOLS:
        text, files, bad = f"No tool {name}.", [], True
    elif n > LIMIT:
        text, files, bad = "The limit of tool calls is reached. Answer now from what you have.", [], False
    else:
        try:
            (text, files), bad = globals()[name](run, **args), False
        except (ValueError, TypeError, subprocess.TimeoutExpired) as exc:
            text, files, bad = f"Error: {str(exc)[:400]}", [], True
    if n == LIMIT:
        text += "\n\n[That was the last tool call. Answer now.]"
    row = {"id": key[0], "run": key[1], "n": n, "tool": name, "args": args, "ms": round(1000 * (time.perf_counter() - t)), "chars": len(text),
           "files": files, "error": bad}
    with lock, open(State.log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"content": [{"type": "text", "text": text}], "isError": bad}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(405)

    do_DELETE = do_GET

    def do_POST(self):
        m = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = tuple(self.path.strip("/").split("/"))
        if "id" not in m:
            return self.reply(202)
        if m["method"] == "initialize":
            out = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "store", "version": "1"}}
        elif m["method"] == "tools/list":
            out = {"tools": [{"name": n, "description": TOOLS[n][0], "inputSchema": {"type": "object", "properties": TOOLS[n][1], "required": TOOLS[n][2]},
                              "annotations": {"readOnlyHint": True}} for n in TOOLS]}
        elif m["method"] == "tools/call":
            out = call(key, m["params"]["name"], m["params"].get("arguments") or {})
        elif m["method"] == "ping":
            out = {}
        else:
            return self.reply(200, {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "unknown method"}})
        self.reply(200, {"jsonrpc": "2.0", "id": m["id"], "result": out})


def serve():
    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    s.daemon_threads = True
    s.handle_error = lambda *a: None          # claude drops its connections when it ends
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_address[1]
