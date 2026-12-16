"""State and actions behind the launcher's Plugins page.

Plugins are discovered once, when the launcher starts. Everything this page
changes (install, update, uninstall, enable, disable) therefore applies at
the next launcher restart; the manager remembers what changed since start so
the page can say "Restart to apply".
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import httpx

import cymatix_context
from cymatix_context.config import PluginsConfig

from . import toml_edit
from .account import AccountError, AccountService, KeyringTokenStore, TokenStore, validate_account_base
from .catalog import CatalogEntry, entry_view, fetch_catalog, is_safe_plugin_name
from .install import InstallError, download_bundle, install_bundle, uninstall_plugin
from .loader import LoadedPlugin, _default_plugin_dir

log = logging.getLogger(__name__)

CATALOG_TTL_S = 600.0


class ManagerError(Exception):
    """``code`` maps to an HTTP status in the launcher routes."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class PluginManager:
    def __init__(
        self,
        plugin_list: Sequence[LoadedPlugin],
        cfg: PluginsConfig,
        *,
        config_path: Optional[Path] = None,
        plugin_root: Optional[Path] = None,
        store: Optional[TokenStore] = None,
        client: Optional[httpx.Client] = None,
        trusted_keys: Optional[Sequence[bytes]] = None,
        core_version: Optional[str] = None,
    ):
        self.plugins = list(plugin_list)
        self.cfg = cfg
        self.config_path = Path(config_path) if config_path is not None else toml_edit.config_path()
        if plugin_root is None:
            plugin_root = Path(cfg.dir) if cfg.dir else _default_plugin_dir()
        self.plugin_root: Optional[Path] = Path(plugin_root) if plugin_root is not None else None
        try:
            self.base: Optional[str] = validate_account_base(cfg.account_base)
            self.base_error: Optional[str] = None
        except ValueError as exc:
            self.base, self.base_error = None, f"[plugins] account_base: {exc}"
        self._client = client
        self.account = AccountService(self.base or "", store or KeyringTokenStore(), client=client)
        if trusted_keys is None:
            from .trusted_keys import TRUSTED_PUBLISHER_KEYS

            trusted_keys = TRUSTED_PUBLISHER_KEYS
        self.keys = list(trusted_keys)
        self.core_version = core_version or cymatix_context.__version__
        self.panel_lookup: Callable[[LoadedPlugin], List[dict]] = lambda lp: []
        self._lock = threading.Lock()
        self._no_entitlement: set = set()
        self._catalog: Optional[List[CatalogEntry]] = None
        self._catalog_at = 0.0
        self._startup_disabled = set(cfg.disabled)
        # name -> "install" | "update" | "uninstall", with the version written to disk
        self._changes: Dict[str, str] = {}
        self._new_versions: Dict[str, str] = {}

    # ── helpers ──────────────────────────────────────────────────────

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=15.0)
        return self._client

    def pricing_url(self) -> Optional[str]:
        return f"{self.base}/pricing" if self.base else None

    def _desired_disabled(self) -> set:
        try:
            return set(toml_edit.read_plugins_disabled(self.config_path))
        except ValueError:
            return set(self._startup_disabled)

    def _known(self, name: str) -> Optional[LoadedPlugin]:
        return next((lp for lp in self.plugins if lp.name == name), None)

    def _rows(self) -> List[dict]:
        desired = self._desired_disabled()
        rows: List[dict] = []
        with self._lock:
            changes = dict(self._changes)
            versions = dict(self._new_versions)
        for lp in self.plugins:
            enabled = lp.name not in desired
            pending = changes.get(lp.name)
            if pending is None and enabled != (lp.name not in self._startup_disabled):
                pending = "enable" if enabled else "disable"
            rows.append({
                "name": lp.name, "version": versions.get(lp.name, lp.version),
                "source": lp.source, "signed": lp.signed, "status": lp.status,
                "reason": lp.reason, "enabled": enabled,
                "uninstallable": lp.source == "directory" and changes.get(lp.name) != "uninstall",
                "pending": pending,
                "panels": self.panel_lookup(lp) if lp.status == "loaded" else [],
            })
        for name, change in sorted(changes.items()):
            if self._known(name) is None and change in ("install", "update"):
                rows.append({
                    "name": name, "version": versions.get(name, "?"), "source": "directory",
                    "signed": True, "status": "pending", "reason": "installed; restart to load",
                    "enabled": name not in desired, "uninstallable": True,
                    "pending": "install", "panels": [],
                })
        return rows

    # ── reads ────────────────────────────────────────────────────────

    def state(self) -> dict:
        rows = self._rows()
        account = self.account.status() if self.base else {
            "signed_in": False, "email": None, "keyring": True, "keyring_error": None, "pending": None,
        }
        account["error"] = self.base_error
        return {
            "installed": rows,
            "account": account,
            "restart_required": any(r["pending"] for r in rows),
            "plugin_dir": str(self.plugin_root) if self.plugin_root else None,
            "config_path": str(self.config_path),
            "account_base": self.base,
            "pricing_url": self.pricing_url(),
            "trusted_publishers": len(self.keys),
            "plugins_enabled": self.cfg.enabled,
        }

    def _entries(self, refresh: bool) -> List[CatalogEntry]:
        if self.base is None:
            raise ManagerError("unavailable", self.base_error or "no account service configured")
        with self._lock:
            fresh = self._catalog is not None and time.monotonic() - self._catalog_at < CATALOG_TTL_S
            if fresh and not refresh:
                return list(self._catalog or [])
        try:
            entries = fetch_catalog(self.base, self._http())
        except ValueError as exc:
            raise ManagerError("catalog_unavailable", str(exc)) from None
        with self._lock:
            self._catalog, self._catalog_at = entries, time.monotonic()
        return entries

    def catalog(self, refresh: bool = False) -> dict:
        try:
            entries = self._entries(refresh)
        except ManagerError as exc:
            return {"plugins": [], "error": str(exc)}
        installed = {r["name"]: r for r in self._rows() if r["pending"] != "uninstall"}
        signed_in = self.account.token() is not None
        with self._lock:
            no_ent = set(self._no_entitlement)
        return {
            "plugins": [
                entry_view(e, installed, signed_in=signed_in, no_entitlement=no_ent,
                           core_version=self.core_version)
                for e in entries
            ],
            "error": None,
            "pricing_url": self.pricing_url(),
        }

    # ── account ──────────────────────────────────────────────────────

    def _need_base(self) -> None:
        if self.base is None:
            raise ManagerError("unavailable", self.base_error or "no account service configured")

    def start_signin(self) -> dict:
        self._need_base()
        return self.account.start_signin()

    def poll_signin(self) -> dict:
        self._need_base()
        out = self.account.poll_signin()
        if out.get("status") == "approved":
            with self._lock:
                self._no_entitlement.clear()  # a new account may hold other entitlements
        return out

    def cancel_signin(self) -> None:
        self.account.cancel_signin()

    def sign_out(self) -> dict:
        self._need_base()
        out = self.account.sign_out()
        with self._lock:
            self._no_entitlement.clear()
        return out

    # ── enable / disable ─────────────────────────────────────────────

    def set_enabled(self, name: str, enabled: bool) -> dict:
        known = {r["name"] for r in self._rows()}
        if name not in known:
            raise ManagerError("not_found", f"No installed plugin named {name!r}.")
        current = toml_edit.read_plugins_disabled(self.config_path)
        if enabled:
            new = [n for n in current if n != name]
        else:
            new = current + ([name] if name not in current else [])
        if new != current:
            try:
                toml_edit.set_plugins_disabled(self.config_path, new)
            except (ValueError, OSError) as exc:
                raise ManagerError("config_error", f"Could not update {self.config_path}: {exc}") from None
        return {"ok": True, "enabled": enabled, "restart_required": self.state()["restart_required"]}

    # ── install / update / uninstall ─────────────────────────────────

    def install(self, name: str) -> dict:
        self._need_base()
        if self.plugin_root is None:
            raise ManagerError("unavailable", "No plugin directory: set [plugins] dir or install platformdirs.")
        if not is_safe_plugin_name(name):
            raise ManagerError("bad_name", f"Invalid plugin name {name!r}.")
        entry = next((e for e in self._entries(False) if e.name == name), None)
        if entry is None:
            entry = next((e for e in self._entries(True) if e.name == name), None)
        if entry is None:
            raise ManagerError("not_found", f"{name} is not in the plugin catalog.")
        lp = self._known(name)
        if lp is not None and lp.source == "entry_point":
            raise ManagerError("pip_installed", f"{name} is installed with pip; update it with pip.")
        token = self.account.token()
        if entry.requires is not None and token is None:
            raise ManagerError("sign_in_required", "Sign in to Cymatix to install this plugin.")
        try:
            data, version = download_bundle(self.base, name, token, client=self._http())
            result = install_bundle(data, name=name, plugin_root=self.plugin_root,
                                    keys=self.keys, expected_version=version)
        except InstallError as exc:
            if exc.code == "unauthorized":
                self.account.forget_token()
            elif exc.code == "no_entitlement":
                with self._lock:
                    self._no_entitlement.add(name)
            raise ManagerError(exc.code, str(exc)) from None
        with self._lock:
            self._no_entitlement.discard(name)
            self._changes[name] = "update" if (lp is not None or result["replaced"]) else "install"
            self._new_versions[name] = result["version"]
        return {**result, "restart_required": True}

    def uninstall(self, name: str) -> dict:
        row = next((r for r in self._rows() if r["name"] == name), None)
        if row is None:
            raise ManagerError("not_found", f"No installed plugin named {name!r}.")
        if row["source"] != "directory":
            raise ManagerError(
                "pip_installed", f"{name} was installed with pip; remove it with `pip uninstall`.")
        if self.plugin_root is None:
            raise ManagerError("unavailable", "No plugin directory is configured.")
        try:
            uninstall_plugin(name, self.plugin_root)
        except InstallError as exc:
            raise ManagerError(exc.code, str(exc)) from None
        with self._lock:
            self._new_versions.pop(name, None)
            if self._known(name) is None:
                self._changes.pop(name, None)  # installed and removed in one session
            else:
                self._changes[name] = "uninstall"
        return {"ok": True, "restart_required": self.state()["restart_required"]}


def build_default_manager(plugin_list: Sequence[LoadedPlugin]) -> PluginManager:
    """The manager the launcher uses: config from cymatix.toml, real keyring."""
    try:
        from cymatix_context.config import load_config

        cfg = load_config().plugins
    except Exception:  # noqa: BLE001 - the Plugins page must not stop the launcher
        log.warning("could not load [plugins] config; using defaults", exc_info=True)
        cfg = PluginsConfig()
    return PluginManager(plugin_list, cfg)


__all__ = ["AccountError", "ManagerError", "PluginManager", "build_default_manager"]
