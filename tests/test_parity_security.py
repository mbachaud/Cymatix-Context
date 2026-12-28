"""Sign-in, limits, hosts and origins: both servers give the same answers.

Needs ``CYMATIX_RS`` or a built ``cymatix``; CI runs it on all systems.
"""
from __future__ import annotations

import http.client
import json
import shutil
from contextlib import contextmanager, nullcontext
from email.message import Message
from pathlib import Path

import pytest

from scripts.parity import tape
from scripts.parity.build_fixture import ENV, REPO
from scripts.parity.client import python_ranking, shipped_settings, start_python_server, start_rust_server
from scripts.parity.write_check import _bring_up_to_date
from tests.test_rust_ingest_command import BINARY

pytestmark = pytest.mark.skipif(BINARY is None, reason="no cymatix program")

ADMIN = {"Authorization": "Bearer s3cret"}
QUERY = {"query": "how does the cache eviction policy work", "session_id": "chat-1"}
#: Headers that say something about protection. Not Vary and the allowed
#: methods: those differ between versions of Python's web library.
SHOWN = ("www-authenticate", "location", "access-control-allow-origin", "access-control-allow-credentials",
         "access-control-allow-headers", "access-control-max-age")


class Asked:
    def __init__(self, server) -> None:
        self.server, self.port = server, int(server.url.rsplit(":", 1)[1])

    def __call__(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        headers = {k: v.replace("PORT", str(self.port)) for k, v in (headers or {}).items()}
        # One piece: a server may refuse before it reads a body sent later.
        conn.putrequest(method, path, skip_host="Host" in headers, skip_accept_encoding=True)
        data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        if data:
            headers = {"Content-Type": "application/json", "Content-Length": str(len(data)), **headers}
        for name, value in headers.items():
            for line in value.split("\n"):
                conn.putheader(name, line)
        conn.endheaders(data)
        reply = conn.getresponse()
        text = reply.read().decode()
        shown = {k: reply.headers[k].replace(str(self.port), "PORT") for k in SHOWN if reply.headers[k] is not None}
        try:
            text = json.loads(text)
        except ValueError:
            pass
        conn.close()
        self.last = reply.headers
        return reply.status, shown, text


class Python:
    """What the Python server answered to the same requests in the same test."""

    def __init__(self, live=None) -> None:
        self.live, self.server = live, live and live.server

    def __call__(self, method, path, body=None, headers=None):
        def live():
            reply = self.live(method, path, body, headers)
            return [*reply, sorted((k.lower(), v.replace(str(self.live.port), "PORT")) for k, v in self.live.last.items())]
        # A header may hold what this run made up.
        status, shown, text, headers = tape.answer([method, path, repr(body) if isinstance(body, bytes) else body, headers], live)
        self.last = Message()
        for name, value in headers:
            self.last[name] = value
        return status, shown, text


@contextmanager
def both(tmp_path: Path, settings: str, engines=({}, {}), instead=None, store="store-parties.db", more=None, **env):
    """The two servers with these additions to the shipped ``[server]``, these
    lines of the shipped settings replaced, what only one of them has in its
    environment, and more settings for each of them."""
    text = python_ranking(shipped_settings())
    assert "\n[server]\n" in text
    for old, new in (instead or {}).items():
        assert text.count(f"\n{old}") == 1, old
        text = text.replace(f"\n{old}", f"\n{new}")
    config = tmp_path / "cymatix.toml"
    text = text.replace("\n[server]\n", f"\n[server]\n{settings}\n", 1)
    config.write_text(text, encoding="utf-8")
    configs = [config, config]
    if more is not None:
        configs = [tmp_path / "python.toml", tmp_path / "rust.toml"]
        for path, lines in zip(configs, more):
            path.write_text(f"{text}\n{lines}\n", encoding="utf-8")
    stores = []
    for engine in ("python", "rust"):
        copy = tmp_path / engine / "store.db"
        copy.parent.mkdir()
        shutil.copy2(REPO / "tests/parity" / store, copy)
        _bring_up_to_date(copy)
        stores.append(copy)
    env = {**ENV, **env}
    python = start_python_server(stores[0], configs[0], {**env, **engines[0]}, log=tmp_path / "python.log") if tape.IS_RECORDING else nullcontext()
    with python as a, start_rust_server(BINARY, stores[1], configs[1], {**env, **engines[1]}, log=tmp_path / "rust.log", read_only=False) as b:
        yield Python(a and Asked(a)), Asked(b)


def same(servers, *request, only_status=False, **kw):
    python, rust = (ask(*request, **kw) for ask in servers)
    if only_status:
        python, rust = python[:2], rust[:2]
    assert rust == python, request
    return rust


def test_sign_in(tmp_path):
    with both(tmp_path, 'admin_token = "s3cret"\nrequire_auth = true') as servers:
        wrong = [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "s3cret"}, {"Authorization": "bearer s3cret"}]
        for headers in wrong:
            assert same(servers, "GET", "/health", headers=headers)[2] == {"status": "ok"}
            for method, path, body in (("GET", "/stats", None), ("POST", "/context", QUERY), ("GET", "/genes/x", None),
                                       ("POST", "/ingest", {"content": "a note"}), ("POST", "/admin/refresh", None),
                                       ("GET", "/admin/config-dump", None), ("GET", "/trace/recent", None),
                                       ("POST", "/v1/chat/completions", {"messages": []}), ("GET", "/nowhere", None)):
                status, shown, _ = same(servers, method, path, body, headers=headers)
                assert (status, shown) == (401, {"www-authenticate": "Bearer"})
        assert same(servers, "POST", "/context", QUERY, headers=ADMIN, only_status=True)[0] == 200
        assert same(servers, "GET", "/nowhere", headers=ADMIN)[0] == 404
        assert servers[1]("GET", "/health", headers=ADMIN)[2]["genes"] > 0
        for ask in servers:
            ask("GET", "/stats", headers={**ADMIN, "X-Request-Id": "mine-1"})
            assert ask.last["X-Request-Id"] == "mine-1"
            ask("GET", "/stats", headers={"X-Request-Id": "not good"})
            assert len(ask.last["X-Request-Id"]) == 32


def test_whose_sessions_and_documents(tmp_path):
    """A signed-in caller's sessions carry its name; it is still this device's party."""
    with both(tmp_path, 'admin_token = "s3cret"\nrequire_auth = true') as servers:
        first = [ask("POST", "/context", QUERY, headers=ADMIN)[2][0]["delivery"]["delivered_gene_ids"] for ask in servers]
        assert first[0] == first[1] and first[0]
        shown = same(servers, "GET", "/session/chat-1/manifest", headers=ADMIN)[2]
        assert shown["session_id"] == "chat-1" and shown["count"] == len(first[0])
        assert same(servers, "GET", f"/context/expand?gene_id={first[0][0]}&session_id=chat-1&direction=sideways",
                    headers=ADMIN)[0] == 200
        note = {"content": "The lighthouse keeper at Skagen repaired the brass foghorn."}
        stored = same(servers, "POST", "/ingest", note, headers=ADMIN)[2]["gene_ids"][0]
        assert same(servers, "GET", f"/genes/{stored}", headers=ADMIN, only_status=True)[0] == 200
        # Only one's own session is forgotten, so what the other knew stays.
        clean = {**QUERY, "clean": True}
        clean.pop("session_id")
        for path in ("/context", "/context/packet", "/context/refresh-plan", "/fingerprint"):
            same(servers, "POST", path, clean, headers=ADMIN, only_status=True)
        again = [ask("POST", "/context", QUERY, headers=ADMIN)[2][0]["delivery"] for ask in servers]
        assert again[0]["delivered_gene_ids"] == again[1]["delivered_gene_ids"]


def test_a_dump_is_not_for_a_server_with_sign_in(tmp_path):
    with both(tmp_path, 'admin_token = "s3cret"\nrequire_auth = true', CYMATIX_STAGE_DUMP="1") as servers:
        for ask in servers:
            answer = ask("POST", "/context", {**QUERY, "stage_dump": True}, headers=ADMIN)[2]
            assert "stage_dump" not in answer[0]


def test_the_admin_token_alone(tmp_path):
    with both(tmp_path, 'admin_token = "s3cret"') as servers:
        assert same(servers, "GET", "/stats", only_status=True)[0] == 200
        assert same(servers, "POST", "/admin/refresh")[0] == 401
        assert same(servers, "POST", "/admin/refresh", headers=ADMIN)[0] == 200


def test_rate_limit(tmp_path):
    with both(tmp_path, "rate_limit_rpm = 3") as servers:
        assert [same(servers, "GET", "/metrics/tokens", only_status=True)[0] for _ in range(4)] == [200, 200, 200, 429]
        for ask in servers:
            status, _, body = ask("GET", "/metrics/tokens")
            assert (status, body) == (429, {"error": "Rate limit exceeded"})
            assert 50 <= int(ask.last["Retry-After"]) <= 61
        assert same(servers, "GET", "/health", only_status=True)[0] == 200
        assert servers[1]("GET", "/stats", headers={"X-Forwarded-For": "10.0.0.9"})[0] == 429


def test_rate_limit_behind_a_proxy(tmp_path):
    settings = 'rate_limit_rpm = 2\ntrust_proxy_headers = true\nadmin_token = "s3cret"\nrequire_auth = true'
    with both(tmp_path, settings) as servers:
        def ask(address, headers=None):
            return same(servers, "GET", "/metrics/tokens", only_status=True,
                        headers={"X-Forwarded-For": f"1.2.3.4, {address}", **(headers or {})})[0]
        assert [ask("10.0.0.1") for _ in range(3)] == [401, 401, 429]
        assert ask("10.0.0.1", ADMIN) == 429, "too many wrong tokens from there"
        assert [ask("10.0.0.2", ADMIN), ask("10.0.0.3", ADMIN), ask("10.0.0.4", ADMIN)] == [200, 200, 429]


def test_tokens_cannot_be_tried_on_health(tmp_path):
    """Its answer says whether a token is right, so wrong ones count there too."""
    with both(tmp_path, 'rate_limit_rpm = 3\nadmin_token = "s3cret"\nrequire_auth = true') as servers:
        wrong = {"Authorization": "Bearer guess"}
        assert [same(servers, "GET", "/health", headers=wrong)[0] for _ in range(4)] == [200, 200, 200, 429]
        assert same(servers, "GET", "/health", headers=ADMIN)[0] == 429
        assert [same(servers, "GET", "/health")[0] for _ in range(5)] == [200] * 5, "a probe is never held up"


def test_only_the_last_forwarded_address_counts(tmp_path):
    """The client can write every line but the one its proxy adds."""
    settings = "rate_limit_rpm = 2\ntrust_proxy_headers = true"
    with both(tmp_path, settings, FORWARDED_ALLOW_IPS="10.99.99.99") as servers:
        def ask(lines):
            return same(servers, "GET", "/metrics/tokens", headers={"X-Forwarded-For": lines}, only_status=True)[0]
        assert [ask(f"10.0.0.{n}\n10.1.1.1") for n in range(3)] == [200, 200, 429]
        assert ask("10.1.1.1\n10.0.0.7, 10.2.2.2") == 200
        assert [ask(f"nonsense-{n}") for n in range(3)] == [200, 200, 429], "counted as the proxy itself"


def test_body_limit(tmp_path):
    with both(tmp_path, 'max_request_bytes = 100\nadmin_token = "s3cret"\nrequire_auth = true') as servers:
        body = json.dumps(QUERY).encode()
        fits = body + b" " * (100 - len(body))
        assert same(servers, "POST", "/context", fits, headers=ADMIN, only_status=True)[0] == 200
        assert same(servers, "POST", "/context", fits + b" ", headers=ADMIN)[0] == 413
        assert same(servers, "POST", "/context", fits + b" ")[0] == 413, "before anybody is asked who they are"
        assert same(servers, "POST", "/admin/refresh", fits + b" ", headers=ADMIN)[0] == 413


def test_hosts(tmp_path):
    with both(tmp_path, 'trusted_hosts = ["127.0.0.1", "cymatix.example", "*.lan", "www.site.example"]') as servers:
        for host, wanted in (("127.0.0.1:PORT", 200), ("cymatix.example", 200), ("cymatix.example:99", 200), ("a.b.lan", 200),
                             ("lan", 400), ("localhost", 400), ("evil.example", 400), ("cymatix.example.evil", 400),
                             ("site.example", 307)):
            status = same(servers, "GET", "/metrics/tokens?a=1", headers={"Host": host}, only_status=wanted == 200)[0]
            assert status == wanted, host


def test_origins(tmp_path):
    settings = 'cors_allowed_origins = ["https://app.example"]\nadmin_token = "s3cret"\nrequire_auth = true'
    with both(tmp_path, settings) as servers:
        asks = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,x-other"}
        assert same(servers, "OPTIONS", "/context", headers={"Origin": "https://app.example", **asks})[0] == 200
        for ask in servers:
            ask("OPTIONS", "/context", headers={"Origin": "https://app.example", **asks})
            assert "Origin" in ask.last["Vary"] and "POST" in ask.last["Access-Control-Allow-Methods"]
        assert same(servers, "OPTIONS", "/context", headers={"Origin": "https://evil.example", **asks})[0] == 400
        assert same(servers, "OPTIONS", "/context", headers={
            "Origin": "https://app.example", "Access-Control-Request-Method": "BREW"})[0] == 400
        for headers, wanted in ((ADMIN, 200), ({}, 401)):
            status, shown = same(servers, "GET", "/metrics/tokens", headers={"Origin": "https://app.example", **headers},
                                 only_status=True)
            assert status == wanted and shown["access-control-allow-origin"] == "https://app.example"
        # Python lets the request through and leaves the browser to hide the answer.
        status, shown, _ = servers[1]("POST", "/ingest", {"content": "x"}, headers={"Origin": "https://evil.example", **ADMIN})
        assert status == 403 and "access-control-allow-origin" not in shown


def test_any_origin(tmp_path):
    with both(tmp_path, 'cors_allowed_origins = ["*"]') as servers:
        headers = {"Origin": "https://anywhere.example"}
        assert same(servers, "GET", "/metrics/tokens", headers=headers, only_status=True)[1] == {"access-control-allow-origin": "*"}
        assert same(servers, "OPTIONS", "/context", headers={**headers, "Access-Control-Request-Method": "POST"})[0] == 200
