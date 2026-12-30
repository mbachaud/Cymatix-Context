"""Reproduces the Cymatix answers to EnterpriseRAG-Bench. See README.md in this folder.

    python reproduce.py corpus     one text file per 16,000 documents, for grep (about 8 minutes, 3 GB)
    python reproduce.py build      reads all documents into a Cymatix store (about an hour, 19 GB)
    python reproduce.py packets    the first search for each question (about 2 minutes, no model)
    python reproduce.py answer     Claude Opus answers, with up to 10 follow-up calls (--first=N for a part)
    python reproduce.py export     answers_cymatix_opus.jsonl in the benchmark's format

Every step skips what is done. Settings come from the environment:
    ERB_ROOT      folder of EnterpriseRAG-Bench, with questions.jsonl and generated_data/sources
    CYMATIX_EXE   the cymatix program, v0.16.0            CLAUDE_EXE   Claude Code (default: claude)
    RG_EXE        ripgrep (default: rg)                   WORK         where to write (default: ./work)"""
import contextlib
import json
import os
import random
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import store_tools as tools

HERE = Path(__file__).resolve().parent
ERB, WORK = Path(os.environ["ERB_ROOT"]).resolve(), tools.WORK
CYMATIX, CLAUDE = os.environ.get("CYMATIX_EXE", "cymatix"), os.environ.get("CLAUDE_EXE", "claude")
STORE, MODEL, WORKERS = WORK / "official.db", "claude-opus-5-6", 4
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SYSTEM = (HERE / "system_prompt.txt").read_text(encoding="utf-8").strip()
lock = threading.Lock()


def read(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines()] if Path(path).exists() else []


def add(name, row):
    with lock, open(WORK / name, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def corpus():
    out, shards = tools.CORPUS, 32
    if (out / "paths.list").exists():
        return
    out.mkdir(parents=True, exist_ok=True)
    paths = sorted(os.path.relpath(os.path.join(d, f), tools.ROOT).replace("\\", "/") for d, _, fs in os.walk(tools.ROOT) for f in fs if f.endswith(".json"))
    print("documents", len(paths), flush=True)

    def line(p):
        return p + "\t" + " ".join(x.strip() for x in (tools.ROOT / p).read_text(encoding="utf-8").replace("\t", " ").splitlines()) + "\n"
    size = -(-len(paths) // shards)
    with ThreadPoolExecutor(12) as pool:
        for k in range(shards):
            with open(out / f"{k:02}.txt", "w", encoding="utf-8", newline="\n") as fh:
                fh.writelines(pool.map(line, paths[k * size:(k + 1) * size]))
    (out / "paths.list").write_text("\n".join(paths), encoding="utf-8")


def config():
    path = WORK / "cymatix.toml"
    path.write_text((HERE / "cymatix.toml").read_text(encoding="utf-8").replace("genomes/main/genome.db", STORE.as_posix()), encoding="utf-8")
    return path


def build():
    if STORE.exists():
        return print("the store exists:", STORE)
    env = {**{k: v for k, v in os.environ.items() if k != "CYMATIX_STORE_PATH"}, "CYMATIX_CONFIG": str(config())}
    subprocess.run([CYMATIX, "ingest", "-r", "--ext", ".json", str(tools.ROOT)], env=env, check=True, stdout=subprocess.DEVNULL, creationflags=NO_WINDOW)


@contextlib.contextmanager
def server():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("CYMATIX_")}
    with open(WORK / "server.log", "a", encoding="utf-8") as log:
        p = subprocess.Popen([CYMATIX, "serve", "--config", str(config()), "--store", str(STORE), "--port", str(port), "--read-only"],
                             stdout=log, stderr=subprocess.STDOUT, env=env, creationflags=NO_WINDOW)
        try:
            for _ in range(240):
                assert p.poll() is None, "the server stopped, see server.log"
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5).read()
                    break
                except (urllib.error.URLError, OSError):
                    time.sleep(0.5)
            yield f"http://127.0.0.1:{port}"
        finally:
            p.terminate()
            p.wait(30)


def ask(url, query, rephrasings):
    body = {"query": query, "ignore_delivered": True, "read_only": True, **({"rephrasings": rephrasings} if rephrasings else {})}
    r = urllib.request.Request(url + "/context", json.dumps(body).encode(), {"Content-Type": "application/json"})
    d = json.loads(urllib.request.urlopen(r, timeout=300).read())
    return d[0] if isinstance(d, list) else d


def questions():
    return {q["question_id"]: q["question"] for q in read(ERB / "questions.jsonl")}


def packets():
    have, done = {r["question_id"]: r["rephrasings"] for r in read(HERE / "rephrasings.jsonl")}, {r["id"] for r in read(WORK / "packets.jsonl")}
    with server() as url:
        for n, q in questions().items():
            if n not in done:
                add("packets.jsonl", {"id": n, "text": ask(url, q, have[n])["content"]})
    print("packets", len(read(WORK / "packets.jsonl")))


def agent(n, text, port):
    env = {**os.environ, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "DISABLE_AUTOUPDATER": "1",
           "MAX_MCP_OUTPUT_TOKENS": "60000", "ENABLE_TOOL_SEARCH": "false"}
    (WORK / "cleanroom").mkdir(exist_ok=True)
    problem = ""
    for attempt in range(3):
        run = uuid.uuid4().hex[:8]
        tools.State.runs[n, run] = {"n": 0, "have": set(re.findall(r"^\[gene=(\w+)", text, re.M))}
        mcp = json.dumps({"mcpServers": {"store": {"type": "http", "url": f"http://127.0.0.1:{port}/{n}/{run}"}}})
        command = [CLAUDE, "-p", "--tools", "", "--mcp-config", mcp, "--strict-mcp-config", "--allowedTools", "mcp__store", "--setting-sources", "local",
                   "--disable-slash-commands", "--no-session-persistence", "--max-turns", str(tools.LIMIT + 4), "--system-prompt", SYSTEM, "--model", MODEL,
                   "--output-format", "json"]
        try:
            done = subprocess.run(command, input=text, capture_output=True, text=True, encoding="utf-8", cwd=WORK / "cleanroom", env=env, timeout=900, creationflags=NO_WINDOW)
            reply = json.loads(done.stdout)
        except subprocess.TimeoutExpired:
            problem = "timeout"
            continue
        except json.JSONDecodeError:
            reply = {}
        reply = next((x for x in reversed(reply) if x.get("type") == "result"), {}) if isinstance(reply, list) else reply
        if reply and not reply.get("is_error") and (reply.get("result") or "").strip():
            return {"raw": reply["result"].strip(), "calls": tools.State.runs[n, run]["n"], "usd": reply.get("total_cost_usd")}
        problem = str(reply.get("result") or done.stderr[:300])
        time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"{n}: {problem[:300]}")


def answer():
    first = int(next((a[8:] for a in sys.argv if a.startswith("--first=")), 500))
    Q, packet, done = questions(), {r["id"]: r["text"] for r in read(WORK / "packets.jsonl")}, {r["id"] for r in read(WORK / "answers.jsonl")}
    order = sorted(Q)
    random.Random("erb500").shuffle(order)
    tools.load()
    conn = sqlite3.connect(f"file:{STORE.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    with server() as url:
        def search(query, more):
            r = ask(url, query, more)
            ids = r["delivery"]["delivered_gene_ids"]
            with lock:
                src = dict(conn.execute(f"select gene_id, source_id from genes where gene_id in ({','.join('?' * len(ids))})", ids))
            blocks, files = [], []
            for b in r["content"].replace("<expressed_context>", "").replace("</expressed_context>", "").strip().split("\n---\n"):
                m = re.match(r"\s*\[gene=(\w+)", b)
                if m:
                    blocks.append((m.group(1), b.strip()))
                    files.append(next((x.replace("\\", "/").split("sources/")[-1] for g, x in src.items() if g.startswith(m.group(1))), "?"))
            return blocks, files
        tools.State.search = search
        port = tools.serve()

        def one(n):
            try:
                add("answers.jsonl", {"id": n, **agent(n, f"Documents:\n{packet[n]}\n\nQuestion: {Q[n]}", port)})
            except RuntimeError as exc:
                print("not answered, run this step again:", exc, flush=True)
        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(one, [n for n in order[:first] if n not in done]))
    print("answers", len(read(WORK / "answers.jsonl")))


def split(raw):
    """The answer without its last line, and the full paths of the files which that line names."""
    m = re.search(r"\n?[ \t*`]*FILES:[ \t*`]*(.*)\s*$", raw, re.S)
    if not m:
        return raw.strip(), []
    out = []
    for x in filter(None, (y.strip(" `*\r\n") for y in re.split(r"\||\n", m.group(1)))):
        found = tools.resolve(x)
        if len(found) != 1:                 # a folder copied wrongly: the file name alone, if only one file has it
            found = tools.resolve(x.replace("\\", "/").rsplit("/", 1)[-1])
        out += found if len(found) == 1 else []
    return raw[:m.start()].strip(), list(dict.fromkeys(out))


def export():
    tools.load()
    rows = []
    for r in sorted(read(WORK / "answers.jsonl"), key=lambda r: r["id"]):
        text, files = split(r["raw"])
        rows.append({"question_id": r["id"], "answer": text, "document_ids": [json.loads((tools.ROOT / p).read_text(encoding="utf-8"))["dataset_doc_uuid"] for p in files]})
    (WORK / "answers_cymatix_opus.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8", newline="\n")
    print("written", len(rows), "of", len(questions()))


if __name__ == "__main__":
    WORK.mkdir(exist_ok=True, parents=True)
    {"corpus": corpus, "build": build, "packets": packets, "answer": answer, "export": export}[sys.argv[1]]()
