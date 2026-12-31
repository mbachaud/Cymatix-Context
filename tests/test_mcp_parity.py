"""The Rust MCP server against the Python one: same tools, requests and results.

Both programs talk to a recording server that plays Cymatix. Needs a built
``cymatix``: ``CYMATIX_RS`` names it, else the newest one in ``rust/target``.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("mcp.server.mcpserver", reason="mcp SDK extra not installed")

from scripts.parity import tape  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _binary() -> Path | None:
    named = os.environ.get("CYMATIX_RS")
    if named:
        return Path(named)
    name = "cymatix.exe" if sys.platform == "win32" else "cymatix"
    built = [p for p in (REPO / "rust" / "target" / kind / name for kind in ("debug", "release")) if p.exists()]
    return max(built, key=lambda p: p.stat().st_mtime, default=None)


BINARY = _binary()
pytestmark = pytest.mark.skipif(BINARY is None, reason="cymatix is not built")
#: Tools of the Python version that have nothing behind them any more.
GONE = {"cymatix_neighbors", "cymatix_document_neighbors", "cymatix_bridge_status", "cymatix_consolidate"}


def untitled(schema):
    if isinstance(schema, dict):
        return {k: untitled(v) for k, v in schema.items() if not (k == "title" and isinstance(v, str))}
    return [untitled(v) for v in schema] if isinstance(schema, list) else schema


def dedented(text: str) -> str:
    """A docstring as Python 3.13 and later keep it, without its indentation."""
    first, *rest = text.split("\n")
    margin = min((len(line) - len(line.lstrip(" ")) for line in rest if line.strip()), default=0)
    return "\n".join([first.lstrip(" "), *(line[margin:] for line in rest)])


def plain_tool(tool: dict) -> dict:
    """A listed tool in the form of ``mcp`` 2.4 and Python 3.13."""
    output = untitled(tool["outputSchema"])
    if list(output.get("properties", ())) == ["result"]:
        output = output["properties"]["result"]
    return {**tool, "description": dedented(tool["description"]), "inputSchema": untitled(tool["inputSchema"]),
            "outputSchema": output}


def plain_result(result: dict) -> dict:
    """The result of a tool in the form of ``mcp`` 2.4."""
    inner = result.get("structuredContent")
    if inner is None:
        return result
    if list(inner) == ["result"]:
        inner = inner["result"]
    text = json.dumps(json.loads(result["content"][0]["text"]), ensure_ascii=False, separators=(",", ":"))
    return {**result, "structuredContent": inner, "content": [{"type": "text", "text": text}]}


# ── the server both programs talk to ──────────────────────────────────


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        body = json.loads(raw) if raw else None
        self.server.seen.append((self.command, self.path, body, self.headers.get("Authorization")))
        status, reply = self.server.reply(self.command, self.path, body)
        data = reply if isinstance(reply, bytes) else json.dumps(reply).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _answer


def _reply(method, path, body):
    """Answers that exercise every way a reply is turned into a result."""
    if path == "/sessions/register":
        return 200, {"participant_id": "p-1", "heartbeat_interval_s": 0.2}
    query = (body or {}).get("query")
    if query == "refuse":
        return 400, {"error": "no" * 400, "allowed": ["a" * 200, 5, *"bcdefghijklmnopqrstuv"], "detail": "secret"}
    if query == "crash":
        return 500, b"<html>" + b"x" * 900
    if query == "flood":
        return 502, b"y" * 9000
    if query == "nonsense":
        return 200, b"not json \xc3\xbc"
    if query == "two":
        return 200, [{"a": 1}, {"b": 2}]
    if path == "/context":
        return 200, [{"content": "straße 🚀 \u2028", "n": 1.5, "empty": {}, "none": None, "list": []}]
    if path == "/health":
        return 200, {"status": "ok", "genes": 3}
    return 200, {"path": path, "ok": True}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # Five by default; Windows refuses the connections beyond that.
    request_queue_size = 128


@contextmanager
def recording(port: int = 0, reply=_reply):
    server = _Server(("127.0.0.1", port), _Handler)
    server.seen, server.reply = [], reply
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── the two programs ──────────────────────────────────────────────────


def _env(url: str, **more: str) -> dict:
    keep = {k: v for k, v in os.environ.items()
            if not k.startswith("CYMATIX_") and k not in ("VSCODE_PID", "CURSOR_TRACE_ID")}
    return {**keep, "CYMATIX_MCP_URL": url,
            "CYMATIX_MCP_HANDLE": "tester", **more}


class Stdio:
    """One MCP server, spoken to in raw JSON-RPC lines."""

    def __init__(self, url: str, **env: str) -> None:
        self.process = subprocess.Popen(
            [str(BINARY), "mcp", "serve"], cwd=REPO, env=_env(url, **env), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        self.ids = 0
        self.lines: list[bytes] = []

    def __enter__(self):
        hello = self.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "test", "version": "0"}})
        assert hello["protocolVersion"] == "2025-06-18"
        assert hello["serverInfo"]["name"] == "cymatix"
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def _send(self, message: dict) -> None:
        self.process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def ask(self, method: str, params: dict | None = None) -> dict:
        self.ids += 1
        self._send({"jsonrpc": "2.0", "id": self.ids, "method": method, "params": params or {}})
        line = self.process.stdout.readline()
        assert line, "the server went away"
        self.lines.append(line)
        reply = json.loads(line)
        assert reply["id"] == self.ids
        return reply.get("result", reply)

    def call(self, name: str, **arguments) -> dict:
        return plain_result(self.ask("tools/call", {"name": name, "arguments": arguments}))

    def __exit__(self, *exc):
        self.process.stdin.close()
        rest = self.process.stdout.read()
        self.code = self.process.wait(20)
        self.lines += rest.splitlines()
        self.process.stdout.close()


def both(work) -> tuple:
    """What Python gave when this was recorded, and what Rust gives, as it comes back from JSON."""
    return tape.answer("result"), json.loads(json.dumps(work()))


# Python sent the handle as the session, so chats with one handle hid documents from each other.
PYTHONS_SESSION = """omitted, defaults to MCP_SESSION_ID (CYMATIX_MCP_HANDLE or
    mcp-<pid>) so every call from this MCP subprocess is attributed
    to the same session."""
OWN_SESSION = """omitted, every call from this MCP subprocess is attributed to
    one session of its own, which no other chat shares."""


def as_python_sent(calls: list) -> list:
    """What the tools sent, with the handle as the session."""
    for _name, _arguments, sent, _result in calls:
        for _method, path, body, _token in sent:
            if path == "/context" and body["session_id"].startswith("tester@"):
                body["session_id"] = "tester"
    return calls


def as_python_lists(tools: list) -> list:
    """The tools of the Rust program without what only it offers: `rephrasings` and a session per chat."""
    plain = json.loads(json.dumps(tools).replace(json.dumps(OWN_SESSION)[1:-1], json.dumps(PYTHONS_SESSION)[1:-1]))
    for tool in plain:
        added = tool["inputSchema"]["properties"].pop("rephrasings", None)
        assert (added is not None) == (tool["name"] in ("cymatix_context", "cymatix_context_packet"))
        if added:
            assert "rephrasings" not in tool["inputSchema"]["required"]
            tool["description"], _, about = tool["description"].partition("rephrasings: ")
            assert about
    return plain


# ── stdio ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("full", ["", "1"])
def test_the_tools_are_the_same(full):
    def listed():
        with recording() as server, Stdio(server.url, CYMATIX_MCP_FULL=full) as mcp:
            return mcp.ask("tools/list")["tools"]

    python, rust = both(listed)
    python = [plain_tool(t) for t in python if t["name"] not in GONE]
    assert [t["name"] for t in rust] == [t["name"] for t in python]
    for ours, theirs in zip(as_python_lists(rust), python):
        assert ours == theirs
    assert len(rust) == (21 if full else 10)


CALLS = [
    ("cymatix_context", {"query": "straße"}),
    ("cymatix_context", {"query": "q", "decoder_mode": "minimal", "model": "m", "caller_model_class": "frontier",
                         "session_id": "mine", "retrieval_profile": "default"}),
    ("cymatix_context", {"query": "q", "decoder_mode": "", "model": "", "session_id": "", "retrieval_profile": None}),
    ("cymatix_context", {"query": "two"}),
    ("cymatix_context", {"query": "refuse"}),
    ("cymatix_context", {"query": "crash"}),
    ("cymatix_context", {"query": "flood"}),
    ("cymatix_context", {"query": "nonsense"}),
    ("cymatix_document_query", {"query": "q", "model": "m"}),
    ("cymatix_context_packet", {"query": "q"}),
    ("cymatix_context_packet", {"query": "q", "task_type": "edit", "max_genes": "4", "retrieval_profile": "x"}),
    ("cymatix_refresh_targets", {"query": "q", "max_genes": 3.0}),
    ("cymatix_stats", {}),
    ("cymatix_stats", {"unknown": 1}),
    ("cymatix_resonance", {"query": "a b/c&d=é", "k": 3}),
    ("cymatix_hitl_emit", {"pause_type": "other"}),
    ("cymatix_hitl_emit", {"pause_type": "other", "task_context": "t", "resolved_without_operator": True,
                           "tone_uncertainty": 1, "risk_keywords": ["a", "b"], "recoverability": "lost",
                           "participant_id": "p", "party_id": "q"}),
    ("cymatix_hitl_emit", {"pause_type": "other", "risk_keywords": '["a"]', "resolved_without_operator": "yes"}),
    ("cymatix_hitl_recent", {}),
    ("cymatix_hitl_recent", {"party_id": "a/b c", "pause_type": "x y", "since_ts": 5, "limit": 2}),
    ("cymatix_sessions_list", {}),
    ("cymatix_sessions_list", {"party_id": "p", "status": "", "workspace": "F:/a b"}),
    ("cymatix_session_recent", {"handle": "ada l"}),
    ("cymatix_session_recent", {"handle": "ada", "limit": 3, "party_id": "p", "since_ts": 1798000000.25}),
    ("cymatix_health", {}),
    ("cymatix_announce", {"model_id": "m"}),
    ("cymatix_announce", {"model_id": "m", "ide_override": "vim"}),
    ("cymatix_metrics_tokens", {}),
    ("cymatix_gene_get", {"gene_id": "presence:é"}),
    ("cymatix_document_get", {"document_id": "0123"}),
    ("cymatix_splice_preview", {"query": "a/b c", "max_genes": 5}),
    ("cymatix_document_preview", {"query": "a"}),
    ("cymatix_fingerprint", {"query": "q"}),
    ("cymatix_document_fingerprint", {"query": "q", "max_results": 4, "profile": "fast"}),
    ("cymatix_ingest", {"content": "Grüße"}),
    ("cymatix_ingest", {"content": "x", "content_type": "python", "metadata": {"source_id": "a", "n": [1, None]}}),
    ("cymatix_ingest", {"content": "x", "metadata": {}}),
    ("cymatix_swap_db", {"path": "F:/a b.db"}),
    ("cymatix_swap_db", {"path": "x", "read_only": True}),
    ("nope", {}),
]


@pytest.mark.parametrize("env", [
    {},
    {"CYMATIX_PARTY_ID": " Lab-1 ", "CYMATIX_AGENT": "codex", "CYMATIX_API_TOKEN": "t0ken",
     "CYMATIX_CALLER_MODEL_CLASS": "small_moe", "CYMATIX_ORG": " Acme ", "CYMATIX_USER": "Ada", "CYMATIX_MCP_HOST": "Cursor"},
    {"CYMATIX_DEVICE": "cpu", "CYMATIX_PARTY": "third"},
], ids=["plain", "named", "hardware"])
def test_every_tool_sends_and_returns_the_same(env):
    def run():
        with recording() as server, Stdio(server.url, CYMATIX_MCP_FULL="1", **env) as mcp:
            results = []
            for name, arguments in CALLS:
                before = len(server.seen)
                result = mcp.call(name, **arguments)
                sent = [s for s in server.seen[before:] if "heartbeat" not in s[1] and "register" not in s[1]]
                results.append((name, arguments, sent, result))
            return results

    python, rust = both(run)
    assert len({name for name, *_ in CALLS}) == 21 + 1
    for ours, theirs in zip(as_python_sent(rust), python):
        assert ours == theirs


def test_chats_with_one_handle_do_not_share_a_session():
    """A document is sent once per session. Shared by two chats, the second got only a pointer to it."""
    def sessions(**env):
        with recording() as server, Stdio(server.url, **env) as mcp:
            for tool in ("cymatix_context", "cymatix_context", "cymatix_document_query"):
                mcp.call(tool, query="q")
            mcp.call("cymatix_context", query="q", session_id="mine")
            registered = [s[2]["handle"] for s in server.seen if s[1] == "/sessions/register"]
            *own, named = [s[2]["session_id"] for s in server.seen if s[1] == "/context"]
        assert len(set(own)) == 1, "one chat keeps its session"
        assert named == "mine"
        return own[0], registered

    (first, handle), (second, _) = sessions(), sessions()
    assert first != second
    assert first.startswith("tester@") and handle == ["tester"], "the others still see its name"


@pytest.mark.parametrize("name", ["cymatix_context", "cymatix_context_packet"])
def test_rephrasings_are_sent_along(name):
    with recording() as server, Stdio(server.url) as mcp:
        def sent(**arguments):
            before = len(server.seen)
            result = mcp.call(name, query="q", **arguments)
            bodies = [s[2] for s in server.seen[before:] if s[1].startswith("/context")]
            return bodies[0] if bodies else result

        assert sent(rephrasings=["a", "b"])["rephrasings"] == ["a", "b"]
        # Some clients send a list as a text that holds it.
        assert sent(rephrasings='["a"]')["rephrasings"] == ["a"]
        for nothing in ({}, {"rephrasings": None}, {"rephrasings": []}):
            assert "rephrasings" not in sent(**nothing)
        refused = sent(rephrasings=3)
        assert refused["isError"] is True and "valid list" in refused["content"][0]["text"]


@pytest.mark.parametrize("name,arguments,problem", [
    ("cymatix_context", {}, "query\n  Field required"),
    ("cymatix_context", {"query": 5}, "query\n  Input should be a valid string"),
    ("cymatix_context_packet", {"query": "q", "max_genes": "many"}, "max_genes\n  Input should be a valid integer"),
    ("cymatix_context_packet", {"query": "q", "max_genes": 1.5}, "max_genes\n  Input should be a valid integer"),
    ("cymatix_hitl_recent", {"since_ts": "soon"}, "since_ts\n  Input should be a valid number"),
    ("cymatix_hitl_emit", {"pause_type": "x", "resolved_without_operator": "perhaps"},
     "resolved_without_operator\n  Input should be a valid boolean"),
    ("cymatix_hitl_emit", {"pause_type": "x", "risk_keywords": 3}, "risk_keywords\n  Input should be a valid list"),
])
def test_wrong_arguments_are_explained_alike(name, arguments, problem):
    def run():
        with recording() as server, Stdio(server.url, CYMATIX_MCP_FULL="1") as mcp:
            return mcp.call(name, **arguments)

    for result in both(run):
        text = result["content"][0]["text"]
        assert result["isError"] is True
        assert text.startswith(f"Error executing tool {name}: 1 validation error for {name}Arguments\n")
        assert problem in text


def test_the_program_registers_and_stays_registered():
    def run():
        with recording() as server, Stdio(server.url, CYMATIX_MCP_HOST="cursor", CYMATIX_AGENT_KIND="k"):
            deadline = time.monotonic() + 20
            while sum("heartbeat" in s[1] for s in server.seen) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
        paths = [s[1] for s in server.seen]
        assert paths.count("/sessions/register") == 1
        assert paths.count("/sessions/p-1/heartbeat") >= 2
        body = next(s[2] for s in server.seen if s[1] == "/sessions/register")
        assert body.pop("pid") > 0
        return body

    python, rust = both(run)
    assert rust == python
    assert rust["ide_detection_via"] == "explicit:CYMATIX_MCP_HOST"


def test_nothing_but_protocol_on_stdout():
    with recording() as server, Stdio(server.url, CYMATIX_MCP_LOG_LEVEL="DEBUG", RUST_LOG="debug") as mcp:
        mcp.call("cymatix_context", query="crash")
        mcp.ask("no/such/method")
    assert mcp.code == 0
    assert len(mcp.lines) >= 3
    assert all(json.loads(line)["jsonrpc"] == "2.0" for line in mcp.lines)


def test_works_again_after_the_server_restarts():
    port = free_port()
    with Stdio(f"http://127.0.0.1:{port}") as mcp:
        result = mcp.call("cymatix_health")["structuredContent"]
        assert result["availability"] == "unavailable"
        assert result["server"]["_error"] == "cymatix unreachable"
        for _ in range(2):
            with recording(port):
                result = mcp.call("cymatix_health")["structuredContent"]
                assert result["availability"] == "available"


def test_a_slow_server_is_an_error_not_a_hang():
    release = threading.Event()

    def reply(method, path, body):
        if path == "/context":
            release.wait(30)
        return _reply(method, path, body)

    def run():
        with recording(reply=reply) as server, Stdio(server.url, CYMATIX_MCP_TIMEOUT="0.5") as mcp:
            started = time.monotonic()
            result = mcp.call("cymatix_context", query="q")
            assert time.monotonic() - started < 15
            return result

    try:
        python, rust = both(run)
    finally:
        release.set()
    assert python["isError"] and rust == python


# ── HTTP ──────────────────────────────────────────────────────────────


class Http:
    def __init__(self, server, profile: str = "lean", **env: str) -> None:
        self.port = free_port()
        options = ["mcp", "serve", "--http", "--port", str(self.port), "--profile", profile]
        self.process = subprocess.Popen([str(BINARY), *options], cwd=REPO, env=_env(server.url, **env), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)

    def __enter__(self):
        deadline = time.monotonic() + 40
        while True:
            assert self.process.poll() is None, "the server went away"
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return self
            except OSError:
                assert time.monotonic() < deadline
                time.sleep(0.05)

    def __exit__(self, *exc):
        self.process.terminate()
        self.process.wait(20)

    def post(self, method: str, params: dict | None = None, **headers: str):
        """Status and body."""
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp", data=json.dumps(message).encode("utf-8"),
            headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                     **{k.replace("_", "-"): v for k, v in headers.items()}})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=30) as reply:
                assert reply.headers["Content-Type"].startswith("application/json")
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read()

    def call(self, name: str, arguments: dict, **headers: str) -> dict:
        status, body = self.post("tools/call", {"name": name, "arguments": arguments}, **headers)
        assert status == 200, body
        return plain_result(body["result"])


@pytest.mark.parametrize("profile", ["lean", "full", "remote-read"])
def test_http_offers_the_tools_of_its_profile(profile, tmp_path):
    def listed():
        # What the profile says goes before the environment.
        with recording() as server, Http(server, profile, CYMATIX_MCP_FULL="1") as mcp:
            refused = mcp.call("cymatix_swap_db", {"path": "x"}) if profile != "full" else None
            assert "/admin/swap-db" not in [s[1] for s in server.seen]
            return mcp.post("tools/list")[1]["result"]["tools"], refused

    (python, no_python), (rust, no_rust) = both(listed)
    assert as_python_lists(rust) == [plain_tool(t) for t in python if t["name"] not in GONE]
    assert no_rust == no_python


def test_http_identity_and_sessions(tmp_path):
    with recording() as server, Http(server, CYMATIX_AGENT="env-agent") as mcp:
        def sent(arguments=None, tool="cymatix_context", **headers):
            before = len(server.seen)
            mcp.call(tool, {"query": "q", **(arguments or {})}, **headers)
            return next(s[2] for s in server.seen[before:] if s[1] == "/context")

        plain = sent()
        assert plain["agent"] == "env-agent"
        for body in (plain, sent({"session_id": "conv-1"}), sent({"session_id": "x"}, "cymatix_document_query")):
            assert body["ignore_delivered"] is True and "session_id" not in body
        named = sent(X_Cymatix_Agent="  agent-x  ", X_Cymatix_Party="Lab@Home")
        assert (named["agent"], named["party_id"]) == ("agent-x", "lab@home")
        odd = sent(X_Cymatix_Agent="a b", X_Cymatix_Party="p" * 65)
        assert odd["agent"] == "env-agent" and "party_id" not in odd
        mcp.call("cymatix_ingest", {"content": "x"}, X_Cymatix_User="Ada", X_Cymatix_Agent="Agent-X", X_Cymatix_Party="Lab")
        ingested = next(s[2] for s in server.seen if s[1] == "/ingest")
        assert ingested == {"content": "x", "content_type": "text", "party_id": "lab", "participant_handle": "ada", "agent_handle": "agent-x"}


def test_two_callers_do_not_mix_identity(tmp_path):
    with recording() as server, Http(server) as mcp, ThreadPoolExecutor(16) as pool:
        def one(n):
            answer = mcp.call("cymatix_context", {"query": f"q{n}"},
                              X_Cymatix_Party=f"party-{n % 2}", X_Cymatix_Agent=f"a{n}")
            assert "_error" not in str(answer), answer

        list(pool.map(one, range(100)))
        bodies = [s[2] for s in server.seen if s[1] == "/context"]
    assert len(bodies) == 100
    for body in bodies:
        n = int(body["query"][1:])
        assert (body["party_id"], body["agent"]) == (f"party-{n % 2}", f"a{n}")


def test_a_foreign_page_is_refused(tmp_path):
    with recording() as server, Http(server) as mcp:
        call = {"name": "cymatix_health", "arguments": {}}
        assert mcp.post("tools/call", call, Host="evil.example:11441")[0] == 421
        assert mcp.post("tools/call", call, Origin="http://evil.example")[0] == 403
        assert "/health" not in [s[1] for s in server.seen]
        assert mcp.post("tools/call", call, Origin="http://localhost:3000", Host="localhost:1")[0] == 200


def test_the_token_is_asked_for(tmp_path):
    def status(headers):
        for _ in range(5):
            try:
                return mcp.post("tools/list", **headers)[0]
            except (ConnectionAbortedError, ConnectionResetError):
                pass  # Python refuses before it has read the body; Windows may then drop the answer
        return "no answer"

    with recording() as server, Http(server, CYMATIX_MCP_HTTP_TOKEN=" s3cret ") as mcp:
        statuses = [status(headers) for headers in (
            {}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic s3cret"},
            {"Authorization": "bearer s3cret"})]
    assert statuses == [401, 401, 401, 200]


def test_a_caller_signs_in_as_themselves(tmp_path):
    """The server gets the caller's proof, and never this program's own."""
    call = {"name": "cymatix_context", "arguments": {"query": "x"}}
    with recording() as server, Http(server, CYMATIX_MCP_FORWARD_AUTH="1", CYMATIX_API_TOKEN="ours") as mcp:
        assert mcp.post("tools/call", call, Authorization="Bearer theirs")[0] == 200
        def sent():
            return [proof for _, path, _, proof in list(server.seen) if path == "/context"]
        assert sent() == ["Bearer theirs"]
        for nothing in ({}, {"Authorization": "Basic eHg="}, {"Authorization": "Bearer "}):
            try:
                assert mcp.post("tools/call", call, **nothing)[0] == 401
            except (ConnectionAbortedError, ConnectionResetError):
                pass  # Python refuses before it has read the body
        assert sent() == ["Bearer theirs"]
        assert not any(proof == "Bearer ours" for _, path, _, proof in server.seen if path == "/context")


def test_it_can_end_with_the_program_that_started_it():
    port = free_port()
    process = subprocess.Popen([str(BINARY), "mcp", "serve", "--http", "--port", str(port), "--until-stdin-closes"],
                               env=_env("http://127.0.0.1:9"), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert time.monotonic() < deadline and process.poll() is None
                time.sleep(0.05)
        time.sleep(0.3)
        assert process.poll() is None
        process.stdin.close()
        assert process.wait(10) == 0
    finally:
        process.kill()


@pytest.mark.parametrize("options,env,problem", [
    (["--http", "--host", "0.0.0.0"], {}, "loopback"),
    (["--http"], {"CYMATIX_MCP_ALLOW_NON_LOOPBACK": "1"}, "CYMATIX_MCP_ALLOW_NON_LOOPBACK"),
    # Both would read the same header.
    (["--http"], {"CYMATIX_MCP_FORWARD_AUTH": "1", "CYMATIX_MCP_HTTP_TOKEN": "t"}, "CYMATIX_MCP_FORWARD_AUTH"),
    (["--http"], {"CYMATIX_MCP_ALLOWED_HOSTS": "a.example"}, "CYMATIX_MCP_ALLOWED_HOSTS"),
    # Callers without a token would act with this program's own.
    (["--http"], {"CYMATIX_API_TOKEN": "t"}, "CYMATIX_MCP_HTTP_TOKEN"),
    (["--http"], {"CYMATIX_ADMIN_TOKEN": "t"}, "CYMATIX_MCP_HTTP_TOKEN"),
    ([], {"CYMATIX_CALLER_MODEL_CLASS": "huge"}, "CYMATIX_CALLER_MODEL_CLASS"),
    ([], {"CYMATIX_MCP_TIMEOUT": "soon"}, "CYMATIX_MCP_TIMEOUT"),
])
def test_what_is_not_supported_stops_the_start(options, env, problem):
    done = subprocess.run([str(BINARY), "mcp", "serve", *options], env=_env("http://127.0.0.1:9", **env),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
                          creationflags=NO_WINDOW)
    assert done.returncode != 0
    assert problem in done.stderr
    assert done.stdout == ""


def test_the_official_client_works_with_it(tmp_path):
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    async def use(streams):
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            result = await session.call_tool("cymatix_health", {})
            return len(tools), result.structured_content["availability"]

    with recording() as server, Http(server) as http:
        async def over_stdio():
            command = StdioServerParameters(command=str(BINARY), args=["mcp", "serve"], env=_env(server.url))
            async with stdio_client(command) as streams:
                return await use(streams)

        async def over_http():
            async with streamable_http_client(f"http://127.0.0.1:{http.port}/mcp") as streams:
                return await use(streams)

        assert anyio.run(over_stdio) == (10, "available")
        assert anyio.run(over_http) == (10, "available")
