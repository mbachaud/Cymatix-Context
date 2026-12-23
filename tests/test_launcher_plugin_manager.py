"""Launcher Plugins page: /api/plugin-manager/* routes, guard, page wiring."""
from __future__ import annotations

import json
import tomllib
from unittest.mock import MagicMock

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("jinja2")

from fastapi.testclient import TestClient  # noqa: E402

from cymatix_context.config import PluginsConfig  # noqa: E402
from cymatix_context.launcher.app import create_app  # noqa: E402
from cymatix_context.plugins.loader import LoadedPlugin  # noqa: E402
from cymatix_context.plugins.manager import PluginManager  # noqa: E402
from tests.plugin_manager_helpers import (  # noqa: E402
    BASE,
    FakeAccountServer,
    FakeStore,
    keypair,
    plugin_files,
    zip_bytes,
)

HOST = {"Host": "127.0.0.1:11438"}
ACTION = {"Host": "127.0.0.1:11438", "X-Cymatix-Action": "1"}
P = "/api/plugin-manager"


@pytest.fixture(autouse=True)
def _no_unsigned_optin(monkeypatch):
    monkeypatch.delenv("CYMATIX_ALLOW_UNSIGNED_PLUGINS", raising=False)


@pytest.fixture
def env(tmp_path):
    server = FakeAccountServer()
    key, pub = keypair()
    server.catalog = {"plugins": [
        {"name": "cymatix-pro", "title": "Cymatix Pro", "summary": "Phone access",
         "requires": "pro", "latest": {"version": "1.2.0", "minCore": "0.1"}},
    ]}
    server.bundles["cymatix-pro"] = zip_bytes(plugin_files(key, name="cymatix-pro", version="1.2.0"))
    server.bundle_versions["cymatix-pro"] = "1.2.0"
    store = FakeStore()
    plugin_root = tmp_path / "plugins"
    config_path = tmp_path / "cymatix.toml"
    config_path.write_text("[server]\nport = 11437\n", "utf-8")
    return {
        "server": server, "key": key, "pub": pub, "store": store,
        "plugin_root": plugin_root, "config_path": config_path, "tmp": tmp_path,
    }


def _manager(env, plugins=None, **cfg_kw):
    cfg = PluginsConfig(account_base=BASE, **cfg_kw)
    return PluginManager(
        list(plugins or []), cfg,
        config_path=env["config_path"], plugin_root=env["plugin_root"],
        store=env["store"], client=env["server"].client(), trusted_keys=[env["pub"]],
    )


def _client(env, plugins=None, manager=None, peer="127.0.0.1", **kw):
    store = MagicMock()
    sup = MagicMock()
    sup.cymatix_host = "127.0.0.1"
    sup.cymatix_port = 11437
    sup.is_running.return_value = False
    sup.owns_process.return_value = False
    sup.adopt.return_value = False
    collector = MagicMock()
    collector.collect.side_effect = lambda: {"cymatix": {"running": False, "host": "127.0.0.1", "port": 11437}}
    app = create_app(store=store, supervisor=sup, collector=collector, plugins=plugins,
                     plugin_manager=manager or _manager(env, plugins), **kw)
    return TestClient(app, client=(peer, 50000))


def _ep(name="pip-thing", status="loaded"):
    return LoadedPlugin(name, "0.5.0", "entry_point", False, status, None, None)


# ── guard ─────────────────────────────────────────────────────────────


def test_post_without_action_header_is_refused(env):
    c = _client(env)
    r = c.post(f"{P}/account/signin/start", headers=HOST)
    assert r.status_code == 403
    assert env["server"].requests == []


def test_non_loopback_host_is_refused_for_reads(env):
    c = _client(env)
    r = c.get(f"{P}/state", headers={"Host": "evil.example"})
    assert r.status_code == 403


@pytest.mark.parametrize("peer", ["192.168.1.50", "::ffff:192.168.1.50"])
@pytest.mark.parametrize("method,path", [
    ("GET", "state"),
    ("GET", "catalog"),
    ("POST", "account/signin/start"),
    ("POST", "account/signin/poll"),
    ("POST", "account/signin/cancel"),
    ("POST", "account/signout"),
    ("POST", "plugins/pip-thing/enable"),
    ("POST", "plugins/pip-thing/disable"),
    ("POST", "plugins/cymatix-pro/install"),
    ("POST", "plugins/cymatix-pro/update"),
    ("POST", "plugins/cymatix-pro/uninstall"),
])
def test_remote_peer_with_loopback_host_is_refused(env, peer, method, path):
    before = env["config_path"].read_text("utf-8")
    c = _client(env, plugins=[_ep()], peer=peer)
    r = c.request(method, f"{P}/{path}", headers={"Host": "localhost", "X-Cymatix-Action": "1"})
    assert r.status_code == 403
    assert r.json() == {"error": "non-loopback client"}
    assert env["server"].requests == []
    assert env["config_path"].read_text("utf-8") == before


@pytest.mark.parametrize("peer", ["::1", "::ffff:127.0.0.1"])
def test_loopback_peer_spellings_are_accepted(env, peer):
    c = _client(env, plugins=[_ep()], peer=peer)
    assert c.get(f"{P}/state", headers=HOST).status_code == 200
    assert c.post(f"{P}/plugins/pip-thing/disable", headers=ACTION).status_code == 200


def test_launcher_token_does_not_replace_the_peer_check(env):
    auth = {**ACTION, "Authorization": "Bearer s3cret"}
    remote = _client(env, peer="192.168.1.50", token="s3cret")
    assert remote.get(f"{P}/state", headers=HOST).status_code == 401
    assert remote.get(f"{P}/state", headers=auth).status_code == 403
    local = _client(env, token="s3cret")
    assert local.get(f"{P}/state", headers=HOST).status_code == 401
    assert local.get(f"{P}/state", headers=auth).status_code == 200


# ── state ─────────────────────────────────────────────────────────────


def test_state_lists_installed_plugins_like_cli(env):
    c = _client(env, plugins=[_ep()])
    body = c.get(f"{P}/state", headers=HOST).json()
    row = body["installed"][0]
    for key in ("name", "version", "source", "signed", "status", "reason"):
        assert key in row
    assert row["name"] == "pip-thing" and row["source"] == "entry_point"
    assert row["enabled"] is True and row["uninstallable"] is False
    assert body["account"]["signed_in"] is False
    assert body["restart_required"] is False
    assert body["pricing_url"] == f"{BASE}/pricing"
    assert env["server"].requests == []


def test_state_works_when_account_base_is_invalid(env):
    m = PluginManager([], PluginsConfig(account_base="http://not-local.example"),
                      config_path=env["config_path"], plugin_root=env["plugin_root"],
                      store=env["store"], client=env["server"].client(), trusted_keys=[env["pub"]])
    c = _client(env, manager=m)
    body = c.get(f"{P}/state", headers=HOST).json()
    assert body["account"]["error"]
    r = c.post(f"{P}/account/signin/start", headers=ACTION)
    assert r.status_code == 400


# ── sign-in ───────────────────────────────────────────────────────────


def test_signin_flow_through_routes(env):
    c = _client(env)
    r = c.post(f"{P}/account/signin/start", headers=ACTION)
    assert r.status_code == 200
    assert r.json()["userCode"] == "ABCD-EFGH"
    assert "poll-secret" not in r.text
    env["server"].poll_replies = [
        {"status": "approved", "token": "tok-pro", "account": {"email": "max@example.com"}},
    ]
    r = c.post(f"{P}/account/signin/poll", headers=ACTION)
    assert r.json() == {"status": "approved", "email": "max@example.com"}
    body = c.get(f"{P}/state", headers=HOST).json()
    assert body["account"]["signed_in"] is True
    assert body["account"]["email"] == "max@example.com"
    assert "tok-pro" not in json.dumps(body)
    r = c.post(f"{P}/account/signout", headers=ACTION)
    assert r.status_code == 200
    assert c.get(f"{P}/state", headers=HOST).json()["account"]["signed_in"] is False


def test_signin_without_keyring_is_503_and_core_still_works(env):
    env["store"].available = False
    c = _client(env, plugins=[_ep()])
    assert c.post(f"{P}/account/signin/start", headers=ACTION).status_code == 503
    body = c.get(f"{P}/state", headers=HOST).json()
    assert body["account"]["keyring"] is False
    assert body["installed"][0]["name"] == "pip-thing"


# ── catalog ───────────────────────────────────────────────────────────


def test_catalog_signed_out_shows_sign_in(env):
    c = _client(env)
    body = c.get(f"{P}/catalog", headers=HOST).json()
    assert body["plugins"][0]["name"] == "cymatix-pro"
    assert body["plugins"][0]["action"] == "sign_in"
    assert "authorization" not in env["server"].requests[-1].headers


def test_empty_catalog_is_not_an_error(env):
    env["server"].catalog = {"plugins": []}
    body = _client(env).get(f"{P}/catalog", headers=HOST).json()
    assert body["plugins"] == [] and body["error"] is None


def test_poll_expired_at_http_200_clears_pending(env):
    c = _client(env)
    c.post(f"{P}/account/signin/start", headers=ACTION)
    env["server"].poll_replies = [{"status": "expired"}]
    assert c.post(f"{P}/account/signin/poll", headers=ACTION).json() == {"status": "expired"}
    assert c.get(f"{P}/state", headers=HOST).json()["account"]["pending"] is None


def test_header_version_mismatch_is_refused_with_message(env):
    _sign_in(env)
    env["server"].bundle_versions["cymatix-pro"] = "9.9.9"
    c = _client(env)
    r = c.post(f"{P}/plugins/cymatix-pro/install", headers=ACTION)
    assert r.status_code == 422 and r.json()["error"] == "verify_failed"
    assert "9.9.9" in r.json()["message"]
    assert not env["plugin_root"].exists() or list(env["plugin_root"].iterdir()) == []


def test_catalog_unreachable_reports_error(env):
    env["server"].fail_network = True
    c = _client(env, plugins=[_ep()])
    r = c.get(f"{P}/catalog", headers=HOST)
    assert r.status_code == 200
    assert r.json()["plugins"] == [] and r.json()["error"]
    assert c.get(f"{P}/state", headers=HOST).status_code == 200


def test_catalog_is_cached_until_refresh(env):
    c = _client(env)
    c.get(f"{P}/catalog", headers=HOST)
    c.get(f"{P}/catalog", headers=HOST)
    assert len(env["server"].requests) == 1
    c.get(f"{P}/catalog?refresh=1", headers=HOST)
    assert len(env["server"].requests) == 2


# ── install ───────────────────────────────────────────────────────────


def _sign_in(env, token="tok-pro"):
    env["store"].set("account-token", token)
    env["store"].set("account-email", "max@example.com")


def test_install_entitled_lands_plugin_and_requires_restart(env):
    _sign_in(env)
    c = _client(env)
    r = c.post(f"{P}/plugins/cymatix-pro/install", headers=ACTION)
    assert r.status_code == 200, r.text
    assert r.json()["version"] == "1.2.0" and r.json()["restart_required"] is True
    assert (env["plugin_root"] / "cymatix-pro" / "plugin.sig").is_file()
    body = c.get(f"{P}/state", headers=HOST).json()
    assert body["restart_required"] is True
    row = next(r for r in body["installed"] if r["name"] == "cymatix-pro")
    assert row["pending"] == "install"
    view = c.get(f"{P}/catalog", headers=HOST).json()["plugins"][0]
    assert view["action"] == "installed"


def test_install_without_entitlement_switches_to_get_pro(env):
    _sign_in(env, "tok-free")
    c = _client(env)
    r = c.post(f"{P}/plugins/cymatix-pro/install", headers=ACTION)
    assert r.status_code == 403
    assert r.json()["error"] == "no_entitlement"
    assert r.json()["pricing_url"] == f"{BASE}/pricing"
    assert c.get(f"{P}/catalog", headers=HOST).json()["plugins"][0]["action"] == "get_pro"
    assert not env["plugin_root"].exists() or list(env["plugin_root"].iterdir()) == []


def test_install_with_rejected_token_signs_out(env):
    _sign_in(env, "revoked")
    c = _client(env)
    r = c.post(f"{P}/plugins/cymatix-pro/install", headers=ACTION)
    assert r.status_code == 401
    assert c.get(f"{P}/state", headers=HOST).json()["account"]["signed_in"] is False


def test_install_tampered_bundle_is_refused_and_nothing_lands(env):
    def tamper(files):
        files["src/demo_plugin_mod.py"] += b"\nEVIL = 1\n"

    env["server"].bundles["cymatix-pro"] = zip_bytes(
        plugin_files(env["key"], name="cymatix-pro", version="1.2.0", tamper=tamper))
    _sign_in(env)
    c = _client(env)
    r = c.post(f"{P}/plugins/cymatix-pro/install", headers=ACTION)
    assert r.status_code == 422
    assert r.json()["error"] == "verify_failed"
    assert not env["plugin_root"].exists() or list(env["plugin_root"].iterdir()) == []
    assert c.get(f"{P}/state", headers=HOST).json()["restart_required"] is False


def test_install_unknown_catalog_plugin_is_404(env):
    _sign_in(env)
    c = _client(env)
    assert c.post(f"{P}/plugins/nope/install", headers=ACTION).status_code == 404


def test_install_never_sets_unsigned_optin(env, monkeypatch):
    import os

    _sign_in(env)
    c = _client(env)
    c.post(f"{P}/plugins/cymatix-pro/install", headers=ACTION)
    assert "CYMATIX_ALLOW_UNSIGNED_PLUGINS" not in os.environ


# ── enable / disable ──────────────────────────────────────────────────


def test_disable_writes_toml_and_requires_restart(env):
    c = _client(env, plugins=[_ep()])
    r = c.post(f"{P}/plugins/pip-thing/disable", headers=ACTION)
    assert r.status_code == 200
    parsed = tomllib.loads(env["config_path"].read_text("utf-8"))
    assert parsed["plugins"]["disabled"] == ["pip-thing"]
    assert parsed["server"]["port"] == 11437
    body = c.get(f"{P}/state", headers=HOST).json()
    assert body["restart_required"] is True
    assert body["installed"][0]["enabled"] is False
    assert body["installed"][0]["pending"] == "disable"
    c.post(f"{P}/plugins/pip-thing/enable", headers=ACTION)
    assert tomllib.loads(env["config_path"].read_text("utf-8"))["plugins"]["disabled"] == []
    assert c.get(f"{P}/state", headers=HOST).json()["restart_required"] is False


def test_enable_a_plugin_skipped_as_disabled(env):
    env["config_path"].write_text('[plugins]\ndisabled = ["pip-thing"]\n', "utf-8")
    lp = LoadedPlugin("pip-thing", "?", "entry_point", False, "skipped", "disabled in [plugins]", None)
    m = _manager(env, [lp], disabled=["pip-thing"])
    c = _client(env, plugins=[lp], manager=m)
    assert c.get(f"{P}/state", headers=HOST).json()["installed"][0]["enabled"] is False
    c.post(f"{P}/plugins/pip-thing/enable", headers=ACTION)
    row = c.get(f"{P}/state", headers=HOST).json()["installed"][0]
    assert row["enabled"] is True and row["pending"] == "enable"


def test_enable_unknown_plugin_is_404(env):
    c = _client(env)
    assert c.post(f"{P}/plugins/ghost/disable", headers=ACTION).status_code == 404
    assert "plugins" not in tomllib.loads(env["config_path"].read_text("utf-8"))


# ── uninstall ─────────────────────────────────────────────────────────


def test_uninstall_directory_plugin(env):
    _sign_in(env)
    c = _client(env)
    c.post(f"{P}/plugins/cymatix-pro/install", headers=ACTION)
    r = c.post(f"{P}/plugins/cymatix-pro/uninstall", headers=ACTION)
    assert r.status_code == 200
    assert not (env["plugin_root"] / "cymatix-pro").exists()


def test_uninstall_loaded_directory_plugin_marks_pending(env):
    _sign_in(env)
    m0 = _manager(env)
    m0.install("cymatix-pro")
    lp = LoadedPlugin("cymatix-pro", "1.2.0", "directory", True, "loaded", None, object())
    c = _client(env, plugins=[lp], manager=_manager(env, [lp]))
    row = c.get(f"{P}/state", headers=HOST).json()["installed"][0]
    assert row["uninstallable"] is True and row["pending"] is None
    assert c.post(f"{P}/plugins/cymatix-pro/uninstall", headers=ACTION).status_code == 200
    row = c.get(f"{P}/state", headers=HOST).json()["installed"][0]
    assert row["pending"] == "uninstall"


def test_uninstall_entry_point_plugin_is_refused(env):
    c = _client(env, plugins=[_ep()])
    r = c.post(f"{P}/plugins/pip-thing/uninstall", headers=ACTION)
    assert r.status_code == 409
    assert "pip" in r.json()["message"]


# ── page ──────────────────────────────────────────────────────────────


def test_dashboard_has_plugins_tab_and_view(env):
    c = _client(env)
    html = c.get("/", headers=HOST).text
    assert 'data-tab="plugins"' in html
    assert 'id="plugins-view"' in html
    assert "/static/plugins.js" in html
