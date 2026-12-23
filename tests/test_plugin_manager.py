"""Plugin manager units: Cymatix account sign-in, catalog states, verified
install (verify before unpack), update, uninstall, and the [plugins] disabled
edit of cymatix.toml."""
from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from cymatix_context.plugins import account as account_mod  # noqa: E402
from cymatix_context.plugins.account import AccountService, validate_account_base  # noqa: E402
from cymatix_context.plugins.catalog import CatalogEntry, entry_view, parse_catalog  # noqa: E402
from cymatix_context.plugins.install import (  # noqa: E402
    InstallError,
    download_bundle,
    install_bundle,
    uninstall_plugin,
)
from cymatix_context.plugins.toml_edit import read_plugins_disabled, set_plugins_disabled  # noqa: E402
from tests.plugin_manager_helpers import (  # noqa: E402
    BASE,
    FakeAccountServer,
    FakeStore,
    keypair,
    plugin_files,
    zip_bytes,
)


@pytest.fixture(autouse=True)
def _no_unsigned_optin(monkeypatch):
    monkeypatch.delenv("CYMATIX_ALLOW_UNSIGNED_PLUGINS", raising=False)


@pytest.fixture
def server():
    return FakeAccountServer()


def _service(server, store=None):
    return AccountService(BASE, store or FakeStore(), client=server.client())


# ── account base ──────────────────────────────────────────────────────


@pytest.mark.parametrize("url", [
    "https://cymatix.tech", "https://cymatix.tech/", "http://127.0.0.1:8787", "http://localhost:3000",
])
def test_account_base_accepts_https_and_local_http(url):
    assert validate_account_base(url) == url.rstrip("/")


@pytest.mark.parametrize("url", [
    "http://cymatix.tech", "ftp://cymatix.tech", "", "https://", "https://user@cymatix.tech",
    "https://cymatix.tech/path?x=1",
])
def test_account_base_refuses_others(url):
    with pytest.raises(ValueError):
        validate_account_base(url)


# ── sign-in device flow ───────────────────────────────────────────────


def test_signed_out_by_default(server):
    st = _service(server).status()
    assert st["signed_in"] is False
    assert st["email"] is None
    assert st["keyring"] is True
    assert server.requests == []  # status never calls the network


def test_signin_start_returns_code_and_url_but_not_poll_token(server):
    svc = _service(server)
    out = svc.start_signin()
    assert out["userCode"] == "ABCD-EFGH"
    assert out["verifyUrl"] == server.verify_url
    assert "pollToken" not in json.dumps(out)
    assert "poll-secret-123" not in json.dumps(out)
    body = json.loads(server.requests[0].content)
    assert body["clientName"]
    assert svc.status()["pending"]["userCode"] == "ABCD-EFGH"


def test_signin_poll_pending_then_approved_stores_token_in_keyring(server):
    store = FakeStore()
    svc = _service(server, store)
    svc.start_signin()
    server.poll_replies = [
        {"status": "pending"},
        {"status": "approved", "token": "tok-pro", "account": {"email": "max@example.com"}},
    ]
    assert svc.poll_signin()["status"] == "pending"
    out = svc.poll_signin()
    assert out == {"status": "approved", "email": "max@example.com"}
    assert store.data[("cymatix", "account-token")] == "tok-pro"
    st = svc.status()
    assert st["signed_in"] is True and st["email"] == "max@example.com"
    assert st["pending"] is None
    poll_body = json.loads(server.requests[-1].content)
    assert poll_body == {"pollToken": "poll-secret-123"}
    assert "tok-pro" not in json.dumps(st)


@pytest.mark.parametrize("status", ["expired", "denied"])
def test_signin_poll_terminal_states_clear_pending(server, status):
    store = FakeStore()
    svc = _service(server, store)
    svc.start_signin()
    server.poll_replies = [{"status": status}]
    assert svc.poll_signin()["status"] == status
    assert svc.status()["pending"] is None
    assert svc.status()["signed_in"] is False
    assert ("cymatix", "account-token") not in store.data


def test_signin_poll_without_start_is_none(server):
    assert _service(server).poll_signin() == {"status": "none"}
    assert server.requests == []


def test_signin_approved_without_token_is_an_error(server):
    svc = _service(server)
    svc.start_signin()
    server.poll_replies = [{"status": "approved"}]
    assert svc.poll_signin()["status"] == "error"
    assert svc.status()["signed_in"] is False


def test_signin_refuses_untrusted_verify_url(server):
    server.verify_url = "https://evil.example/verify"
    svc = _service(server)
    with pytest.raises(account_mod.AccountError):
        svc.start_signin()
    assert svc.status()["pending"] is None


def test_signin_network_failure_is_an_account_error(server):
    server.fail_network = True
    with pytest.raises(account_mod.AccountError):
        _service(server).start_signin()


def test_signout_calls_server_with_bearer_and_clears_keyring(server):
    store = FakeStore()
    store.set("account-token", "tok-pro")
    store.set("account-email", "max@example.com")
    out = _service(server, store).sign_out()
    assert out["ok"] is True and out["remote"] == "ok"
    req = server.requests[-1]
    assert req.url.path == "/api/app/signout"
    assert req.headers["authorization"] == "Bearer tok-pro"
    assert store.data == {}


def test_signout_clears_locally_when_server_unreachable(server):
    store = FakeStore()
    store.set("account-token", "tok-pro")
    server.fail_network = True
    out = _service(server, store).sign_out()
    assert out["ok"] is True and out["remote"] == "failed"
    assert store.data == {}


def test_no_keyring_reports_unavailable_and_refuses_signin(server):
    svc = _service(server, FakeStore(available=False))
    st = svc.status()
    assert st["keyring"] is False and st["signed_in"] is False
    with pytest.raises(account_mod.KeyringUnavailable):
        svc.start_signin()
    assert server.requests == []


def test_keyring_store_uses_cymatix_service_and_account_token_key(monkeypatch):
    calls = []

    class FakeBackend:
        priority = 5

        def get_password(self, service, key):
            calls.append(("get", service, key))
            return None

    class FakeKeyring:
        class errors:  # noqa: N801 - mimics the module
            class KeyringError(Exception):
                pass

            class NoKeyringError(Exception):
                pass

            class PasswordDeleteError(Exception):
                pass

        @staticmethod
        def get_keyring():
            return FakeBackend()

        @staticmethod
        def get_password(service, key):
            calls.append(("get", service, key))
            return "t"

        @staticmethod
        def set_password(service, key, value):
            calls.append(("set", service, key))

        @staticmethod
        def delete_password(service, key):
            calls.append(("delete", service, key))

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring)
    monkeypatch.setitem(sys.modules, "keyring.errors", FakeKeyring.errors)
    store = account_mod.KeyringTokenStore()
    store.set(account_mod.TOKEN_KEY, "secret")
    assert store.get(account_mod.TOKEN_KEY) == "t"
    store.delete(account_mod.TOKEN_KEY)
    assert ("set", "cymatix", "account-token") in calls
    assert ("get", "cymatix", "account-token") in calls
    assert ("delete", "cymatix", "account-token") in calls


def test_missing_keyring_package_is_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)
    store = account_mod.KeyringTokenStore()
    with pytest.raises(account_mod.KeyringUnavailable):
        store.get(account_mod.TOKEN_KEY)


# ── catalog states ────────────────────────────────────────────────────

PRO = CatalogEntry("cymatix-pro", "Cymatix Pro", "Phone access", "pro", "1.2.0", "0.1")
FREE = CatalogEntry("free-thing", "Free", "A free add-on", None, "0.3.0", "0.1")


def test_parse_catalog_validates_entries():
    data = {"plugins": [
        {"name": "cymatix-pro", "title": "Cymatix Pro", "summary": "s", "requires": "pro",
         "latest": {"version": "1.2.0", "minCore": "0.14"}},
        {"name": "../evil", "title": "x", "summary": "", "requires": None,
         "latest": {"version": "1", "minCore": "0"}},
        {"name": "no-latest", "title": "x", "summary": ""},
        "junk",
    ]}
    entries = parse_catalog(data)
    assert [e.name for e in entries] == ["cymatix-pro"]
    assert entries[0].requires == "pro" and entries[0].version == "1.2.0"


def test_parse_catalog_refuses_non_object():
    with pytest.raises(ValueError):
        parse_catalog(["x"])


def _view(entry, *, installed=None, signed_in=False, no_ent=(), core="0.14.0"):
    return entry_view(entry, installed or {}, signed_in=signed_in,
                      no_entitlement=set(no_ent), core_version=core)


def test_pro_signed_out_needs_sign_in():
    assert _view(PRO)["action"] == "sign_in"


def test_pro_signed_in_can_install():
    assert _view(PRO, signed_in=True)["action"] == "install"


def test_pro_signed_in_without_entitlement_gets_pro():
    assert _view(PRO, signed_in=True, no_ent={"cymatix-pro"})["action"] == "get_pro"


def test_free_plugin_installs_signed_out():
    assert _view(FREE)["action"] == "install"


def test_installed_older_directory_plugin_offers_update():
    row = {"name": "cymatix-pro", "version": "1.0.0", "source": "directory"}
    v = _view(PRO, installed={"cymatix-pro": row}, signed_in=True)
    assert v["action"] == "update" and v["installed_version"] == "1.0.0"


def test_installed_current_directory_plugin_is_installed():
    row = {"name": "cymatix-pro", "version": "1.2.0", "source": "directory"}
    assert _view(PRO, installed={"cymatix-pro": row}, signed_in=True)["action"] == "installed"


def test_entry_point_plugin_is_installed_with_pip():
    row = {"name": "cymatix-pro", "version": "1.0.0", "source": "entry_point"}
    assert _view(PRO, installed={"cymatix-pro": row}, signed_in=True)["action"] == "installed_pip"


def test_core_too_old_blocks_install():
    entry = CatalogEntry("x-new", "X", "", None, "1.0.0", "99.0")
    assert _view(entry)["action"] == "needs_core"


# ── install: verify before unpack ─────────────────────────────────────


@pytest.fixture
def keys():
    return keypair()


def test_install_good_bundle_lands_in_plugin_dir(tmp_path, keys):
    key, pub = keys
    root = tmp_path / "plugins"
    out = install_bundle(zip_bytes(plugin_files(key)), name="demo-plugin",
                         plugin_root=root, keys=[pub])
    assert out == {"name": "demo-plugin", "version": "1.0.0", "replaced": False}
    assert (root / "demo-plugin" / "plugin.json").is_file()
    assert (root / "demo-plugin" / "plugin.sig").is_file()
    assert (root / "demo-plugin" / "src" / "demo_plugin_mod.py").is_file()
    # nothing but the plugin itself is left in the plugin dir
    assert [p.name for p in root.iterdir()] == ["demo-plugin"]


def test_install_accepts_single_top_folder_layout(tmp_path, keys):
    key, pub = keys
    root = tmp_path / "plugins"
    install_bundle(zip_bytes(plugin_files(key), prefix="demo-plugin/"), name="demo-plugin",
                   plugin_root=root, keys=[pub])
    assert (root / "demo-plugin" / "plugin.json").is_file()


def test_installed_bundle_is_accepted_by_the_loader(tmp_path, keys):
    from cymatix_context.config import PluginsConfig
    from cymatix_context.plugins.loader import discover_plugins

    key, pub = keys
    root = tmp_path / "plugins"
    module = "pm_loader_check_mod"
    install_bundle(zip_bytes(plugin_files(key, module=module)), name="demo-plugin",
                   plugin_root=root, keys=[pub])
    try:
        found = discover_plugins(PluginsConfig(), entry_points=[], plugin_dir=root, trusted_keys=[pub])
        assert [(p.name, p.status, p.signed) for p in found] == [("demo-plugin", "loaded", True)]
    finally:
        sys.modules.pop(module, None)
        src = str(root / "demo-plugin" / "src")
        if src in sys.path:
            sys.path.remove(src)


def _tamper_src(files):
    files["src/demo_plugin_mod.py"] = files["src/demo_plugin_mod.py"] + b"\nEVIL = 1\n"


def _extra_file(files):
    files["src/extra.py"] = b"print('unlisted')"


def _bad_sig(files):
    files["plugin.sig"] = b"\x00" * 64


@pytest.mark.parametrize("tamper,reason", [
    (_tamper_src, "hash mismatch"),
    (_extra_file, "unlisted file"),
    (_bad_sig, "signature"),
])
def test_tampered_bundle_is_refused_and_nothing_lands(tmp_path, keys, tamper, reason):
    key, pub = keys
    root = tmp_path / "plugins"
    with pytest.raises(InstallError) as exc:
        install_bundle(zip_bytes(plugin_files(key, tamper=tamper)), name="demo-plugin",
                       plugin_root=root, keys=[pub])
    assert exc.value.code == "verify_failed"
    assert reason in str(exc.value)
    assert not root.exists() or list(root.iterdir()) == []
    _assert_no_staging_left(tmp_path)


def _assert_no_staging_left(tmp_path):
    leftovers = [p for p in tmp_path.rglob("*") if "staging" in p.name]
    assert all(not any(p.iterdir()) for p in leftovers if p.is_dir()), leftovers


def test_unsigned_bundle_is_refused_even_with_optin_env(tmp_path, keys, monkeypatch):
    monkeypatch.setenv("CYMATIX_ALLOW_UNSIGNED_PLUGINS", "1")
    key, pub = keys
    root = tmp_path / "plugins"
    with pytest.raises(InstallError) as exc:
        install_bundle(zip_bytes(plugin_files(key, sign=False)), name="demo-plugin",
                       plugin_root=root, keys=[pub])
    assert "unsigned" in str(exc.value)
    assert not root.exists() or list(root.iterdir()) == []


def test_bundle_signed_by_untrusted_key_is_refused(tmp_path, keys):
    key, _pub = keys
    _other, other_pub = keypair()
    with pytest.raises(InstallError):
        install_bundle(zip_bytes(plugin_files(key)), name="demo-plugin",
                       plugin_root=tmp_path / "plugins", keys=[other_pub])


def test_no_trusted_keys_refuses_everything(tmp_path, keys):
    key, _pub = keys
    with pytest.raises(InstallError):
        install_bundle(zip_bytes(plugin_files(key)), name="demo-plugin",
                       plugin_root=tmp_path / "plugins", keys=[])


def test_manifest_name_must_match_requested_name(tmp_path, keys):
    key, pub = keys
    with pytest.raises(InstallError) as exc:
        install_bundle(zip_bytes(plugin_files(key, name="other-name")), name="demo-plugin",
                       plugin_root=tmp_path / "plugins", keys=[pub])
    assert "name" in str(exc.value)


def test_manifest_version_must_match_header(tmp_path, keys):
    key, pub = keys
    with pytest.raises(InstallError):
        install_bundle(zip_bytes(plugin_files(key)), name="demo-plugin",
                       plugin_root=tmp_path / "plugins", keys=[pub], expected_version="9.9.9")


# (A backslash name is rewritten to "/" by zipfile on Windows, so it is not listed.)
@pytest.mark.parametrize("evil", ["../evil.py", "/abs.py", "src/../../x.py", "C:/x.py"])
def test_zip_path_traversal_is_refused(tmp_path, keys, evil):
    key, pub = keys
    files = plugin_files(key)
    files[evil] = b"x"
    with pytest.raises(InstallError) as exc:
        install_bundle(zip_bytes(files), name="demo-plugin", plugin_root=tmp_path / "plugins", keys=[pub])
    assert exc.value.code == "bad_bundle"
    assert not (tmp_path / "evil.py").exists()
    assert not (tmp_path / "x.py").exists()


def test_zip_symlink_is_refused(tmp_path, keys):
    key, pub = keys
    data = zip_bytes(plugin_files(key), symlinks={"src/link.py": "/etc/passwd"})
    with pytest.raises(InstallError) as exc:
        install_bundle(data, name="demo-plugin", plugin_root=tmp_path / "plugins", keys=[pub])
    assert exc.value.code == "bad_bundle"


def test_unexpected_top_level_entry_is_refused(tmp_path, keys):
    key, pub = keys
    files = plugin_files(key)
    files["setup.py"] = b"x"
    with pytest.raises(InstallError):
        install_bundle(zip_bytes(files), name="demo-plugin", plugin_root=tmp_path / "plugins", keys=[pub])


def test_not_a_zip_is_refused(tmp_path, keys):
    _key, pub = keys
    with pytest.raises(InstallError) as exc:
        install_bundle(b"not a zip", name="demo-plugin", plugin_root=tmp_path / "plugins", keys=[pub])
    assert exc.value.code == "bad_bundle"


def test_oversized_bundle_is_refused(tmp_path, keys, monkeypatch):
    key, pub = keys
    from cymatix_context.plugins import install as install_mod

    monkeypatch.setattr(install_mod, "MAX_UNPACKED_BYTES", 100)
    with pytest.raises(InstallError) as exc:
        install_bundle(zip_bytes(plugin_files(key)), name="demo-plugin",
                       plugin_root=tmp_path / "plugins", keys=[pub])
    assert exc.value.code == "bad_bundle"


@pytest.mark.parametrize("name", ["../x", "", "a/b", "CON", ".hidden"])
def test_unsafe_plugin_names_are_refused(tmp_path, keys, name):
    key, pub = keys
    with pytest.raises(InstallError):
        install_bundle(zip_bytes(plugin_files(key)), name=name, plugin_root=tmp_path / "plugins", keys=[pub])


def test_update_replaces_old_version(tmp_path, keys):
    key, pub = keys
    root = tmp_path / "plugins"
    install_bundle(zip_bytes(plugin_files(key, version="1.0.0")), name="demo-plugin",
                   plugin_root=root, keys=[pub])
    out = install_bundle(zip_bytes(plugin_files(key, version="1.1.0")), name="demo-plugin",
                         plugin_root=root, keys=[pub])
    assert out["replaced"] is True and out["version"] == "1.1.0"
    assert json.loads((root / "demo-plugin" / "plugin.json").read_bytes())["version"] == "1.1.0"
    assert [p.name for p in root.iterdir()] == ["demo-plugin"]


def test_failed_update_keeps_old_version(tmp_path, keys):
    key, pub = keys
    root = tmp_path / "plugins"
    install_bundle(zip_bytes(plugin_files(key, version="1.0.0")), name="demo-plugin",
                   plugin_root=root, keys=[pub])
    with pytest.raises(InstallError):
        install_bundle(zip_bytes(plugin_files(key, version="1.1.0", tamper=_tamper_src)),
                       name="demo-plugin", plugin_root=root, keys=[pub])
    assert json.loads((root / "demo-plugin" / "plugin.json").read_bytes())["version"] == "1.0.0"


# ── download ──────────────────────────────────────────────────────────


def test_download_sends_bearer_and_returns_bytes_and_version(server):
    server.bundles["cymatix-pro"] = b"PK-zip-bytes"
    server.bundle_versions["cymatix-pro"] = "1.2.0"
    data, version = download_bundle(BASE, "cymatix-pro", "tok-pro", client=server.client())
    assert data == b"PK-zip-bytes" and version == "1.2.0"
    assert server.requests[-1].headers["authorization"] == "Bearer tok-pro"


@pytest.mark.parametrize("token,code", [
    ("tok-free", "no_entitlement"), ("bad", "unauthorized"), (None, "unauthorized"),
])
def test_download_errors(server, token, code):
    server.bundles["cymatix-pro"] = b"x"
    with pytest.raises(InstallError) as exc:
        download_bundle(BASE, "cymatix-pro", token, client=server.client())
    assert exc.value.code == code


def test_download_size_cap(server, monkeypatch):
    from cymatix_context.plugins import install as install_mod

    monkeypatch.setattr(install_mod, "MAX_BUNDLE_BYTES", 4)
    server.bundles["cymatix-pro"] = b"0123456789"
    with pytest.raises(InstallError) as exc:
        download_bundle(BASE, "cymatix-pro", "tok-pro", client=server.client())
    assert exc.value.code == "too_large"


# ── uninstall ─────────────────────────────────────────────────────────


def test_uninstall_removes_directory_plugin(tmp_path, keys):
    key, pub = keys
    root = tmp_path / "plugins"
    install_bundle(zip_bytes(plugin_files(key)), name="demo-plugin", plugin_root=root, keys=[pub])
    uninstall_plugin("demo-plugin", root)
    assert list(root.iterdir()) == []


def test_uninstall_missing_plugin_is_an_error(tmp_path):
    with pytest.raises(InstallError) as exc:
        uninstall_plugin("demo-plugin", tmp_path / "plugins")
    assert exc.value.code == "not_installed"


@pytest.mark.parametrize("name", ["..", "../plugins", "a/b", ""])
def test_uninstall_refuses_unsafe_names(tmp_path, name):
    (tmp_path / "plugins").mkdir()
    with pytest.raises(InstallError):
        uninstall_plugin(name, tmp_path / "plugins")
    assert (tmp_path / "plugins").is_dir()


# ── [plugins] disabled in cymatix.toml ────────────────────────────────


def test_set_disabled_creates_file(tmp_path):
    cfg = tmp_path / "cymatix.toml"
    set_plugins_disabled(cfg, ["cymatix-pro"])
    assert tomllib.loads(cfg.read_text("utf-8"))["plugins"]["disabled"] == ["cymatix-pro"]
    assert read_plugins_disabled(cfg) == ["cymatix-pro"]


def test_set_disabled_keeps_other_content_and_comments(tmp_path):
    cfg = tmp_path / "cymatix.toml"
    original = (
        "# my settings\n"
        "[server]\nport = 11437  # keep\n\n"
        "[plugins]\n"
        "enabled = true\n"
        "disabled = [\n  \"a\",\n  \"b\",  # trailing comment\n]\n"
        "dir = \"\"\n\n"
        "[budget]\nexpression_tokens = 7000\n"
    )
    cfg.write_text(original, "utf-8")
    set_plugins_disabled(cfg, ["b", "cymatix-pro"])
    text = cfg.read_text("utf-8")
    parsed = tomllib.loads(text)
    assert parsed["plugins"]["disabled"] == ["b", "cymatix-pro"]
    assert parsed["server"]["port"] == 11437
    assert parsed["budget"]["expression_tokens"] == 7000
    assert parsed["plugins"]["enabled"] is True and parsed["plugins"]["dir"] == ""
    assert "# my settings" in text and "# keep" in text


def test_set_disabled_adds_key_to_existing_section(tmp_path):
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text("[plugins]\nenabled = true\n\n[server]\nport = 1\n", "utf-8")
    set_plugins_disabled(cfg, ["x"])
    parsed = tomllib.loads(cfg.read_text("utf-8"))
    assert parsed["plugins"] == {"enabled": True, "disabled": ["x"]}
    assert parsed["server"]["port"] == 1


def test_set_disabled_appends_section(tmp_path):
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text("[server]\nport = 1\n", "utf-8")
    set_plugins_disabled(cfg, [])
    parsed = tomllib.loads(cfg.read_text("utf-8"))
    assert parsed["plugins"]["disabled"] == [] and parsed["server"]["port"] == 1


def test_set_disabled_refuses_when_file_is_not_valid_toml(tmp_path):
    cfg = tmp_path / "cymatix.toml"
    cfg.write_text("[server\nport = ", "utf-8")
    with pytest.raises(ValueError):
        set_plugins_disabled(cfg, ["x"])
    assert cfg.read_text("utf-8") == "[server\nport = "


def test_set_disabled_refuses_inline_table_form(tmp_path):
    cfg = tmp_path / "cymatix.toml"
    original = 'plugins = { disabled = ["a"] }\n'
    cfg.write_text(original, "utf-8")
    with pytest.raises(ValueError):
        set_plugins_disabled(cfg, ["x"])
    assert cfg.read_text("utf-8") == original


def test_config_reads_account_base():
    from cymatix_context.config import PluginsConfig

    assert PluginsConfig().account_base == "https://cymatix.tech"


def test_config_parses_account_base(tmp_path):
    from cymatix_context.config import load_config

    cfg = tmp_path / "cymatix.toml"
    cfg.write_text('[plugins]\naccount_base = "http://127.0.0.1:8787"\n', "utf-8")
    assert load_config(str(cfg)).plugins.account_base == "http://127.0.0.1:8787"
