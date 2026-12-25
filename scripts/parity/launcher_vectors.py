"""What Python's launcher makes of the settings of chat programs and of a server's answers, for the Rust launcher.

    python scripts/parity/launcher_vectors.py    # writes rust/cymatix/tests/data/launcher_vectors.json

``tests/test_rust_launcher.py`` fails when the file is out of date. Three parts: ``hosts`` (files of chat programs and
answers, then what the dashboard may show of them), ``states`` (answers of a server, then the state) and ``pages`` (a
state, then the HTML). ``SERVER`` and ``LAUNCHER`` stand for addresses, ``HOME`` and ``PROJECT`` for folders, ``LONG`` for
70,000 letters.
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cymatix_context.cli import cymatix_status
from cymatix_context.cli.cmd_mcp import supported_hosts
from cymatix_context.integrations.host_profiles import _claude_desktop_relative_path
from cymatix_context.launcher import collector
from cymatix_context.launcher.app import _get_templates
from cymatix_context.launcher.status_cache import unavailable_snapshot

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "rust" / "cymatix" / "tests" / "data" / "launcher_vectors.json"

Answers = Dict[str, List[Any]]


@contextmanager
def server(answers: Answers) -> Iterator[str]:
    """Answers each path with a status and JSON, or with a text as it is."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status, body = answers.get(self.path, [404, {"detail": "Not Found"}])
            data = (body if isinstance(body, str) else json.dumps(body)).replace("LONG", "x" * 70_000).encode()
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", "/health2")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


# ── chat programs ─────────────────────────────────────────────────────

PYTHON = {"command": "python", "args": ["-m", "cymatix_context.mcp_server"]}
WELL: Answers = {"/health": [200, {"status": "ok"}]}


def entry(url: Any = "SERVER", handle: Any = None, host: Any = None, **more: Any) -> Dict[str, Any]:
    env = {"CYMATIX_MCP_URL": url, "CYMATIX_MCP_HANDLE": handle, "CYMATIX_MCP_HOST": host}
    return {**PYTHON, "env": {k: v for k, v in env.items() if v is not None}, **more}


def as_json(one: Any, name: str = "cymatix-context") -> str:
    return json.dumps({"mcpServers": {name: one}})


def codex(more: str = "", skills: str = "", url: str = "SERVER") -> str:
    return (f"{skills if skills.startswith('skills') else ''}\n[mcp_servers.cymatix-context]\ncommand = 'python'\n"
            f"args = ['-m', 'cymatix_context.mcp_server']\n{more}\n[mcp_servers.cymatix-context.env]\n"
            f"CYMATIX_MCP_URL = '{url}'\nCYMATIX_MCP_HANDLE = 'me'\nCYMATIX_MCP_HOST = 'codex'\n"
            f"{'' if skills.startswith('skills') else skills}")


def sessions(*people: Any) -> Answers:
    return {**WELL, "/sessions?status=active": [200, {"participants": list(people)}]}


def person(handle: str = "me", host: str = "codex", status: str = "active") -> Dict[str, str]:
    return {"handle": handle, "mcp_host": host, "status": status}


CODEX, CODEX_SKILL = "HOME/.codex/config.toml", "HOME/.agents/skills/cymatix-context/SKILL.md"
CLAUDE, CLAUDE_SKILL = "HOME/.claude.json", "HOME/.claude/skills/cymatix-context/SKILL.md"
GEMINI, GEMINI_LIST = "HOME/.gemini/settings.json", "HOME/.gemini/mcp-server-enablement.json"
ANTI = "HOME/.gemini/config/mcp_config.json"

HOSTS: List[Dict[str, Any]] = [
    {"files": {}, "answers": {}},
    {"files": {}, "answers": WELL},
    {"files": {CLAUDE: as_json(entry())}, "answers": {}},
    {"files": {CLAUDE: as_json(entry())}, "answers": WELL},
    {"files": {CLAUDE: as_json(entry(url="LAUNCHER"))}, "answers": WELL},
    *[{"files": {CLAUDE: as_json(entry(url=url))}, "answers": WELL} for url in (
        "http://example.org:1", "ftp://127.0.0.1:1", "http://me:pw@127.0.0.1:1", "http://127.0.0.1:1/?q", "", "x", "SERVER/", None, 5)],
    {"files": {CLAUDE: as_json(entry(), "cymatix_context")}, "answers": WELL},
    {"files": {CLAUDE: as_json(None)}, "answers": WELL},
    {"files": {CLAUDE: as_json("python")}, "answers": WELL},
    {"files": {CLAUDE: as_json({**entry(), "command": "py"})}, "answers": WELL},
    {"files": {CLAUDE: as_json({**entry(), "env": []})}, "answers": WELL},
    {"files": {CLAUDE: '{"mcpServers": []}'}, "answers": WELL},
    {"files": {CLAUDE: "{"}, "answers": WELL},
    {"files": {CLAUDE: "[]"}, "answers": WELL},
    {"files": {CLAUDE: as_json(entry(handle="me", host="codex")), CLAUDE_SKILL: "x"}, "answers": sessions(person())},
    {"files": {"PROJECT/.mcp.json": as_json(entry()), CLAUDE: "{", CODEX: codex()}, "answers": WELL},
    {"files": {CLAUDE: as_json(entry()), CODEX: codex()}, "answers": WELL},
    {"files": {"CLAUDE_DESKTOP": as_json(entry()), CODEX: codex()}, "answers": WELL},
    {"files": {"CLAUDE_DESKTOP": as_json(entry()), CLAUDE_SKILL: "x"}, "answers": WELL},
    {"files": {CODEX: codex()}, "answers": sessions(person())},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": sessions(person())},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": sessions(person("other"), person(host="x"), person(status="idle"))},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": sessions(person("other"), {"handle": "me"}, person())},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": sessions(person(), 5)},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": {**WELL, "/sessions?status=active": [200, {"participants": {}}]}},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": {**WELL, "/sessions?status=active": [500, "no"]}},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": {**sessions(person()), "/health": [503, {"status": "degraded"}]}},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": {"/health": [200, "[1]"]}},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": {"/health": [200, "<html>"]}},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": {"/health": [302, ""], "/health2": [200, {"status": "ok"}]}},
    {"files": {CODEX: codex(), CODEX_SKILL: "x"}, "answers": {"/health": [200, '{"status": "ok", "x": "LONG"}']}},
    {"files": {CODEX: codex("enabled = false"), CODEX_SKILL: "x"}, "answers": WELL},
    {"files": {CODEX: codex("enabled = 1"), CODEX_SKILL: "x"}, "answers": WELL},
    *[{"files": {CODEX: codex(skills=skills), CODEX_SKILL: "x"}, "answers": sessions(person())} for skills in (
        "[skills]\nx = 1", "skills = 1", "[skills]\nconfig = 1", "[skills]\nconfig = [1]",
        "[[skills.config]]\npath = 'HOME/.agents/skills/cymatix-context/SKILL.md'\nenabled = false",
        "[[skills.config]]\npath = 'HOME/.agents/skills/x/../cymatix-context/SKILL.md'\nenabled = true",
        "[[skills.config]]\npath = 'HOME/.agents/skills/cymatix-context/SKILL.md'",
        "[[skills.config]]\npath = 'HOME/other'\n[[skills.config]]\nname = 'x'")],
    {"files": {"PROJECT/.codex/config.toml": codex(), "PROJECT/.agents/skills/cymatix-context/SKILL.md": "x"}, "answers": sessions(person())},
    *[{"files": {GEMINI: as_json(entry()), "HOME/.gemini/skills/cymatix-context/SKILL.md": "x", **({GEMINI_LIST: text} if text else {})}, "answers": WELL}
      for text in (None, "{}", '{"cymatix-context": {"enabled": false}}', '{"cymatix-context": {"enabled": true}}', '{"x": 1}',
                   '{"x": {"enabled": 1}}', "[]", "{", '{"cymatix-context": null}')],
    *[{"files": {ANTI: as_json(entry(**more))}, "answers": WELL} for more in ({}, {"disabled": True}, {"disabled": False}, {"disabled": 0})],
    {"files": {"HOME/.gemini/config/plugins/cymatix-context/mcp_config.json": as_json(entry(url="http://127.0.0.1:9")), ANTI: as_json(entry()),
               "HOME/.gemini/config/skills/cymatix-context/SKILL.md": "x"}, "answers": WELL},
]


def hosts() -> list:
    out = []
    for case in HOSTS:
        with tempfile.TemporaryDirectory() as temp, server(case["answers"]) as url:
            base = Path(temp).resolve()
            home, project = base / "home", base / "project"
            project.mkdir()
            home.mkdir()
            launcher = "http://127.0.0.1:9"

            def real(text: str) -> str:
                places = {"HOME": home.as_posix(), "PROJECT": project.as_posix(), "SERVER": url, "LAUNCHER": launcher,
                          "CLAUDE_DESKTOP": f"{home.as_posix()}/{_claude_desktop_relative_path()}"}
                for name in sorted(places, key=len, reverse=True):
                    text = text.replace(name, places[name])
                return text

            for path, text in case["files"].items():
                file = Path(real(path))
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(real(text), encoding="utf-8")
            with mock.patch.object(cymatix_status, "DEFAULT_SERVER_URL", url):
                read = collector.default_status_reader(workspace=project, home=home, origin=launcher)
                shown = collector.project_host_status(read())
        assert shown is not None, case
        out.append({**case, "shown": shown})
    return out


# ── the state of a server ─────────────────────────────────────────────


def session(i: int, status: str = "active", **more: Any) -> Dict[str, Any]:
    return {"participant_id": f"{i:032x}", "party_id": "local", "handle": f"agent{i}", "workspace": None, "status": status,
            "last_seen_s_ago": 10.5 * i, "agent_kind": None, "mcp_host": None, **more}


def event(request: str, stage: str, ms: float, ts: float, **more: Any) -> Dict[str, Any]:
    return {"request_id": request, "stage": stage, "ms": ms, "ts": ts, **more}


PIPELINE = [
    event("r0", "assemble", 1.0, 1.0, delivered_chunks=1, delivered_chars=100),  # its beginning rolled off
    event("r1", "classify", 0.1234, 2.0), event("r1", "extract", 0.2, 2.1), event("r1", "express", 33.3337, 2.2),
    event("r1", "delivery_lookup", 5.0, 2.3), event("r1", "assemble", 7.25, 2.4, delivered_chunks=12, delivered_chars=34567),
    event("r1", "tail_writes", 100.0, 2.5),
    event("r2", "classify", 0.05, 3.0), event("r2", "express", 12.05, 3.1), event("r2", "express", 0.05, 3.1),
    event("r3", "classify", 1, 4), event("r3", "assemble", 2, 4.5, delivered_chunks=None, delivered_chars=5),
    event("r4", "classify", 0.0, 5.0), {"stage": "splice", "ms": None}, {"request_id": "r5"},
]
STATS = {"total_genes": 12345, "total_chars_raw": 5_400_000, "total_chars_compressed": 1_234_567, "compression_ratio": 4.375, "version": " 0.15.0 "}
HEALTH = {"status": "ok", "ribosome": "none", "message": "fine", "checks": {}, "version": "0.15.1"}
TOKENS = {"session": {"total": 5, "estimated_total": 7}, "lifetime": {"total": 1234567, "estimated_total": 89}}
COMPONENTS = {"count": 4, "last_activity_s_ago": 3.5, "components": [
    {"name": "ribosome", "kind": "llm", "status": "idle"}, {"name": "cpu_tagger", "kind": "cpu", "status": "active", "backend": None},
    {"name": "Entity_Graph", "kind": "index", "status": "off", "backend": "sqlite", "description": ""},
    {"name": "x<y", "kind": "a&b", "status": "it's", "backend": "\"q\"", "description": "own / text"}]}
PEOPLE = [
    session(1), session(2, handle="Agent1", workspace="w"), session(3, handle="AGENT1", last_seen_s_ago=0.5, agent_kind="claude-code", mcp_host="vscode",
                                                                    model_id="m<1>", ide_detected="cursor", ide_detection_via="env:CURSOR_TRACE_ID"),
    session(4, "idle", party_id="other", agent_kind="codex", mcp_host="Codex"), session(5, "gone", mcp_host="unknown"), session(6, "stale", mcp_host="zed"),
    session(7, "odd"), session(8, last_seen_s_ago=3),
]
FULL: Answers = {
    "/stats": [200, STATS], "/sessions?status=all": [200, {"participants": PEOPLE}], "/health": [200, HEALTH],
    "/admin/components": [200, COMPONENTS], "/metrics/tokens": [200, TOKENS],
    "/admin/genome": [200, {"path": "/x/genome.db", "configured_path": "genome.db", "env_override": None, "size_bytes": 5, "total_genes": 0, "error": None, "more": 1}],
    "/debug/pipeline/recent?limit=128": [200, {"events": PIPELINE, "ring_max": 256}],
    "/api/ps": [200, {"models": [{"name": "gemma4:e2b", "size": 5_000_000_000}, {"size": 0}]}],
}


def only(*paths: str, **other: Any) -> Answers:
    return {**{path: copy.deepcopy(FULL[path]) for path in paths}, **other}


STATES: List[Answers] = [
    {},
    FULL,
    only("/stats"),
    only("/health"),
    {"/health": [503, HEALTH]},
    *[{"/health": [200, {**HEALTH, "status": "degraded", "checks": checks}]} for checks in (
        {"upstream_ready": False, "genome_ready": False}, {"genome_ready": False}, {}, None)],
    {"/health": [200, {"status": "degraded", "message": None}]},
    {"/sessions?status=all": [200, {"participants": []}], "/admin/components": [200, {"components": [{"name": "Ribosome "}]}], "/metrics/tokens": [200, {"session": {}, "lifetime": {}}]},
    {"/sessions?status=all": [200, {"participants": [session(1, "gone")]}], "/admin/genome": [200, {}]},
    {"/sessions?status=all": [200, {"participants": [session(1)]}], "/debug/pipeline/recent?limit=128": [200, {"events": []}]},
    {"/debug/pipeline/recent?limit=128": [200, {"events": [event("a", "classify", 1.0, 1.0)], "ring_max": None}]},
    {"/debug/pipeline/recent?limit=128": [200, {"events": [event(f"r{i}", stage, i * 1.1, i + n / 10, **({"delivered_chunks": i, "delivered_chars": i * 1000} if n else {}))
                                                           for i in range(25) for n, stage in enumerate(("classify", "assemble"))], "ring_max": 64}]},
    {"/stats": [200, "no JSON"], "/health": [200, "[]"], "/api/ps": [200, {"models": []}]},
]


def _supervisor(url: str) -> SimpleNamespace:
    return SimpleNamespace(cymatix_host="127.0.0.1", cymatix_port=int(url.rsplit(":", 1)[1]))


def states() -> list:
    out = []
    for answers in STATES:
        with server(answers) as url:
            made = collector.StateCollector(_supervisor(url), ollama_base_url=url, status_cache=mock.Mock(wall_now=lambda: None))  # type: ignore[arg-type]
            with mock.patch.multiple(made, _collect_cymatix_process=lambda: {"running": True}, _switchboard_panel=dict, _database_panel=dict,
                                     _host_status_panel=lambda *a: {}):
                state = made.collect()
        for own in ("switchboard", "host_status"):
            del state[own]
        out.append({"answers": answers, "state": state})
    return out


# ── the pages ─────────────────────────────────────────────────────────

ODD = """<b> & "quoted" 'single' / \\ \u00fc \u2014 {{ x }}"""


def store(name: str, **more: Any) -> Dict[str, Any]:
    return {"name": name, "path": f"C:\\stores\\{name}.db", "size_bytes": 5, "size_mb": 0.0, "size_human": "5 B", "sidecar_bytes": 0, "sidecar_human": "0 B",
            "total_disk_bytes": 5, "total_disk_human": "5 B", "mtime": 1.5, "total_genes": 1234567, "folders": [], "error": None, "is_active": False,
            "settings": {"frozen": False, "sync_enabled": None, "sync_roots": []},
            "sync": {"enabled": False, "roots": [], "source": "global", "include": [".md"], "exclude": [], "max_file_bytes": 2_000_000, "max_file_human": "1.91 MB"}, **more}


SYNC = {"enabled": True, "roots": ["/a b/<c>", ODD], "source": "store", "include": [".md", ".\u00fc"], "exclude": ["it's", "a\"b"], "max_file_bytes": 5000, "max_file_human": "4.88 KB"}
DATABASE = {"active_path": "x", "count": 4, "volume": {"used_human": "1.00 TB", "free_human": "5 B", "total_human": "2.00 TB", "used_pct": 50.0},
            "live": {"path": None, "total_genes": 1000, "env_override": "C:\\x", "error": ODD},
            "entries": [
                store("active", is_active=True, sync=SYNC, settings={"frozen": False, "sync_enabled": True, "sync_roots": SYNC["roots"]},
                      folders=[{"prefix": ODD, "document_count": 5000}, {"prefix": "a/b", "document_count": 1}]),
                store("frozen", settings={"frozen": True, "sync_enabled": True, "sync_roots": ["/x"]}, sync={**SYNC, "enabled": False, "roots": ["/x"]}),
                store("global", sync={**SYNC, "source": "global", "roots": ["/one"]}), store(ODD, error=ODD, size_human="", total_disk_human="", size_mb=12.5)]}
GRAPH = {"available": True, "path": ODD, "total_genes": 1000, "cover_connected_genes": 999, "cover_links": 5, "cover_rows": 10000, "chunk_of_rows": 0,
         "harmonic_links": 1, "entities": 2, "entity_memberships": 3}
SETTING = {"label": "rerank_enabled", "value": "on", "group": "retrieval", "description": ODD, "active": True}
BASE = {"cymatix": {"running": True, "start_pending": False, "pid": 5, "port": 11437, "availability": "available", "next_action": "x",
                    "paths": {"state_file": ODD, "cymatix_log": ODD}}}


def pages(hosts_: list, states_: list) -> list:
    def host_status(case: Dict[str, Any], **more: Any) -> Dict[str, Any]:
        child = {"state": "running", "source": "supervisor", "observed_at": "2026-12-24T00:00:00Z"}
        return {**unavailable_snapshot(), "freshness": "fresh", "age_s": 0.123, "fresh_for_s": 4.877, "observed_at": "2026-12-24T00:00:00Z", **case["shown"], "launcher": child, **more}

    stopped = {"cymatix": {**BASE["cymatix"], "running": False, "availability": "unavailable", "orphan_pid": 9, "last_error": {"operation": "start", "message": ODD, "at": 1.0}}}
    some = [stopped, {"cymatix": {"running": False}}, {**BASE, "needs_db_selection": True}, {"cymatix": {**BASE["cymatix"], "start_pending": True}},
            {"cymatix": {**BASE["cymatix"], "availability": "degraded", "health_message": None}},
            {**BASE, "update": {"update_available": True, "latest_version": ODD, "current_version": "1"}},
            {**BASE, "switchboard": {"error": ODD, "settings": []}},
            {**BASE, "switchboard": {"settings": [SETTING, {**SETTING, "active": False, "value": "off"}, {**SETTING, "description": "", "value": "7000"}], "summary": "rrf \u00b7 x"}},
            {**BASE, "database": DATABASE}, {**BASE, "database": {"error": ODD, "entries": []}}, {**BASE, "database": {"entries": [], "count": 0, "volume": None, "live": {"total_genes": None}}},
            {**BASE, "graph_summary": GRAPH}, {**BASE, "graph_summary": {**GRAPH, "cover_links": None}}, {**BASE, "graph_summary": {"available": False, "path": "x", "error": ODD}},
            {**BASE, "lanes": [{"name": "stable", "primary": True, "port": 1}, {"name": "a", "primary": False, "port": 2, "running": True, "genome": ODD, "genome_source": "snapshot:stable"},
                               {"name": "b", "primary": False, "port": 3, "running": False, "genome": "x", "genome_source": ""}]},
            {**BASE, "host_status": {**unavailable_snapshot(), "launcher": {"state": "unreachable", "source": "supervisor", "observed_at": None}}},
            {**BASE, "host_status": host_status(hosts_[0], freshness="stale", refresh_state="failed", fresh_for_s=0.0, next_action=ODD + "x" * 600)}]
    some += [{**BASE, "host_status": host_status(case)} for case in hosts_[::8]]
    some += [{**state["state"], "cymatix": {**BASE["cymatix"], **state["state"]["cymatix"]}} for state in states_]
    lacking = {"lacks_bench": True, "lacks_plugins": True}
    contexts = [("components/panels.html", {"state": state}) for state in some]
    contexts += [("components/panels.html", {"state": BASE, "plugin_panels": [{"id": ODD, "title": ODD, "html": "<i>&amp;</i>"}]})]
    contexts += [("dashboard.html", {"state": state, "launcher_port": 11438, "embedded": embedded, "mcp_hosts": supported_hosts(), **lacking})
                 for state in (stopped, some[14], states_[1]["state"]) for embedded in (False, True)]
    templates = _get_templates()
    # As JSON gives it back, so that both render the same.
    return [{"template": name, "context": context, "html": templates.get_template(name).render(**json.loads(json.dumps(context)))} for name, context in contexts]


def text() -> str:
    hosts_, states_ = hosts(), states()
    return json.dumps({"hosts": hosts_, "states": states_, "pages": pages(hosts_, states_)}, indent=1) + "\n"


if __name__ == "__main__":
    OUT.write_text(text(), encoding="utf-8", newline="\n")
    print(OUT, OUT.stat().st_size)
