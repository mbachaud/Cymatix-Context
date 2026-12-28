"""Plugins that control access: both servers do what the same rules say.

The rules are functions of the test. A Python plugin asks them for the Python
server, and the program ``test-plugin`` for the Rust one. Needs ``CYMATIX_RS``
or a built ``cymatix``, and ``test-plugin`` beside it; CI runs it on all
systems.
"""
from __future__ import annotations

import json
import math
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from scripts.parity import tape
from scripts.parity.goldens import REL_TOL
from tests.test_parity_security import QUERY, Asked, both, same
from tests.test_rust_ingest_command import BINARY

HELPER = None if BINARY is None else Path(BINARY).with_name("test-plugin" + Path(BINARY).suffix)
if HELPER is not None and not HELPER.exists():
    HELPER = Path(__file__).resolve().parents[1] / "rust/target/debug" / HELPER.name
pytestmark = pytest.mark.skipif(BINARY is None or not HELPER.exists(), reason="no cymatix or test-plugin program")

GUARDS = ("authenticate", "authorize", "retrieval_scope", "ingest_policy", "audit")

PYTHON_PLUGIN = '''
import dataclasses, json, urllib.request
from cymatix_context.plugins.api import AuthzDecision, IngestDecision, Principal, QueryScope


def ask(part, question):
    request = urllib.request.Request("http://127.0.0.1:PORT/v1/" + part, json.dumps(question).encode())
    with urllib.request.urlopen(request, timeout=10) as reply:
        return json.loads(reply.read())


def told(principal):
    return None if principal is None else {**dataclasses.asdict(principal)}


class Plugin:
    name, version, requires_core = "guard", "1", ">=0"


def authenticate(self, request):
    headers = {}
    for name, value in request.headers.items():
        if name in ("authorization", "cookie") or name.startswith("x-"):
            headers.setdefault(name, []).append(value)
    who = ask("authenticate", {"method": request.method, "path": request.url.path, "headers": headers,
                               "client_ip": request.client.host})["principal"]
    if who is None:
        return None
    who = {"auth_method": "plugin", **who}
    return Principal(**{k: tuple(v) if isinstance(v, list) else v for k, v in who.items()})


def authorize(self, principal, action, resource):
    answer = ask("authorize", {"principal": told(principal), "action": action, "path": resource["path"], "method": resource["method"]})
    return AuthzDecision(allowed=answer["allowed"], reason=answer.get("reason", ""))


def retrieval_scope(self, principal, meta):
    scope = ask("retrieval_scope", {"principal": told(principal), **meta})["scope"]
    return None if scope is None else QueryScope(**{k: tuple(v) if isinstance(v, list) else v for k, v in scope.items()})


def ingest_policy(self, content, content_type, metadata, principal):
    return IngestDecision(**ask("ingest_policy", {"principal": told(principal), "content": content, "content_type": content_type, "metadata": metadata}))


def on_audit_event(self, event):
    event = dataclasses.asdict(event)
    event["subject"] = event.pop("principal_subject")
    ask("audit", {"events": [event]})


for part, hook in {"authenticate": authenticate, "authorize": authorize, "retrieval_scope": retrieval_scope,
                   "ingest_policy": ingest_policy, "audit": on_audit_event}.items():
    if part in OFFERS:
        setattr(Plugin, hook.__name__, hook)
make = Plugin
'''


class Rules:
    """Answers the plugins of one server, and remembers what was asked."""

    def __init__(self, **rules) -> None:
        self.rules, self.asked = rules, []
        this = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                part, question = self.path.rsplit("/", 1)[1], json.loads(body)
                this.asked.append((part, question))
                rule = this.rules.get(part, {})
                answer = rule(question) if callable(rule) else rule
                status = 200
                if answer == "hang":
                    time.sleep(7)
                elif answer in ("crash", "error"):
                    status = {"crash": 599, "error": 500}[answer]
                data = (answer if isinstance(answer, str) else json.dumps(answer)).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def told(self, part):
        return [question for asked, question in list(self.asked) if asked == part]


class PythonRules:
    """What the plugin of the Python server was asked."""

    def __init__(self, live: Rules) -> None:
        self.live = live

    def told(self, part):
        return tape.answer(["told", part], lambda: self.live.told(part))


def data_folder(home: Path) -> Path:
    if sys.platform == "win32":
        return home / "local" / "cymatix" / "cymatix"
    if sys.platform == "darwin":
        return home / "Library/Application Support/cymatix"
    return home / "share" / "cymatix"


def plugin(home: Path, engine: str, port: int, offers, name="guard") -> None:
    folder = data_folder(home) / "plugins" / name
    folder.mkdir(parents=True)
    if engine == "python":
        (folder / "src").mkdir()
        source = PYTHON_PLUGIN.replace("PORT", str(port)).replace("OFFERS", repr(tuple(offers)))
        (folder / "src" / "guard_rules.py").write_text(source, encoding="utf-8")
        old = {"authenticate": "auth", "authorize": "authz"}
        manifest = {"name": name, "version": "1", "publisher": "tests", "requires_core": ">=0", "entry": "guard_rules:make", "requires": [],
                    "capabilities": [old.get(part, part) for part in offers], "files": {}}
    else:
        program = "guard" + HELPER.suffix
        shutil.copy2(HELPER, folder / program)
        systems = [f"{system}-{cpu}" for system in ("windows", "linux", "macos") for cpu in ("x64", "arm64")]
        manifest = {"protocol": 1, "name": name, "version": "1", "publisher": "tests", "requires_core": ">=0",
                    "programs": {system: program for system in systems}, "provides": list(offers), "files": {}}
        mode = home / ".cymatix" / "plugin-data" / name / "mode"
        mode.parent.mkdir(parents=True)
        mode.write_text(f"ask {port}", encoding="utf-8")
    (folder / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")


@contextmanager
def guarded(tmp_path: Path, rules: dict, settings="", offers=None, **env):
    """The two servers, each with a plugin that goes by these rules."""
    offers = [part for part in GUARDS if part in rules] if offers is None else offers
    asked, homes, more = [], [], []
    for engine in ("python", "rust"):
        home = tmp_path / f"{engine}-home"
        asked.append(Rules(**rules))
        plugin(home, engine, asked[-1].port, offers)
        homes.append({"HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home / "local"),
                      "XDG_DATA_HOME": str(home / "share")})
        # Python asks Windows for its folder, which no variable moves.
        more.append(f"[plugins]\ndir = '{(data_folder(home) / 'plugins').as_posix()}'")
    with both(tmp_path, settings, engines=homes, more=more, CYMATIX_ALLOW_UNSIGNED_PLUGINS="1", **env) as servers:
        yield servers, (PythonRules(asked[0]), asked[1])


PEOPLE = {
    "ann": {"subject": "ann", "org_id": "local", "party_id": "parity-caller", "roles": ["member"]},
    "bob": {"subject": "bob", "org_id": "local", "party_id": "party-b", "roles": ["member"]},
    "boss": {"subject": "boss", "org_id": "local", "roles": ["org_admin"]},
    "far": {"subject": "far", "org_id": "acme", "party_id": "acme-lab", "roles": ["org_admin"]},
    "eve": {"subject": "eve", "roles": ["member"]},
    "root": {"subject": "root", "roles": ["admin"], "attributes": {"since": 2020}},
}
SCOPES = {
    "ann": {"party_id": "parity-caller", "allow_unattributed": False},
    "bob": {"party_id": "party-b"},
    "boss": {"org_id": "local"},
    "far": {"org_id": "acme", "allow_unattributed": False},
    "eve": {"deny_all": True},
    "root": None,
}


def by_token(question):
    given = question["headers"].get("authorization", [""])[0]
    return {"principal": PEOPLE.get(given.removeprefix("Bearer "))}


def scope_of(question):
    who = question["principal"]
    return {"scope": SCOPES[who["subject"]] if who else {"deny_all": True}}


def may(question):
    who, action = question["principal"], question["action"]
    if action.startswith("admin.") and "admin" not in who["roles"]:
        return {"allowed": False, "reason": f"{who['subject']} may not {action}"}
    return {"allowed": True}


ALL = {"authenticate": by_token, "authorize": may, "retrieval_scope": scope_of, "audit": {},
       "ingest_policy": {"allowed": True}}


def as_(name):
    return {"Authorization": f"Bearer {name}"}


VARIES = {"latency_ms", "packet_id", "event_id", "ts", "started_at", "registered_at", "participant_id", "delivery_id",
          "delivered_at", "retrieval_id", "total_ms", "tier_totals_ms", "content_hash", "calibration_age_days", "plr_confidence"}


def steady(value):
    if isinstance(value, dict):
        return {k: steady(v) for k, v in value.items() if k not in VARIES}
    return [steady(v) for v in value] if isinstance(value, list) else value


def differences(ours, theirs, at="") -> list:
    """Where two answers differ, for whoever has to find out why."""
    if isinstance(ours, dict) and isinstance(theirs, dict):
        return [d for k in {**ours, **theirs} for d in differences(ours.get(k, "-"), theirs.get(k, "-"), f"{at}.{k}")]
    if isinstance(ours, list) and isinstance(theirs, list) and len(ours) == len(theirs):
        return [d for n, (a, b) in enumerate(zip(ours, theirs)) for d in differences(a, b, f"{at}[{n}]")]
    if isinstance(ours, float) and isinstance(theirs, float):
        # Their SQLite may round the last digit differently, as on macOS.
        return [] if math.isclose(ours, theirs, rel_tol=REL_TOL) else [(at, ours, theirs)]
    return [] if ours == theirs else [(at, ours, theirs)]


def ids_in(value, known):
    text = json.dumps(value)
    return {one for one in known if one in text}


def owners(tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "rust" / "store.db")
    rows = conn.execute("SELECT g.gene_id, a.party_id FROM genes g LEFT JOIN gene_attribution a USING (gene_id)").fetchall()
    conn.close()
    return dict(rows)


BODY = {"query": "handbook travel policy", "read_only": True, "verbose": True}


def test_what_everybody_sees(tmp_path):
    """Whole answers of both servers, for each kind of caller."""
    with guarded(tmp_path, ALL) as (servers, _):
        owner = owners(tmp_path)
        for name in PEOPLE:
            party = PEOPLE[name].get("party_id")
            may_see = {
                "ann": {one for one, held in owner.items() if held == party},
                "bob": {one for one, held in owner.items() if held in (party, None)},
                "boss": set(owner), "root": set(owner), "far": set(), "eve": set(),
            }[name]
            seen = set()
            # In Python who names no party reads as the one of the settings,
            # which would be one for all organisations.
            is_alike = name != "boss"
            for path, more in (("/context", {}), ("/context", {"response_mode": "packet"}), ("/context/packet", {}),
                               ("/context/refresh-plan", {}), ("/fingerprint", {"profile": "quality"}),
                               ("/fingerprint", {"party_id": "party-c"})):
                python, rust = (ask("POST", path, {**BODY, **more}, headers=as_(name)) for ask in servers)
                assert rust[0] == python[0] == 200, (name, path)
                assert not is_alike or not differences(steady(rust[2]), steady(python[2])), (name, path)
                found = ids_in(rust[2], owner)
                assert found <= may_see, (name, path)
                seen |= found
            assert bool(seen) == bool(may_see), name
            for one in list(owner)[::4] + ["not-there"]:
                for path in (f"/genes/{one}", f"/documents/{one}?party_id=party-c", f"/context/expand?gene_id={one}&direction=sideways&k=20"):
                    python, rust = (ask("GET", path, headers=as_(name)) for ask in servers)
                    assert not is_alike or rust[0] == python[0] and not differences(steady(rust[2]), steady(python[2])), (name, path)
                own = party or {"boss": "org:local"}.get(name, "parity-caller")
                is_found = one in may_see and owner[one] in (own, None)
                assert servers[1]("GET", f"/genes/{one}", headers=as_(name))[0] == (200 if is_found else 404), (name, one, owner.get(one, "-"))


def test_nobody_without_a_name_and_what_plugins_are_asked(tmp_path):
    with guarded(tmp_path, ALL) as (servers, asked):
        for headers in ({}, as_("nobody")):
            assert same(servers, "GET", "/stats", headers=headers)[0] == 401
        # Python tells a stranger more, unless require_auth is on.
        assert servers[1]("GET", "/health")[2] == {"status": "ok"} and servers[0]("GET", "/health")[0] == 200
        assert not asked[1].told("authorize"), "nobody is there to ask about"
        for method, path, body in (("GET", "/admin/config-dump", None), ("POST", "/admin/refresh", None),
                                   ("POST", "/admin/vacuum", None), ("GET", "/%61dmin/config-dump", None)):
            assert same(servers, method, path, body, headers=as_("ann"), only_status=True)[0] == 403, path
        assert same(servers, "POST", "/admin/refresh", headers=as_("ann"))[2] == {"error": "ann may not admin.write"}
        assert same(servers, "POST", "/admin/refresh", headers=as_("root"))[0] == 200
        python, rust = asked
        assert rust.told("authorize") == python.told("authorize")
        told = rust.told("authorize")[-1]["principal"]
        assert told["attributes"] == {"since": 2020} and told["auth_method"] == "plugin"
        last = rust.told("authenticate")[-1]
        assert last["headers"] == {"authorization": ["Bearer root"]} and last["client_ip"] == "127.0.0.1"


def test_registering_and_sessions_stay_in_the_organisation(tmp_path):
    with guarded(tmp_path, ALL) as (servers, _):
        def post(path, body, name, **kw):
            return same(servers, "POST", path, body, headers=as_(name), only_status=True, **kw)[0]
        assert post("/sessions/register", {"party_id": "acme-lab", "handle": "fay"}, "far") == 200
        assert post("/sessions/register", {"party_id": "acme-lab", "handle": "mole"}, "boss") == 403
        assert post("/sessions/register", {"party_id": "no-org", "handle": "root"}, "root") == 200
        assert post("/sessions/register", {"party_id": "no-org", "handle": "mole"}, "far") == 403
        # Nobody registered this one, but it owns documents. Python hands it over.
        taken = {"party_id": "party-b", "handle": "mole"}
        assert servers[1]("POST", "/sessions/register", taken, headers=as_("far"))[0] == 403
        assert post("/sessions/register", {"party_id": "eve-lab", "handle": "eve"}, "eve") == 403
        for name in PEOPLE:
            python, rust = (ask("GET", "/sessions?status=all", headers=as_(name))[2] for ask in servers)
            assert [p["handle"] for p in rust["participants"]] == [p["handle"] for p in python["participants"]], name
        fay = [ask("GET", "/sessions", headers=as_("far"))[2]["participants"][0]["participant_id"] for ask in servers]
        for name, status in (("far", 200), ("boss", 403), ("root", 200)):
            for path, body in (("announce", {"model_id": "m"}), ("heartbeat", {})):
                found = [ask("POST", f"/sessions/{one}/{path}", body, headers=as_(name))[0] for ask, one in zip(servers, fay)]
                assert found == [status, status], (name, path)
        for name, status in (("far", 200), ("boss", 403), ("eve", 403)):
            assert post("/hitl/emit", {"party_id": "acme-lab", "pause_type": "ask"}, name) == status
        for name in PEOPLE:
            python, rust = (ask("GET", "/hitl/recent", headers=as_(name))[2]["count"] for ask in servers)
            assert rust == python == (1 if name in ("far", "root") else 0), name
        # Of a party in the organisation one may see what it sees; of others not.
        for name, party in (("boss", "no-org"), ("far", "acme-lab")):
            for ask in servers:
                assert ask("POST", "/fingerprint", {**BODY, "party_id": party}, headers=as_(name))[0] == 200
        # A session belongs to who began it.
        first = {**QUERY, "party_id": "x"}
        for ask in servers:
            assert ask("POST", "/context", first, headers=as_("bob"))[0] == 200
        counts = {name: same(servers, "GET", "/session/chat-1/manifest", headers=as_(name), only_status=True) and
                  [ask("GET", "/session/chat-1/manifest", headers=as_(name))[2]["count"] for ask in servers] for name in ("bob", "ann")}
        assert counts["bob"][0] == counts["bob"][1] > 0 and counts["ann"] == [0, 0]


def test_traces_stay_in_the_organisation(tmp_path):
    with guarded(tmp_path, ALL, CYMATIX_TRACE_ENABLED="1") as (servers, _):
        ids = [ask("POST", "/context", QUERY, headers=as_("bob"))[2][0]["packet_id"] for ask in servers]
        action = {"tool_name": "open", "session_id": "chat-1", "args": {}}
        assert same(servers, "POST", "/trace/action", action, headers=as_("boss"), only_status=True)[0] == 200
        assert same(servers, "POST", "/trace/action", action, headers=as_("eve"), only_status=True)[0] == 403
        deadline = time.monotonic() + 10
        while any(ask("GET", f"/trace/{one}", headers=as_("root"))[0] != 200 for ask, one in zip(servers, ids)):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        for name in PEOPLE:
            sees = 200 if name in ("ann", "bob", "boss", "root") else 404
            assert [ask("GET", f"/trace/{one}", headers=as_(name))[0] for ask, one in zip(servers, ids)] == [sees] * 2, name
            python, rust = (len(ask("GET", "/trace/recent", headers=as_(name))[2]) for ask in servers)
            assert rust == python, name
            assert (rust > 0) == (sees == 200)


def test_storing(tmp_path):
    """Whose a text becomes, and what the policy makes of it."""
    def policy(question):
        text = question["content"]
        if "forbidden" in text:
            return {"allowed": False, "reason": "not that"}
        return {"allowed": True, "content": text.replace("4711", "[number]") if "4711" in text else None,
                "metadata_patch": {"seen_by": "policy"}}

    with guarded(tmp_path, {**ALL, "ingest_policy": policy}) as (servers, asked):
        stored = {}
        for name, more in (("ann", {"party_id": "party-b"}), ("boss", {"party_id": "party-b"}), ("boss", {}),
                           ("boss", {"party_id": "acme-lab"}), ("boss", {"org_id": "acme"}), ("far", {}), ("eve", {}),
                           ("root", {"party_id": "party-c", "org_id": "local"})):
            note = {"content": f"The lighthouse at Skagen, noted by {name} {sorted(more)}. The code is 4711.", **more}
            status, _, body = same(servers, "POST", "/ingest", note, headers=as_(name))
            assert (status == 200) == ("error" not in body), (name, more)
            if status == 200:
                stored[body["gene_ids"][0]] = name
        assert len(stored) == 4
        assert same(servers, "POST", "/ingest", {"content": "A forbidden word."}, headers=as_("ann"))[2] == {"error": "not that"}
        python, rust = asked
        assert rust.told("ingest_policy") == python.told("ingest_policy")
        import sqlite3
        def attributed(engine):
            conn = sqlite3.connect(tmp_path / engine / "store.db")
            found = conn.execute(
                "SELECT gene_id, org_id, party_id, participant_id IS NULL, agent_id, content, json_extract(promoter, '$.metadata') "
                "FROM gene_attribution JOIN genes USING (gene_id) ORDER BY 1").fetchall()
            conn.close()
            return [list(row) for row in found]
        rows = [tape.answer("attribution", lambda: attributed("python")), attributed("rust")]
        assert rows[0] == rows[1]
        new = [row for row in rows[1] if row[0] in stored]
        assert len(new) == 4 and all("[number]" in row[5] and '"seen_by":"policy"' in row[6].replace(" ", "") for row in new)


def test_the_record(tmp_path):
    with guarded(tmp_path, ALL) as (servers, asked):
        requests = [("GET", "/health", None, {}), ("GET", "/stats", None, {}), ("GET", "/stats", None, as_("ann")),
                    ("POST", "/context", QUERY, as_("bob")), ("POST", "/context/packet", BODY, as_("bob")),
                    ("POST", "/admin/refresh", None, as_("bob")), ("GET", "/genes/not-there", None, as_("bob")),
                    ("GET", "/nowhere", None, as_("bob")), ("POST", "/ingest", {"content": ""}, as_("bob"))]
        time.sleep(0.3)
        for rules in (asked[0].live, asked[1]):
            rules.asked.clear()  # the first questions were whether the server is there
        for method, path, body, headers in requests:
            for ask in servers:
                ask(method, path, body, headers={**headers, "X-Request-Id": "r-1"})
        time.sleep(0.3)
        python, rust = ([event for told in rules.told("audit") for event in told["events"]] for rules in asked)
        # Python also records who only looks whether the server is there.
        assert python.pop(0)["path"] == "/health"
        assert len(rust) == len(python) == len(requests) - 1
        shown = ("action", "outcome", "method", "path", "status_code", "subject", "org_id", "party_id", "agent_id",
                 "auth_method", "request_id", "client_ip")
        for ours, theirs in zip(rust, python):
            assert {k: ours[k] for k in shown} == {k: theirs[k] for k in shown}
            assert set(theirs["resource_ids"]) <= set(ours["resource_ids"])
        assert rust[2]["resource_ids"] and len({event["event_id"] for event in rust}) == len(rust)
        text = json.dumps(rust)
        assert QUERY["query"] not in text and BODY["query"] not in text


# -- When a plugin does not do what it should, only the Rust server is asked ---

EVERYTHING = [
    ("POST", "/context", QUERY), ("POST", "/context/packet", QUERY), ("POST", "/context/refresh-plan", QUERY),
    ("GET", "/context/expand?gene_id=x", None), ("POST", "/fingerprint", QUERY), ("GET", "/genes/x", None),
    ("GET", "/documents/x", None), ("GET", "/debug/preview?query=x", None), ("GET", "/debug/resonance?query=x", None),
    ("GET", "/debug/neighbors?query=x", None), ("GET", "/stats", None), ("GET", "/health/history", None),
    ("GET", "/metrics/tokens", None), ("POST", "/trace/action", {"tool_name": "x"}), ("GET", "/trace/recent", None),
    ("GET", "/trace/x", None), ("POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "x"}]}),
    ("POST", "/ingest", {"content": "a text"}), ("GET", "/session/x/manifest", None), ("GET", "/sessions", None),
    ("POST", "/sessions/register", {"party_id": "abc", "handle": "abc"}), ("POST", "/sessions/x/announce", {}),
    ("POST", "/sessions/x/heartbeat", {}), ("GET", "/sessions/x/recent", None), ("POST", "/hitl/emit", {"pause_type": "x"}),
    ("GET", "/hitl/recent", None), ("GET", "/sync/status", None), ("POST", "/sync/rescan", None),
    ("GET", "/debug/pipeline/recent", None), ("GET", "/admin/config-dump", None), ("GET", "/admin/components", None),
    ("GET", "/admin/genome", None), ("POST", "/admin/reload", None), ("POST", "/admin/shutdown", None),
    ("POST", "/admin/genes/tombstone", {"source_id": "x"}), ("POST", "/admin/refresh", None),
    ("POST", "/admin/checkpoint", None), ("POST", "/admin/vacuum", None), ("POST", "/admin/compact", None),
    ("POST", "/admin/kv-backfill", None), ("POST", "/admin/swap-db", {"path": "x"}),
    ("POST", "/admin/documents/delete", {"source_id": "x"}), ("GET", "/plugins/guard/x", None), ("GET", "/nowhere", None),
    ("GET", "/admin/know/marks", None), ("POST", "/admin/know/marks", {"draw": 1}),
]


def test_this_list_has_every_route():
    source = (Path(__file__).resolve().parents[1] / "rust/cymatix-server/src/routes/mod.rs").read_text(encoding="utf-8")
    import re
    known = {re.sub(r"\{[^}]*\}", "x", path) for path in re.findall(r'\.route\(\s*"([^"]+)"', source)}
    asked = {path.split("?")[0] for _, path, _ in EVERYTHING}
    assert known - {"/health", "/plugins/x", "/plugins/x/x"} <= asked


@contextmanager
def alone(tmp_path, rules, offers=None, settings="", more=""):
    """Only the Rust server."""
    from scripts.parity.build_fixture import ENV, REPO
    from scripts.parity.client import start_rust_server
    asked, home = Rules(**rules), tmp_path / "home"
    plugin(home, "rust", asked.port, offers or [part for part in GUARDS if part in rules])
    text = (REPO / "cymatix.toml").read_text(encoding="utf-8").replace("\n[server]\n", f"\n[server]\n{settings}\n", 1)
    if more:
        assert "\n[plugins]" not in text
        text += f"\n[plugins]\n{more}\n"
    config, store = tmp_path / "cymatix.toml", tmp_path / "store.db"
    config.write_text(text, encoding="utf-8")
    shutil.copy2(REPO / "tests/parity/store-parties.db", store)
    env = {**ENV, "HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home / "local"),
           "XDG_DATA_HOME": str(home / "share"), "CYMATIX_ALLOW_UNSIGNED_PLUGINS": "1"}
    with start_rust_server(BINARY, store, config, env, log=tmp_path / "rust.log", read_only=False) as server:
        yield Asked(server), asked


@pytest.mark.parametrize("wrong", ["hang", "crash", "error", "no json", [], {}, {"allowed": "yes", "scope": 1, "principal": "ann"}])
@pytest.mark.parametrize("part", ["authenticate", "authorize", "retrieval_scope"])
def test_without_a_good_answer_nobody_passes(tmp_path, part, wrong):
    with alone(tmp_path, {**ALL, part: wrong}) as (ask, _):
        def tried(request):
            return request, ask(*request, headers=as_("root"))[::2]
        # A plugin that died is started again after a moment: that is no answer either.
        with ThreadPoolExecutor(len(EVERYTHING)) as pool:
            for request, (status, body) in pool.map(tried, EVERYTHING):
                assert status == 503 and set(body) == {"error"}, request
        assert ask("GET", "/health") == (200, {}, {"status": "ok"})


def test_nobody_passes_when_the_answer_is_no(tmp_path):
    with alone(tmp_path, {**ALL, "authorize": {"allowed": False}}) as (ask, _):
        for request in EVERYTHING:
            assert ask(*request, headers=as_("root"))[::2] == (403, {"error": "Forbidden"}), request
        assert ask("GET", "/health")[0] == 200


def test_without_a_record_nothing_happens(tmp_path):
    with alone(tmp_path, dict(ALL)) as (ask, asked):
        assert ask("GET", "/stats", headers=as_("root"))[0] == 200
        asked.rules["audit"] = "error"
        note = {"content": "Nobody may know that this was stored."}
        assert ask("POST", "/ingest", note, headers=as_("ann"))[::2] == (503, {"error": "Audit service unavailable"})
        before = len(asked.told("authorize"))
        for request in EVERYTHING:
            assert ask(*request, headers=as_("root"))[0] == 503, request
        assert len(asked.told("authorize")) == before, "refused before anything else"
        assert ask("GET", "/health")[0] == 200
        asked.rules["audit"] = {}
        deadline = time.monotonic() + 10
        while ask("GET", "/stats", headers=as_("root"))[0] != 200:
            assert time.monotonic() < deadline
            time.sleep(0.1)
        events = {event["event_id"]: event for told in asked.told("audit") for event in told["events"]}
        assert [event["path"] for event in events.values()].count("/ingest") == 1, "it was told later"


def test_the_policy_must_answer_too(tmp_path):
    for wrong in ("error", {}, {"allowed": True, "content": 7}):
        folder = tmp_path / str(len(str(wrong)))
        folder.mkdir()
        with alone(folder, {**ALL, "ingest_policy": wrong}) as (ask, _):
            assert ask("POST", "/ingest", {"content": "a text"}, headers=as_("ann"))[::2] == (403, {"error": "Ingest policy check failed"})
            assert ask("GET", "/stats", headers=as_("root"))[0] == 200


def test_pages_of_a_plugin(tmp_path):
    def page(question):
        return {"status": 201, "content_type": "application/json", "body": json.dumps(question),
                "audit": {"action": "enterprise.invite", "resource_ids": ["i-1"]}}

    with alone(tmp_path, {**ALL, "server_pages": page}, offers=[*GUARDS, "server_pages"]) as (ask, asked):
        for method in ("GET", "PUT", "PATCH", "DELETE", "POST"):
            status, _, told = ask(method, "/plugins/guard/invites/7?all=1", {"a": 1} if method != "GET" else None, headers=as_("boss"))
            assert (status, told["method"], told["path"], told["query"]) == (201, method, "/invites/7", "all=1")
            assert told["principal"]["subject"] == "boss" and "Authorization" not in json.dumps(told)
        assert asked.told("authorize")[-1]["action"] == "plugin.guard"
        assert ask("GET", "/plugins/guard", headers=as_("boss"))[2]["path"] == "/"
        assert ask("GET", "/plugins/other/x", headers=as_("boss"))[0] == 404
        assert ask("GET", "/plugins/guard/x")[0] == 401
        event = asked.told("audit")[1]["events"][0]
        assert (event["action"], event["resource_ids"]) == ("enterprise.invite", ["i-1"])


def test_erasing(tmp_path):
    with alone(tmp_path, ALL | {"authorize": {"allowed": True}}) as (ask, asked):
        owner = {}
        import sqlite3
        conn = sqlite3.connect(tmp_path / "store.db")
        owner = dict(conn.execute("SELECT gene_id, party_id FROM gene_attribution"))
        conn.close()
        path = "/admin/documents/delete"
        for body in ({}, {"dry_run": True}, {"orgid": "local"}, {"source_id": ""}, {"org_id": None}, {"before": "x"},
                     {"gene_ids": "x"}, {"gene_ids": ["x"], "dry_run": "no"}):
            assert ask("POST", path, body, headers=as_("root"))[0] == 400, body
        everything = {"before": 4e9}
        tried = {name: ask("POST", path, {**everything, "dry_run": True}, headers=as_(name))[2] for name in PEOPLE}
        assert {name: found.get("matched") for name, found in tried.items()} == {
            "ann": 10, "bob": 10, "boss": 30, "far": 0, "eve": None, "root": 40}
        assert ask("POST", path, {"org_id": "local"}, headers=as_("far"))[0] == 403
        done = ask("POST", path, everything, headers=as_("bob"))[2]
        assert set(done["gene_ids"]) == {one for one, party in owner.items() if party == "party-b"}
        assert done["deleted"] == 10 and ask("GET", "/stats", headers=as_("root"))[2]["total_genes"] == 30
        event = asked.told("audit")[-2]["events"][-1]
        assert event["action"] == "documents.delete" and len(event["resource_ids"]) == 10


def test_a_required_plugin(tmp_path):
    with alone(tmp_path, ALL, more='required = ["guard"]') as (ask, _):
        assert ask("GET", "/health")[0] == 200
    # Windows keeps the program until it has ended, which it does by itself.
    folder, deadline = data_folder(tmp_path / "home") / "plugins" / "guard", time.monotonic() + 10
    while folder.exists():
        assert time.monotonic() < deadline, "the plugin did not end with its server"
        shutil.rmtree(folder, ignore_errors=True)
        time.sleep(0.05)
    (tmp_path / "again").mkdir()
    with pytest.raises(Exception, match="required names other"):
        with alone(tmp_path / "again", ALL, more='required = ["other"]'):
            pass


def test_who_hangs_up_is_still_recorded(tmp_path):
    import socket

    def slow(question):
        time.sleep(0.6)
        return {"allowed": True}

    with alone(tmp_path, {**ALL, "ingest_policy": slow}) as (ask, asked):
        data = json.dumps({"content": "Stored by somebody who did not wait for the answer."}).encode()
        with socket.create_connection(("127.0.0.1", ask.port)) as conn:
            conn.sendall(b"POST /ingest HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer ann\r\n"
                         b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(data) + data)
            deadline = time.monotonic() + 5
            while not asked.told("ingest_policy"):
                assert time.monotonic() < deadline
                time.sleep(0.02)
        while not any(event["path"] == "/ingest" for told in asked.told("audit") for event in told["events"]):
            assert time.monotonic() < deadline
            time.sleep(0.02)


def test_signing_in_alone_makes_nobody_an_admin(tmp_path):
    """Without a plugin that authorizes, and without an admin token to ask for."""
    with alone(tmp_path, {"authenticate": by_token}) as (ask, _):
        for method, path, body in EVERYTHING:
            if path.startswith("/admin/") and path != "/admin/shutdown" or path == "/sync/rescan":
                assert ask(method, path, body, headers=as_("ann"))[0] == 401, path
                assert ask(method, path, body, headers=as_("boss"))[0] == 401, path
                assert ask(method, path, body, headers=as_("root"))[0] != 401, path
        assert ask("POST", "/ingest", {"content": "Ann may store this."}, headers=as_("ann"))[0] == 200


def test_any_web_page_and_a_sign_in_do_not_go_together(tmp_path):
    with pytest.raises(Exception, match="cors_allowed_origins"):
        with alone(tmp_path, {"authenticate": by_token}, settings='cors_allowed_origins = ["*"]'):
            pass


def test_nobody_puts_actions_into_the_session_of_another(tmp_path):
    """Also not by its full name. Python takes any that begins with the organisation."""
    with alone(tmp_path, dict(ALL)) as (ask, _):
        def acts(name, session):
            action = {"tool_name": "open", "session_id": session, "args": {}}
            status, _, body = ask("POST", "/trace/action", action, headers=as_(name))
            assert status == 200
            return body["packet_id"]
        packet = ask("POST", "/context", QUERY, headers=as_("bob"))[2][0]["packet_id"]
        assert acts("bob", "chat-1") == acts("bob", "local:bob:chat-1") == packet
        for session in ("chat-1", "local:bob:chat-1", "local:ann", "local:ann:x"):
            assert acts("ann", session) is None, session


MEMBERS = {"a": {"subject": "a", "org_id": "A-Corp", "roles": ["member"]},
           "b": {"subject": "b", "org_id": "b-corp", "roles": ["member"]},
           "eve": PEOPLE["eve"], "root": PEOPLE["root"]}


def members(question):
    given = question["headers"].get("authorization", [""])[0]
    return {"principal": MEMBERS.get(given.removeprefix("Bearer "))}


def test_organisations_share_nothing_without_scopes(tmp_path):
    """A plugin that only signs people in, and says nothing about parties."""
    with alone(tmp_path, {"authenticate": members}) as (ask, _):
        ids = {}
        for name in ("a", "b"):
            note = {"content": f"The quarterly forecast of {name}: the margin is {len(ids) + 41} percent."}
            status, _, body = ask("POST", "/ingest", note, headers=as_(name))
            assert status == 200
            ids[name] = body["gene_ids"][0]
        for name, other in (("a", "b"), ("b", "a")):
            assert ask("GET", f"/genes/{ids[name]}", headers=as_(name))[0] == 200
            for party in ("", "?party_id=org:b-corp", "?party_id=org:a-corp", "?party_id=default", "?party_id=parity-caller"):
                assert ask("GET", f"/genes/{ids[other]}{party}", headers=as_(name))[0] == 404, party
            for path in ("/context", "/context/packet", "/fingerprint"):
                found = ask("POST", path, {"query": "quarterly forecast margin", "read_only": True, "verbose": True}, headers=as_(name))
                assert found[0] == 200 and ids_in(found[2], ids.values()) <= {ids[name]}, (name, path)
        for party in ("org:b-corp", "org:new", "default", "parity-caller"):
            assert ask("POST", "/sessions/register", {"party_id": party, "handle": "mole"}, headers=as_("a"))[0] == 403, party
        assert ask("POST", "/sessions/register", {"party_id": "org:a-corp", "handle": "ada"}, headers=as_("a"))[0] == 200
        # Who belongs to none gets nothing and leaves nothing.
        assert ask("POST", "/ingest", {"content": "A text of nobody."}, headers=as_("eve"))[0] == 403
        assert ask("POST", "/fingerprint", BODY, headers=as_("eve"))[2]["count"] == 0
        # Counts and paths of the whole store are not for one organisation.
        for path in ("/stats", "/metrics/tokens", "/debug/pipeline/recent", "/sync/status"):
            assert [ask("GET", path, headers=as_(name))[0] for name in MEMBERS] == [403, 403, 403, 200], path
        assert ask("GET", "/health", headers=as_("a"))[2]["genes"] is None
        assert ask("GET", "/health", headers=as_("root"))[2]["genes"] > 0


def test_strangers_do_not_fill_the_record(tmp_path):
    with alone(tmp_path, dict(ALL)) as (ask, asked):
        for _ in range(20):
            assert ask("GET", "/health")[0] == 200
        assert ask("GET", "/nowhere/%0A%1b" + "x" * 5000)[0] == 401
        assert ask("GET", "/health", headers=as_("a-guess"))[2] == {"status": "ok"}
        assert ask("GET", "/health", headers=as_("root"))[0] == 200
        deadline = time.monotonic() + 5
        while not any(event["subject"] == "root" for told in asked.told("audit") for event in told["events"]):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        paths = [event["path"] for told in asked.told("audit") for event in told["events"]]
        assert paths.count("/health") == 2, "who brings a token is recorded, also with a wrong one"
        [long] = [path for path in paths if path.startswith("/nowhere")]
        assert len(long) <= 2000 and long.isprintable()


def test_one_record_that_is_refused_does_not_hold_up_the_others(tmp_path):
    def picky(question):
        time.sleep(0.05)
        return "error" if len(question["events"]) > 1 else {}

    with alone(tmp_path, {**ALL, "audit": picky}) as (ask, asked):
        with ThreadPoolExecutor(12) as pool:
            list(pool.map(lambda n: ask("GET", f"/genes/{n}", headers=as_("root")), range(12)))
        deadline = time.monotonic() + 15
        while ask("GET", "/stats", headers=as_("root"))[0] != 200:
            assert time.monotonic() < deadline
            time.sleep(0.1)


def test_a_trace_shows_no_more_than_a_scope_allows(tmp_path):
    with alone(tmp_path, dict(ALL), more="\n[trace]\nenabled = true\nlevel = 'full'") as (ask, _):
        owner = {}
        import sqlite3
        conn = sqlite3.connect(tmp_path / "store.db")
        owner = dict(conn.execute("SELECT gene_id, party_id FROM gene_attribution"))
        conn.close()
        packet = ask("POST", "/context", QUERY, headers=as_("bob"))[2][0]["packet_id"]

        def seen(name):
            deadline = time.monotonic() + 5
            while (found := ask("GET", f"/trace/{packet}", headers=as_(name)))[0] != 200:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            return found[2]
        whole, part = seen("root"), seen("ann")
        assert whole["query"] == QUERY["query"] and "pool" in whole and len(whole["chunks"]) > 0
        assert not {"query", "args", "pool"} & set(part)
        assert {chunk["chunk_id"] for chunk in part["chunks"]} == {
            chunk["chunk_id"] for chunk in whole["chunks"] if owner.get(chunk["chunk_id"]) == "parity-caller"}
        # What another organisation writes about the packet hides nothing.
        action = {"tool_name": "open", "packet_id": packet, "args": {}}
        assert ask("POST", "/trace/action", action, headers=as_("far"))[0] == 200
        time.sleep(0.3)
        assert seen("bob")["event"] == whole["event"]


def test_guesses_at_health_do_not_crowd_out_the_record(tmp_path):
    def slow(question):
        time.sleep(0.5)
        return {}

    with alone(tmp_path, {**ALL, "audit": slow}, settings="rate_limit_rpm = 3") as (ask, asked):
        started = time.monotonic()
        assert ask("GET", "/health", headers=as_("a-guess"))[0] == 200
        assert time.monotonic() - started > 0.4, "whoever guesses waits for the record"
        statuses = [ask("GET", "/health", headers=as_("a-guess"))[0] for _ in range(6)]
        assert statuses == [200, 200, 429, 429, 429, 429]
        time.sleep(1.2)
        events = [event for told in asked.told("audit") for event in told["events"] if event["path"] == "/health"]
        assert [event["status_code"] for event in events] == [200, 200, 200]
        asked.rules["audit"] = "error"
        ask("GET", "/stats", headers=as_("root"))
        assert ask("GET", "/health")[0] == 200
