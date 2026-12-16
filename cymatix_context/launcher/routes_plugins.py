"""``/api/plugin-manager/*``: the JSON surface of the dashboard's Plugins page.

Kept off ``/api/plugins/<name>/...``, which belongs to the plugins
themselves. Every route needs a loopback client address and a loopback Host
header (see ``loopback.py``), with or without a launcher token; every
state-changing route also needs ``X-Cymatix-Action: 1`` (CSRF guard), the same
header the rest of the dashboard sends on POST.
"""
from __future__ import annotations

import logging
from typing import List

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..plugins.account import AccountError, KeyringUnavailable
from ..plugins.manager import ManagerError, PluginManager
from .loopback import non_local_reason

log = logging.getLogger(__name__)

PREFIX = "/api/plugin-manager"

_STATUS = {
    "unavailable": 400, "bad_name": 400, "config_error": 400,
    "unauthorized": 401, "sign_in_required": 401,
    "no_entitlement": 403, "forbidden": 403,
    "not_found": 404, "not_installed": 404, "catalog_unavailable": 502,
    "pip_installed": 409, "in_use": 409, "unsafe_target": 409,
    "verify_failed": 422, "bad_bundle": 422, "too_large": 422,
    "network": 502, "http_error": 502, "io_error": 500,
}


def _error(exc: ManagerError, manager: PluginManager) -> JSONResponse:
    body = {"error": exc.code, "message": str(exc)}
    if exc.code == "no_entitlement":
        body["pricing_url"] = manager.pricing_url()
    return JSONResponse(body, status_code=_STATUS.get(exc.code, 400))


def install_plugin_manager_routes(app: FastAPI, manager: PluginManager, plugin_list: List) -> None:
    from ..plugins.api import Panel
    from ..plugins.loader import call_hook

    def _panel_links(lp) -> List[dict]:
        panels = call_hook(lp, "panels", default=[])
        if not isinstance(panels, list):
            return []
        return [
            {"id": f"plugin-{lp.name}-{p.id}", "title": str(p.title)}
            for p in panels if isinstance(p, Panel)
        ]

    manager.panel_lookup = _panel_links
    app.state.plugin_manager = manager

    @app.middleware("http")
    async def _plugin_manager_guard(request: Request, call_next):
        path = request.url.path
        if path != PREFIX and not path.startswith(PREFIX + "/"):
            return await call_next(request)
        reason = non_local_reason(request)
        if reason:
            return JSONResponse({"error": reason}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-cymatix-action") != "1":
            return JSONResponse({"error": "plugin manager action requires X-Cymatix-Action header"},
                                status_code=403)
        return await call_next(request)

    # Sync handlers on purpose: each may wait on the network or the disk, and
    # Starlette runs sync handlers in its threadpool, off the event loop.

    @app.get(f"{PREFIX}/state")
    def pm_state():
        return manager.state()

    @app.get(f"{PREFIX}/catalog")
    def pm_catalog(refresh: int = 0):
        return manager.catalog(refresh=bool(refresh))

    @app.post(f"{PREFIX}/account/signin/start")
    def pm_signin_start():
        try:
            return manager.start_signin()
        except ManagerError as exc:
            return _error(exc, manager)
        except KeyringUnavailable as exc:
            return JSONResponse({"error": "keyring_unavailable", "message": str(exc)}, status_code=503)
        except AccountError as exc:
            return JSONResponse({"error": "account_error", "message": str(exc)}, status_code=502)

    @app.post(f"{PREFIX}/account/signin/poll")
    def pm_signin_poll():
        try:
            return manager.poll_signin()
        except ManagerError as exc:
            return _error(exc, manager)

    @app.post(f"{PREFIX}/account/signin/cancel")
    def pm_signin_cancel():
        manager.cancel_signin()
        return {"ok": True}

    @app.post(f"{PREFIX}/account/signout")
    def pm_signout():
        try:
            return manager.sign_out()
        except ManagerError as exc:
            return _error(exc, manager)
        except AccountError as exc:
            return JSONResponse({"error": "keyring_unavailable", "message": str(exc)}, status_code=503)

    @app.post(f"{PREFIX}/plugins/{{name}}/{{action}}")
    def pm_plugin_action(name: str, action: str):
        try:
            if action == "enable":
                return manager.set_enabled(name, True)
            if action == "disable":
                return manager.set_enabled(name, False)
            if action in ("install", "update"):
                return manager.install(name)
            if action == "uninstall":
                return manager.uninstall(name)
        except ManagerError as exc:
            return _error(exc, manager)
        return JSONResponse({"error": "unknown action"}, status_code=404)
