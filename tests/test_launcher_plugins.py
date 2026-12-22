"""Launcher wiring for plugins: /api/plugins, actions, routers, panels, services."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from cymatix_context.launcher.app import create_app
from cymatix_context.plugins.api import MenuItem, Panel
from cymatix_context.plugins.loader import LoadedPlugin

LOOPBACK = {"Host": "127.0.0.1:11438"}
ACTION = {"Host": "127.0.0.1:11438", "X-Cymatix-Action": "1"}


class FakePlugin:
    name = "demo"
    version = "1.2.3"
    requires_core = ">=0"

    def __init__(self):
        self.actions = []
        self.panel_html = "<p>hello demo</p>"
        self.router = APIRouter()

        @self.router.get("/ping")
        def ping():
            return {"pong": True}

        @self.router.post("/echo")
        def echo():
            self.actions.append("echo")
            return {"echoed": True}

        @self.router.get("/boom")
        def boom():
            raise RuntimeError("secret traceback detail")

    def menu(self):
        return [MenuItem("connect", "Connect device"), MenuItem("off", "Off", enabled=False)]

    def on_action(self, action_id):
        self.actions.append(action_id)
        return {"did": action_id}

    def status(self):
        return {"level": "warn", "text": "not connected"}

    def routes(self):
        return self.router

    def panels(self):
        return [Panel("demo-panel", "Demo <b>", lambda: self.panel_html)]


def _loaded(obj=None, name="demo"):
    obj = obj or FakePlugin()
    return LoadedPlugin(name, "1.2.3", "entry_point", False, "loaded", None, obj)


@pytest.fixture
def parts():
    store = MagicMock()
    sup = MagicMock()
    sup.cymatix_host = "127.0.0.1"
    sup.cymatix_port = 11437
    sup.is_running.return_value = False
    sup.owns_process.return_value = False
    sup.adopt.return_value = False
    collector = MagicMock()
    collector.collect.side_effect = lambda: {
        "cymatix": {"running": False, "host": "127.0.0.1", "port": 11437}
    }
    return store, sup, collector


def _client(parts, plugins=None, services=None, peer="127.0.0.1", **kw):
    store, sup, collector = parts
    app = create_app(
        store=store, supervisor=sup, collector=collector,
        plugins=plugins, plugin_services=services, **kw,
    )
    return TestClient(app, client=(peer, 50000))


def test_api_plugins_lists_menu_and_status(parts):
    services = MagicMock()
    services.snapshot.return_value = [{"plugin": "demo", "service": "s", "running": True}]
    lp = _loaded()
    with _client(parts, [lp], services) as c:
        body = c.get("/api/plugins", headers=LOOPBACK).json()
    assert body["services"] == [{"plugin": "demo", "service": "s", "running": True}]
    (p,) = body["plugins"]
    assert p["name"] == "demo" and p["version"] == "1.2.3"
    assert p["source"] == "entry_point" and p["signed"] is False
    assert p["status"] == "loaded" and p["reason"] is None
    assert p["menu"] == [
        {"id": "connect", "label": "Connect device", "enabled": True},
        {"id": "off", "label": "Off", "enabled": False},
    ]
    assert p["status_info"] == {"level": "warn", "text": "not connected"}


def test_api_plugins_without_services(parts):
    with _client(parts, [_loaded()]) as c:
        assert c.get("/api/plugins", headers=LOOPBACK).json()["services"] == []


def test_action_dispatches_on_action(parts):
    obj = FakePlugin()
    with _client(parts, [_loaded(obj)]) as c:
        r = c.post("/api/plugins/demo/actions/connect", headers=ACTION)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "result": {"did": "connect"}}
    assert obj.actions == ["connect"]


def test_action_without_header_refused(parts):
    obj = FakePlugin()
    with _client(parts, [_loaded(obj)]) as c:
        r = c.post("/api/plugins/demo/actions/connect", headers=LOOPBACK)
    assert r.status_code == 403
    assert r.json() == {"error": "plugin action requires X-Cymatix-Action header"}
    assert obj.actions == []


def test_action_non_loopback_host_refused(parts):
    obj = FakePlugin()
    with _client(parts, [_loaded(obj)]) as c:
        r = c.post(
            "/api/plugins/demo/actions/connect",
            headers={"Host": "evil.example", "X-Cymatix-Action": "1"},
        )
    assert r.status_code == 403
    assert r.json() == {"error": "non-loopback host"}
    assert obj.actions == []


@pytest.mark.parametrize("host", ["localhost:1", "LOCALHOST", "[::1]:11438", "127.0.0.1"])
def test_loopback_host_spellings_accepted(parts, host):
    with _client(parts, [_loaded()]) as c:
        r = c.post(
            "/api/plugins/demo/actions/connect",
            headers={"Host": host, "X-Cymatix-Action": "1"},
        )
    assert r.status_code == 200


def test_unknown_plugin_and_action_404(parts):
    with _client(parts, [_loaded()]) as c:
        r = c.post("/api/plugins/nope/actions/connect", headers=ACTION)
        assert r.status_code == 404 and r.json() == {"error": "unknown plugin"}
        r = c.post("/api/plugins/demo/actions/nope", headers=ACTION)
        assert r.status_code == 404 and r.json() == {"error": "unknown action"}


def test_action_non_dict_result_disables_plugin(parts):
    obj = FakePlugin()
    obj.on_action = lambda action_id: "not a dict"
    lp = _loaded(obj)
    with _client(parts, [lp]) as c:
        r = c.post("/api/plugins/demo/actions/connect", headers=ACTION)
        assert r.status_code == 500 and r.json() == {"error": "plugin error"}
        assert lp.status == "disabled"
        r = c.post("/api/plugins/demo/actions/connect", headers=ACTION)
        assert r.status_code == 404 and r.json() == {"error": "unknown plugin"}


def test_action_raising_gives_500_and_disables(parts):
    obj = FakePlugin()

    def bad(action_id):
        raise RuntimeError("kaboom")

    obj.on_action = bad
    lp = _loaded(obj)
    with _client(parts, [lp]) as c:
        r = c.post("/api/plugins/demo/actions/connect", headers=ACTION)
    assert r.status_code == 500 and r.json() == {"error": "plugin error"}
    assert lp.status == "disabled"


def test_plugin_router_mounted_and_post_guarded(parts):
    obj = FakePlugin()
    with _client(parts, [_loaded(obj)]) as c:
        assert c.get("/api/plugins/demo/ping", headers=LOOPBACK).json() == {"pong": True}
        r = c.post("/api/plugins/demo/echo", headers=LOOPBACK)
        assert r.status_code == 403
        r = c.post("/api/plugins/demo/echo", headers={"Host": "evil.example", "X-Cymatix-Action": "1"})
        assert r.status_code == 403
        assert obj.actions == []
        r = c.post("/api/plugins/demo/echo", headers=ACTION)
        assert r.status_code == 200 and obj.actions == ["echo"]


def test_plugin_router_error_contained(parts):
    lp = _loaded()
    with _client(parts, [lp]) as c:
        r = c.get("/api/plugins/demo/boom", headers=LOOPBACK)
        assert r.status_code == 500
        assert r.json() == {"error": "plugin error"}
        assert "secret" not in r.text
        assert lp.status == "disabled"
        r = c.get("/api/plugins/demo/ping", headers=LOOPBACK)
        assert r.status_code == 404 and r.json() == {"error": "unknown plugin"}


def test_non_router_routes_disables_plugin(parts):
    obj = FakePlugin()
    obj.routes = lambda: {"not": "a router"}
    lp = _loaded(obj)
    with _client(parts, [lp]):
        pass
    assert lp.status == "disabled"


def test_panel_rendered_in_partial(parts):
    with _client(parts, [_loaded()]) as c:
        html = c.get("/api/state/panels", headers=LOOPBACK).text
    assert 'id="plugin-demo-demo-panel"' in html
    assert "plugin-panel" in html
    assert "<p>hello demo</p>" in html
    assert "Demo &lt;b&gt;" in html  # title escaped


def test_panel_rendered_on_dashboard(parts):
    with _client(parts, [_loaded()]) as c:
        assert 'id="plugin-demo-demo-panel"' in c.get("/", headers=LOOPBACK).text


def test_panel_render_failure_contained(parts):
    obj = FakePlugin()

    def boom():
        raise RuntimeError("render boom")

    obj.panels = lambda: [Panel("demo-panel", "Demo", boom)]
    lp = _loaded(obj)
    with _client(parts, [lp]) as c:
        r = c.get("/api/state/panels", headers=LOOPBACK)
    assert r.status_code == 200
    assert "Plugin panel unavailable" in r.text
    assert "Cymatix is stopped" in r.text  # built-in panels still render
    assert lp.status == "disabled"


def test_panel_render_non_str_is_failure(parts):
    obj = FakePlugin()
    obj.panels = lambda: [Panel("demo-panel", "Demo", lambda: 42)]
    lp = _loaded(obj)
    with _client(parts, [lp]) as c:
        r = c.get("/api/state/panels", headers=LOOPBACK)
    assert r.status_code == 200 and "Plugin panel unavailable" in r.text
    assert lp.status == "disabled"


def test_no_plugins_dashboard_unchanged(parts):
    with _client(parts, None) as c:
        base_root = c.get("/", headers=LOOPBACK).text
        base_panels = c.get("/api/state/panels", headers=LOOPBACK).text
    with _client(parts, []) as c:
        assert c.get("/", headers=LOOPBACK).text == base_root
        assert c.get("/api/state/panels", headers=LOOPBACK).text == base_panels
    assert "plugin-panel" not in base_root and "plugin-panel" not in base_panels


def test_shutdown_stops_plugin_services(parts):
    services = MagicMock()
    with _client(parts, [], services) as c:
        r = c.post("/api/shutdown")
        assert r.status_code == 200
        services.stop_all.assert_called()


def test_token_mode_still_requires_header_and_token(parts):
    obj = FakePlugin()
    with _client(parts, [_loaded(obj)], token="s3cret") as c:
        auth = {"Authorization": "Bearer s3cret"}
        r = c.post("/api/plugins/demo/actions/connect", headers={**LOOPBACK})
        assert r.status_code == 401
        r = c.post("/api/plugins/demo/actions/connect", headers={**LOOPBACK, **auth})
        assert r.status_code == 403
        r = c.post("/api/plugins/demo/actions/connect", headers={**ACTION, **auth})
        assert r.status_code == 200


def test_router_with_websocket_route_refused(parts):
    obj = FakePlugin()

    @obj.router.websocket("/ws")
    async def ws(websocket):
        await websocket.accept()
        await websocket.close()

    lp = _loaded(obj)
    with _client(parts, [lp]) as c:
        assert lp.status == "disabled"
        r = c.get("/api/plugins/demo/ping", headers=LOOPBACK)
        assert r.status_code == 404
        with pytest.raises(Exception):
            with c.websocket_connect("/api/plugins/demo/ws"):
                pass


def test_include_router_failure_contained(parts, monkeypatch):
    from fastapi import FastAPI

    bad = _loaded(FakePlugin(), name="bad")
    good_obj = FakePlugin()
    good = _loaded(good_obj, name="good")
    real = FastAPI.include_router

    def flaky(self, router, *a, prefix="", **kw):
        if prefix.endswith("/bad"):
            raise RuntimeError("include boom")
        return real(self, router, *a, prefix=prefix, **kw)

    monkeypatch.setattr(FastAPI, "include_router", flaky)
    with _client(parts, [bad, good]) as c:
        assert bad.status == "disabled"
        assert good.status == "loaded"
        assert c.get("/api/plugins/good/ping", headers=LOOPBACK).status_code == 200


BAD_HOST = {"Host": "evil.example"}


def test_api_plugins_get_non_loopback_host_refused(parts):
    with _client(parts, [_loaded()]) as c:
        r = c.get("/api/plugins", headers=BAD_HOST)
    assert r.status_code == 403
    assert r.json() == {"error": "non-loopback host"}


def test_plugin_route_get_non_loopback_host_refused(parts):
    with _client(parts, [_loaded()]) as c:
        r = c.get("/api/plugins/demo/ping", headers=BAD_HOST)
        assert r.status_code == 403
        assert r.json() == {"error": "non-loopback host"}
        assert c.get("/api/plugins/demo/ping", headers=LOOPBACK).status_code == 200


def test_panels_only_rendered_for_loopback_host(parts):
    with _client(parts, [_loaded()]) as c:
        bad = c.get("/api/state/panels", headers=BAD_HOST)
        good = c.get("/api/state/panels", headers=LOOPBACK)
        root_bad = c.get("/", headers=BAD_HOST)
    assert bad.status_code == 200 and root_bad.status_code == 200
    assert "plugin-demo-demo-panel" not in bad.text
    assert "hello demo" not in bad.text
    assert "plugin-demo-demo-panel" not in root_bad.text
    assert "plugin-demo-demo-panel" in good.text


# The Host header is the caller's claim; the peer address is not. A remote
# client of a non-loopback --host can send "Host: localhost".
REMOTE_PEERS = ["192.168.1.50", "::ffff:192.168.1.50", "fe80::1", "testclient", ""]


@pytest.mark.parametrize("peer", REMOTE_PEERS)
@pytest.mark.parametrize("method,path", [
    ("GET", "/api/plugins"),
    ("GET", "/api/plugins/demo/ping"),
    ("POST", "/api/plugins/demo/echo"),
    ("POST", "/api/plugins/demo/actions/connect"),
])
def test_remote_peer_with_loopback_host_refused(parts, peer, method, path):
    obj = FakePlugin()
    with _client(parts, [_loaded(obj)], peer=peer) as c:
        r = c.request(method, path, headers={"Host": "localhost", "X-Cymatix-Action": "1"})
    assert r.status_code == 403
    assert r.json() == {"error": "non-loopback client"}
    assert obj.actions == []


def test_panels_not_rendered_for_remote_peer(parts):
    with _client(parts, [_loaded()], peer="192.168.1.50") as c:
        for path in ("/api/state/panels", "/"):
            r = c.get(path, headers={"Host": "localhost"})
            assert r.status_code == 200  # the core dashboard still serves
            assert "plugin-demo-demo-panel" not in r.text
            assert "hello demo" not in r.text


@pytest.mark.parametrize("peer", ["127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"])
def test_loopback_peer_spellings_accepted(parts, peer):
    with _client(parts, [_loaded()], peer=peer) as c:
        assert c.get("/api/plugins", headers=LOOPBACK).status_code == 200
        assert c.post("/api/plugins/demo/echo", headers=ACTION).status_code == 200


def test_launcher_token_does_not_replace_the_peer_check(parts):
    auth = {**ACTION, "Authorization": "Bearer s3cret"}
    with _client(parts, [_loaded()], peer="192.168.1.50", token="s3cret") as c:
        assert c.get("/api/plugins", headers=LOOPBACK).status_code == 401
        assert c.get("/api/plugins", headers=auth).status_code == 403
    with _client(parts, [_loaded()], token="s3cret") as c:
        assert c.get("/api/plugins", headers=LOOPBACK).status_code == 401
        assert c.get("/api/plugins", headers=auth).status_code == 200


def test_panel_title_failure_contained(parts):
    class Bad:
        def __str__(self):
            raise RuntimeError("title boom")

    obj = FakePlugin()
    obj.panels = lambda: [Panel("demo-panel", Bad(), lambda: "x")]
    lp = _loaded(obj)
    with _client(parts, [lp]) as c:
        assert c.get("/api/state/panels", headers=LOOPBACK).status_code == 200
    assert lp.status == "disabled"
