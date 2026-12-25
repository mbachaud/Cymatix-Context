"""
Launcher FastAPI app + CLI entry point.

Run via the ``cymatix-launcher`` console script. See ``docs/LAUNCHER.md``.
"""

from __future__ import annotations

import argparse
import atexit

from ..cli.cmd_mcp import supported_hosts
from ..cli.dispatcher import invoked_prog
import hmac
import json
import logging
import socket
import os
import re
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ..config import GenomeConfig, LaneConfig, ServerConfig
from ..plugins.loader import get_plugins
from ..plugins.services import PluginServiceSupervisor
from ..lanes import BENCH_LANE, PRIMARY_LANE, LaneConfigError
from .collector import StateCollector
from .loopback import is_loopback_host_header
from .lane_supervisors import LaneRuntime, build_lane_runtimes, ensure_snapshot
from .snapshot import SnapshotError
from .state import StateStore
from .supervisor import (
    AlreadyRunning,
    CymatixSupervisor,
    NotRunning,
    ShutdownTimeout,
    SupervisorError,
    stop_on_quit,
)
from .update_check import UpdateChecker
from .headroom_supervisor import (
    HeadroomSupervisor,
    HeadroomNotInstalled,
    is_headroom_installed,
)
from .observability_paths import (
    ALL_CONFIG_FILES,
    ALL_SERVICES,
    binary_path,
    configs_dir,
)

log = logging.getLogger("cymatix.launcher.app")

# Desktop sidecar handshake (see create_app / --headless).
READY_PREFIX = "CYMATIX_LAUNCHER_READY"
TOKEN_COOKIE = "cymatix_launcher_token"
TOKEN_ENV = "CYMATIX_LAUNCHER_TOKEN"

DEFAULT_GRAFANA_URL = "http://127.0.0.1:3000/d/cymatix-overview/cymatix-overview"
DEFAULT_PROMETHEUS_URL = "http://127.0.0.1:9090/graph"

if TYPE_CHECKING:
    from ..bench.runner import BenchRunner
    from ..plugins.loader import LoadedPlugin
    from ..plugins.manager import PluginManager
    from .observability_control import ObservabilityControl
    from .observability_supervisor import ObservabilitySupervisor

LAUNCHER_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = LAUNCHER_DIR / "templates"
STATIC_DIR = LAUNCHER_DIR / "static"


def _get_templates():
    """Lazy-import Jinja2 so the module loads without the [launcher] extra."""
    try:
        from jinja2 import Environment, FileSystemLoader, select_autoescape
    except ImportError as e:
        raise SupervisorError(
            "jinja2 is required. Install with: pip install cymatix-context[launcher]"
        ) from e
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    return env


def create_app(
    store: StateStore,
    supervisor: CymatixSupervisor,
    collector: StateCollector,
    observability: Optional["ObservabilitySupervisor"] = None,
    observability_install_pending: bool = False,
    observability_control: Optional["ObservabilityControl"] = None,
    grafana_url: str = DEFAULT_GRAFANA_URL,
    prometheus_url: str = DEFAULT_PROMETHEUS_URL,
    bench_supervisor: Optional[CymatixSupervisor] = None,
    bench_genome_path: str = "",
    needs_db_selection: bool = False,
    lanes: Optional[List[LaneRuntime]] = None,
    primary_lane: Optional[LaneConfig] = None,
    token: Optional[str] = None,
    ready_info: Optional[dict] = None,
    plugins: Optional[List["LoadedPlugin"]] = None,
    plugin_services: Optional["PluginServiceSupervisor"] = None,
    bench_runner: Optional["BenchRunner"] = None,
    plugin_manager: Optional["PluginManager"] = None,
    local_only: bool = False,
) -> FastAPI:
    """Build the launcher FastAPI app.

    ``supervisor`` runs the primary lane (``primary_lane``); ``lanes`` are
    the other lanes (bench, staging, ...). ``bench_supervisor`` /
    ``bench_genome_path`` are the pre-lanes spelling of a bench lane.

    Desktop sidecar mode: ``token`` makes every route demand
    ``Authorization: Bearer <token>`` or the ``cymatix_launcher_token``
    cookie; ``ready_info`` is printed once, when the app starts serving, as
    the stdout line ``CYMATIX_LAUNCHER_READY {json}`` that the desktop app
    waits for.

    ``local_only``: the dashboard listens on a loopback address, so a request
    that names another host comes from a page whose name was made to lead here
    (DNS rebinding) and is refused.
    """
    templates = _get_templates()

    lane_runtimes = list(lanes or [])
    if bench_supervisor is not None and not any(
        rt.config.name == BENCH_LANE for rt in lane_runtimes
    ):
        lane_runtimes.append(LaneRuntime(
            config=LaneConfig(
                name=BENCH_LANE, port=bench_supervisor.cymatix_port,
                genome_path=bench_genome_path, role=BENCH_LANE,
            ),
            supervisor=bench_supervisor,
        ))
    lanes_by_name = {rt.config.name: rt for rt in lane_runtimes}
    if primary_lane is None:
        _port = getattr(supervisor, "cymatix_port", None)
        primary_lane = LaneConfig(
            name=PRIMARY_LANE,
            port=_port if isinstance(_port, int) else ServerConfig().port,
            genome_path=GenomeConfig().path,
            role=PRIMARY_LANE,
        )

    def _lane_view(lane: LaneConfig, sup: CymatixSupervisor, primary: bool) -> dict:
        try:
            running = sup.is_running() is True
        except Exception:
            log.warning("Lane %s liveness check failed", lane.name, exc_info=True)
            running = False
        # No URLs here: this view is embedded in /api/state, which must stay
        # URL-free (host-status leak ratchet). /api/lanes adds mcp_url.
        return {
            "name": lane.name,
            "role": lane.role,
            "port": lane.port,
            "genome": lane.genome_path,
            "running": running,
            "primary": primary,
            "autostart": lane.autostart,
            "genome_source": lane.genome_source,
        }

    def _lane_views() -> List[dict]:
        return [_lane_view(primary_lane, supervisor, True)] + [
            _lane_view(rt.config, rt.supervisor, False) for rt in lane_runtimes
        ]

    from ..bench.runner import BenchConfigError, BenchRunner, LaneTarget
    from .routes_bench import install_bench_routes

    def _resolve_bench_lane(lane_name: Optional[str]) -> LaneTarget:
        if lane_name and lane_name != primary_lane.name:
            rt = lanes_by_name.get(lane_name)
            if rt is None:
                raise BenchConfigError(f"Unknown lane: {lane_name!r}")
            lane_cfg, lane_sup = rt.config, rt.supervisor
        elif lane_name is None and BENCH_LANE in lanes_by_name:
            rt = lanes_by_name[BENCH_LANE]
            try:
                bench_up = rt.supervisor.is_running() is True
            except Exception:
                bench_up = False
            if bench_up:
                lane_cfg, lane_sup = rt.config, rt.supervisor
            else:
                lane_cfg, lane_sup = primary_lane, supervisor
        else:
            lane_cfg, lane_sup = primary_lane, supervisor

        host = getattr(lane_sup, "cymatix_host", None)
        if not isinstance(host, str) or not host or host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        admin_tok = getattr(lane_sup, "admin_token", "") or ""
        return LaneTarget(
            name=lane_cfg.name,
            base_url=f"http://{host}:{lane_cfg.port}",
            admin_token=admin_tok if isinstance(admin_tok, str) else "",
            genome_path=lane_cfg.genome_path or "",
        )

    active_bench_runner = bench_runner or BenchRunner(lane_resolver=_resolve_bench_lane)

    # --grafana-url / --prometheus-url default to None outside tray mode;
    # normalize so the Monitoring links always have a destination.
    grafana_url = grafana_url or DEFAULT_GRAFANA_URL
    prometheus_url = prometheus_url or DEFAULT_PROMETHEUS_URL

    # Known provisioned dashboards (deploy/otel/grafana/dashboards/*.json).
    # uid -> human title; rendered as direct links on the Monitoring tab.
    _grafana_base = grafana_url.split("/d/")[0].rstrip("/")
    _telem_dashboards = [
        ("cymatix-overview", "Overview"),
        ("cymatix-a27094-pipeline-observatory", "Pipeline Observatory"),
        ("cymatix-retrieval-hitl", "Retrieval + HITL"),
        ("cymatix-agent-usage", "Agent Usage"),
        ("cymatix-genai", "GenAI (gen_ai.*)"),
        ("cymatix-internals", "Internals & Research"),
    ]

    def _observability_state() -> Optional[dict]:
        """Launcher-side observability snapshot injected into the page
        state — service health from the supervisor plus the telemetry
        links the Monitoring tab renders. None when the operator opted
        out via CYMATIX_OBSERVABILITY=0 (panel hidden entirely)."""
        control = observability_control.snapshot() if observability_control else None
        if control is not None and control["status"] == "unavailable":
            return None
        if control is None and observability is None and not observability_install_pending:
            return None
        statuses = (
            observability.all_statuses() if observability is not None else {}
        )
        services = (
            control["services"] if control is not None
            else [{"name": name, "status": status}
                  for name, status in sorted(statuses.items())]
        )
        return {
            "install_pending": (control["status"] == "not_installed")
            if control is not None else observability_install_pending,
            # Present only when the dashboard itself can start/stop the stack
            # (the desktop app's headless launcher).
            "control": control,
            "services": services,
            "links": {
                "grafana": grafana_url,
                "grafana_base": _grafana_base,
                "prometheus": prometheus_url,
                "dashboards": [
                    {"title": title, "url": f"{_grafana_base}/d/{uid}"}
                    for uid, title in _telem_dashboards
                ],
            },
        }

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # On startup, try to adopt an already-running cymatix.
        try:
            supervisor.adopt()
        except Exception:
            log.warning("Adoption check failed", exc_info=True)
        if ready_info is not None:
            # The listening socket is already bound (see bind_listen_socket),
            # so connections made as soon as this line is read just queue.
            print(f"{READY_PREFIX} {json.dumps({**ready_info, 'pid': os.getpid()})}",
                  flush=True)
        yield
        try:
            await active_bench_runner.shutdown()
        except Exception:
            log.warning("Bench runner shutdown failed during launcher shutdown", exc_info=True)
        if plugin_services is not None:
            try:
                plugin_services.stop_all()  # idempotent
            except Exception:
                log.warning("Plugin service stop failed during launcher shutdown", exc_info=True)
        # On shutdown, stop only processes this launcher spawned itself, in
        # every lane. Adopted Cymatix instances should keep running when the
        # launcher exits.
        for name, sup in [(primary_lane.name, supervisor)] + [
            (rt.config.name, rt.supervisor) for rt in lane_runtimes
        ]:
            if not sup.is_running():
                continue
            if not sup.owns_process():
                log.info("Launcher shutting down — leaving adopted cymatix running (lane %s)", name)
                continue
            try:
                log.info("Launcher shutting down — stopping cymatix (lane %s)", name)
                sup.stop(reason="launcher shutdown")
            except Exception:
                log.warning("Graceful cymatix stop failed during launcher shutdown (lane %s)", name, exc_info=True)

    app = FastAPI(title="Cymatix Launcher", version="0.1.0", lifespan=lifespan)
    app.state.store = store
    app.state.supervisor = supervisor
    app.state.collector = collector
    app.state.uvicorn_server = None  # set by the headless runner

    plugin_list = list(plugins or [])
    _install_plugin_support(app, plugin_list, plugin_services)
    install_bench_routes(app, active_bench_runner)
    from ..plugins.manager import build_default_manager
    from .routes_plugins import install_plugin_manager_routes

    install_plugin_manager_routes(
        app, plugin_manager or build_default_manager(plugin_list), plugin_list,
    )

    @app.middleware("http")
    async def _own_pages_only(request: Request, call_next):
        # A page of another site that is open in the same browser can send a
        # POST without asking; the browser says where it comes from.
        if local_only and not is_loopback_host_header(request.headers.get("host")):
            return JSONResponse({"error": "non-loopback host"}, status_code=403)
        origin = request.headers.get("origin")
        if (request.method not in ("GET", "HEAD", "OPTIONS") and origin is not None
                and urlparse(origin).netloc != request.headers.get("host", "")):
            return JSONResponse({"error": "request from another site"}, status_code=403)
        return await call_next(request)

    if token:  # added after the other guards, so it is the outermost middleware
        expected = f"Bearer {token}"

        @app.middleware("http")
        async def _require_token(request: Request, call_next):
            supplied = request.headers.get("authorization", "")
            cookie = request.cookies.get(TOKEN_COOKIE, "")
            if not (hmac.compare_digest(supplied, expected)
                    or hmac.compare_digest(cookie, token)):
                return JSONResponse({"error": "launcher token required"}, status_code=401)
            return await call_next(request)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ── dashboard HTML ─────────────────────────────────────────────

    def _enrich(state: dict) -> dict:
        state["observability"] = _observability_state()
        # Startup-UX (v0.7.0): surface "alive but not answering yet" so the
        # dashboard can render a loading state instead of "stopped".
        try:
            # Strict identity: test doubles (MagicMock) must not render
            # the starting panel by accident.
            state.setdefault("cymatix", {})["start_pending"] = (
                supervisor.last_start_pending is True
            )
        except Exception:
            state.setdefault("cymatix", {})["start_pending"] = False
        # First-boot db selection: stays true until a genome is selected
        # (the select/create endpoints start cymatix, which flips running).
        state["needs_db_selection"] = bool(
            needs_db_selection and not state.get("cymatix", {}).get("running"),
        )
        state["lanes"] = _lane_views()
        bench_view = next(
            (lane for lane in state["lanes"] if lane["name"] == BENCH_LANE), None,
        )
        state["bench"] = (
            {k: bench_view[k] for k in ("running", "port", "genome")}
            if bench_view is not None else None
        )
        return state

    # Handlers below are sync `def` on purpose (issue #305): they call
    # collector.collect() / genome scans / supervisor waits, all of which
    # block for seconds. Sync handlers run in Starlette's threadpool, so
    # the event loop keeps answering /api/state while one is in flight —
    # the db-select modal's auto-dismiss depends on that.

    @app.get("/", response_class=HTMLResponse)
    def dashboard_root(request: Request) -> HTMLResponse:
        state = _enrich(collector.collect())
        template = templates.get_template("dashboard.html")
        html = template.render(
            state=state,
            plugin_panels=app.state.plugin_panels(request),
            launcher_port=_launcher_port(request),
            # Desktop app window: compact chrome + the native-actions rail.
            embedded=request.query_params.get("embedded") == "1",
            # The rail's host list is the CLI's own table, not a template literal.
            mcp_hosts=supported_hosts(),
        )
        return HTMLResponse(html)

    @app.get("/api/state/panels", response_class=HTMLResponse)
    def panels_partial(request: Request):
        """Server-rendered HTML partial — just the panels, for polling."""
        if request.headers.get("sec-fetch-mode") == "navigate":
            return RedirectResponse("/", status_code=303)
        state = _enrich(collector.collect())
        template = templates.get_template("components/panels.html")
        html = template.render(state=state, plugin_panels=app.state.plugin_panels(request))
        return HTMLResponse(html)

    # ── JSON state API ─────────────────────────────────────────────

    @app.get("/api/state")
    def api_state():
        return _enrich(collector.collect())

    # ── lane controls (primary + bench + declared [[lanes]]) ──────

    @app.get("/api/lanes")
    def api_lanes():
        views = _lane_views()
        sups = [supervisor] + [rt.supervisor for rt in lane_runtimes]
        for view, sup in zip(views, sups):
            host = getattr(sup, "cymatix_host", None)
            host = host if isinstance(host, str) else "127.0.0.1"
            # What a chat's MCP host sets as CYMATIX_MCP_URL for this lane.
            view["mcp_url"] = f"http://{host}:{view['port']}"
        return {"lanes": views}

    def _lane_start(sup: CymatixSupervisor):
        try:
            pid = sup.start()
        except AlreadyRunning as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        except SupervisorError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        return {"ok": True, "pid": pid,
                "started_pending": getattr(sup, "last_start_pending", False) is True}

    def _lane_stop(sup: CymatixSupervisor, name: str):
        try:
            sup.stop(reason=f"manual {name} lane stop from launcher UI")
        except NotRunning as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        except (ShutdownTimeout, SupervisorError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        return {"ok": True}

    def _lane_restart(sup: CymatixSupervisor, name: str):
        try:
            pid = sup.restart(reason=f"manual {name} lane restart from launcher UI")
        except (ShutdownTimeout, SupervisorError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        return {"ok": True, "pid": pid,
                "started_pending": getattr(sup, "last_start_pending", False) is True}

    def _lane_snapshot(rt: LaneRuntime):
        """Stop the lane (if running), re-copy its source store, start it."""
        if rt.snapshot_from is None:
            return JSONResponse(
                {"ok": False, "error": f"lane {rt.config.name!r} has no "
                 "genome_source = \"snapshot:<lane>\""},
                status_code=409,
            )
        was_running = rt.supervisor.is_running() is True
        if was_running:
            stopped = _lane_stop(rt.supervisor, rt.config.name)
            if isinstance(stopped, JSONResponse):
                return stopped
        try:
            receipt = ensure_snapshot(rt, refresh=True)
        except SnapshotError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        started = _lane_start(rt.supervisor) if was_running else None
        if isinstance(started, JSONResponse):
            return started
        return {"ok": True, "snapshot": receipt, "restarted": was_running}

    def _unknown_lane(name: str) -> JSONResponse:
        return JSONResponse(
            {"ok": False, "error": f"no lane named {name!r}",
             "lanes": [primary_lane.name, *lanes_by_name]},
            status_code=404,
        )

    @app.post("/api/control/lanes/{name}/{action}")
    def api_lane_control(name: str, action: str):
        if action not in ("start", "stop", "restart", "snapshot"):
            return JSONResponse(
                {"ok": False, "error": f"unknown action {action!r}"}, status_code=404,
            )
        if name == primary_lane.name:
            if action == "snapshot":
                return JSONResponse(
                    {"ok": False, "error": "the primary lane has no snapshot source"},
                    status_code=409,
                )
            # Same semantics (and 202 alive-but-not-ready) as /api/control/*.
            return {"start": api_control_start, "stop": api_control_stop,
                    "restart": api_control_restart}[action]()
        rt = lanes_by_name.get(name)
        if rt is None:
            return _unknown_lane(name)
        if action == "snapshot":
            return _lane_snapshot(rt)
        if action == "start":
            try:
                ensure_snapshot(rt)
            except SnapshotError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
            return _lane_start(rt.supervisor)
        if action == "stop":
            return _lane_stop(rt.supervisor, name)
        return _lane_restart(rt.supervisor, name)

    # Pre-lanes spelling of the bench lane's controls (v0.7.0).
    @app.post("/api/control/bench/start")
    def api_bench_start():
        if BENCH_LANE not in lanes_by_name:
            return JSONResponse(
                {"ok": False, "error": "bench mode is disabled "
                 "([server] bench_enabled = false)"},
                status_code=409,
            )
        return _lane_start(lanes_by_name[BENCH_LANE].supervisor)

    @app.post("/api/control/bench/stop")
    def api_bench_stop():
        if BENCH_LANE not in lanes_by_name:
            return JSONResponse(
                {"ok": False, "error": "bench mode is disabled"},
                status_code=409,
            )
        return _lane_stop(lanes_by_name[BENCH_LANE].supervisor, BENCH_LANE)

    # ── genome management (v0.7.0: dashboard parity with the tray's
    #    "Manage Database" submenu — select or create from the web UI) ──

    @app.get("/api/genomes")
    def api_genomes():
        from . import genome_registry
        try:
            infos = genome_registry.discover_genomes()
            return {
                "ok": True,
                "active": str(genome_registry.active_genome_path()),
                "genomes": [i.as_dict() for i in infos],
            }
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=500,
            )

    def _select_and_restart(target: Path) -> JSONResponse:
        from . import genome_registry
        try:
            resolved = genome_registry.select_genome(target)
        except FileNotFoundError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        genome_registry.clear_cache()
        primary_lane.genome_path = str(resolved)

        def _worker() -> None:
            try:
                if supervisor.is_running():
                    supervisor.restart(
                        reason=f"switch genome to {resolved.name} (dashboard)",
                    )
                else:
                    supervisor.start()
            except Exception:
                log.error(
                    "Genome switch restart failed (%s)", resolved, exc_info=True,
                )

        threading.Thread(
            target=_worker, name="cymatix-genome-switch-web", daemon=True,
        ).start()
        return JSONResponse(
            {"ok": True, "selected": str(resolved), "restarting": True},
            status_code=202,
        )

    @app.post("/api/genome/settings")
    async def api_genome_settings(request: Request):
        """Per-store settings (sync folders, Freeze), saved beside the .db.

        Only stores the registry knows about can be written. A change to the
        active store restarts the server so it opens with the new settings.
        """
        from . import genome_registry
        from ..store_settings import (
            MAX_MAX_FILE_BYTES,
            MIN_INTERVAL_S,
            MIN_MAX_FILE_BYTES,
            load_settings,
            normalize_excludes,
            normalize_extensions,
            save_settings,
        )

        body = await request.json()
        if not isinstance(body, dict) or not body.get("path"):
            return JSONResponse({"ok": False, "error": "missing 'path'"}, status_code=400)
        target = Path(str(body["path"])).resolve()
        known = {str(i.path).lower() for i in genome_registry.discover_genomes()}
        if str(target).lower() not in known:
            return JSONResponse({"ok": False, "error": "unknown knowledge store"}, status_code=404)

        fields = (
            "frozen", "sync_enabled", "sync_roots", "sync_interval_s",
            "sync_include", "sync_exclude", "sync_max_file_bytes",
        )
        if not any(k in body for k in fields):
            return JSONResponse({"ok": False, "error": "nothing to change"}, status_code=400)
        settings = load_settings(target)
        for key in ("frozen", "sync_enabled"):
            if key in body:
                if not isinstance(body[key], bool):
                    return JSONResponse({"ok": False, "error": f"'{key}' must be true or false"}, status_code=400)
                setattr(settings, key, body[key])
        if "sync_roots" in body:
            roots = body["sync_roots"]
            if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
                return JSONResponse({"ok": False, "error": "'sync_roots' must be a list of paths"}, status_code=400)
            resolved_roots: List[str] = []
            # A folder already in the list may be offline (an unplugged
            # drive); only a newly added one has to exist, so one missing
            # root never blocks an unrelated change.
            already = {str(Path(r).resolve()).lower() for r in settings.sync_roots}
            for r in roots:
                p = Path(r).expanduser().resolve()
                if not p.is_dir() and str(p).lower() not in already:
                    return JSONResponse({"ok": False, "error": f"not a folder: {r}"}, status_code=400)
                if str(p) not in resolved_roots:
                    resolved_roots.append(str(p))
            settings.sync_roots = resolved_roots
        if "sync_interval_s" in body:
            iv = body["sync_interval_s"]
            if isinstance(iv, bool) or not isinstance(iv, (int, float)):
                return JSONResponse({"ok": False, "error": "'sync_interval_s' must be a number"}, status_code=400)
            settings.sync_interval_s = max(MIN_INTERVAL_S, float(iv))
        if "sync_include" in body:
            inc = body["sync_include"]
            if inc is None:
                settings.sync_include = None
            elif isinstance(inc, list) and all(isinstance(x, str) for x in inc):
                settings.sync_include = normalize_extensions(inc)
            else:
                return JSONResponse({"ok": False, "error": "'sync_include' must be a list of extensions"}, status_code=400)
        if "sync_exclude" in body:
            exc_list = body["sync_exclude"]
            if exc_list is None:
                settings.sync_exclude = None
            elif isinstance(exc_list, list) and all(isinstance(x, str) for x in exc_list):
                settings.sync_exclude = normalize_excludes(exc_list)
            else:
                return JSONResponse({"ok": False, "error": "'sync_exclude' must be a list of names"}, status_code=400)
        if "sync_max_file_bytes" in body:
            mfb = body["sync_max_file_bytes"]
            if mfb is None:
                settings.sync_max_file_bytes = None
            elif isinstance(mfb, int) and not isinstance(mfb, bool):
                settings.sync_max_file_bytes = max(MIN_MAX_FILE_BYTES, min(MAX_MAX_FILE_BYTES, mfb))
            else:
                return JSONResponse({"ok": False, "error": "'sync_max_file_bytes' must be an integer"}, status_code=400)
        try:
            save_settings(target, settings)
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        genome_registry.clear_cache()

        active = str(genome_registry.active_genome_path().resolve()).lower() == str(target).lower()
        if not (active and supervisor.is_running()):
            return JSONResponse({"ok": True, "restarting": False})

        def _worker() -> None:
            try:
                supervisor.restart(reason=f"store settings changed for {target.name} (dashboard)")
            except Exception:
                log.error("Store-settings restart failed (%s)", target, exc_info=True)

        threading.Thread(target=_worker, name="cymatix-store-settings", daemon=True).start()
        return JSONResponse({"ok": True, "restarting": True}, status_code=202)

    @app.post("/api/sync/rescan")
    async def api_sync_rescan():
        """Trigger an immediate delta-sync pass on the active Cymatix server."""
        if not supervisor.is_running():
            return JSONResponse({"ok": False, "error": "Cymatix server is not running"}, status_code=503)
        import httpx as _httpx

        host = getattr(supervisor, "cymatix_host", None)
        if not isinstance(host, str) or not host or host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        port = getattr(supervisor, "cymatix_port", None)
        if not isinstance(port, int):
            port = primary_lane.port
        headers = {}
        admin_tok = getattr(supervisor, "admin_token", "") or ""
        if isinstance(admin_tok, str) and admin_tok:
            headers["Authorization"] = f"Bearer {admin_tok}"
        try:
            async with _httpx.AsyncClient(follow_redirects=False, timeout=10.0) as client:
                resp = await client.post(f"http://{host}:{port}/sync/rescan", headers=headers)
            data = resp.json() if resp.content else {}
            return JSONResponse(data, status_code=resp.status_code)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    @app.post("/api/genome/select")
    async def api_genome_select(request: Request):
        body = await request.json()
        raw = (body or {}).get("path", "")
        if not raw:
            return JSONResponse(
                {"ok": False, "error": "missing 'path'"}, status_code=400,
            )
        return _select_and_restart(Path(raw))

    @app.post("/api/genome/create")
    async def api_genome_create(request: Request):
        body = await request.json()
        raw = (body or {}).get("path", "")
        if not raw:
            return JSONResponse(
                {"ok": False, "error": "missing 'path'"}, status_code=400,
            )
        target = Path(raw).expanduser()
        if target.suffix != ".db":
            return JSONResponse(
                {"ok": False, "error": "genome path must end in .db"},
                status_code=400,
            )
        if target.exists():
            return JSONResponse(
                {"ok": False, "error": f"already exists: {target}"},
                status_code=409,
            )
        # Schema construction imports the full knowledge-store stack
        # (hardware probe and friends) — far too heavy for the event
        # loop. Validate cheaply here, do the build + select + restart in
        # a worker thread, and answer 202 immediately; the dashboard's
        # poll shows the switch when it lands. (v0.7.0 review fix: the
        # first cut blocked every launcher request mid-create.)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return JSONResponse(
                {"ok": False, "error": f"cannot create parent dir: {exc}"},
                status_code=500,
            )

        def _create_worker() -> None:
            from . import genome_registry
            try:
                from ..knowledge_store import Genome
                g = Genome(path=str(target), synonym_map={})
                g.close()
                resolved = genome_registry.select_genome(target)
                genome_registry.clear_cache()
                primary_lane.genome_path = str(resolved)
                if supervisor.is_running():
                    supervisor.restart(
                        reason=f"create+switch genome {resolved.name} (dashboard)",
                    )
                else:
                    supervisor.start()
            except Exception:
                log.error(
                    "Genome create+switch failed (%s)", target, exc_info=True,
                )

        threading.Thread(
            target=_create_worker, name="cymatix-genome-create-web", daemon=True,
        ).start()
        return JSONResponse(
            {"ok": True, "creating": str(target), "restarting": True},
            status_code=202,
        )

    # ── control endpoints ──────────────────────────────────────────

    @app.post("/api/control/start")
    def api_control_start():
        try:
            pid = supervisor.start()
        except AlreadyRunning as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except SupervisorError as exc:
            # NB: StartupTimeout is no longer raised by start() (PR #68); it is
            # surfaced via ``supervisor.last_start_pending`` below. SupervisorError
            # still covers port-collisions and non-timeout failures.
            return JSONResponse({"error": str(exc)}, status_code=500)
        # PR #68 made cold-start /stats timeout non-fatal — proc is left running
        # for the tray's next poll. REST callers need to distinguish "ready"
        # from "alive-but-not-ready" so an external automation doesn't treat
        # a hung backend as success (closes #72).
        if supervisor.last_start_pending:
            return JSONResponse(
                {
                    "ok": True,
                    "pid": pid,
                    "started_pending": True,
                    "message": (
                        "Backend pid was spawned but /stats did not answer "
                        "within the wait timeout. The process is still alive; "
                        "poll /api/state or GET /stats to confirm readiness."
                    ),
                },
                status_code=202,
            )
        return {"ok": True, "pid": pid, "started_pending": False}

    @app.post("/api/control/stop")
    def api_control_stop():
        try:
            supervisor.stop(reason="manual stop from launcher UI")
            return {"ok": True}
        except NotRunning as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ShutdownTimeout as exc:
            return JSONResponse({"error": str(exc)}, status_code=408)
        except SupervisorError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    @app.post("/api/control/observability/{action}")
    def api_observability_control(action: str):
        """Enable or stop the observability sidecar from the dashboard."""
        from .observability_control import NotInstalled
        if observability_control is None or action not in ("enable", "disable"):
            return JSONResponse({"ok": False, "error": "unknown action"}, status_code=404)
        if action == "disable":
            observability_control.disable()
        else:
            try:
                observability_control.enable()
            except NotInstalled as exc:
                return JSONResponse(
                    {"ok": False, "status": str(exc),
                     "error": "The observability sidecar is not installed on this "
                              "machine. Run scripts/install-native-observability.ps1."},
                    status_code=409,
                )
        return JSONResponse(
            {"ok": True, "status": observability_control.snapshot()["status"]},
            status_code=202,
        )

    @app.post("/api/control/restart")
    def api_control_restart():
        try:
            pid = supervisor.restart(reason="manual restart from launcher UI")
        except (ShutdownTimeout, SupervisorError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        # Same alive-but-not-ready surface as /api/control/start (closes #72).
        if supervisor.last_start_pending:
            return JSONResponse(
                {
                    "ok": True,
                    "pid": pid,
                    "started_pending": True,
                    "message": (
                        "Backend pid was respawned but /stats did not answer "
                        "within the wait timeout. The process is still alive; "
                        "poll /api/state or GET /stats to confirm readiness."
                    ),
                },
                status_code=202,
            )
        return {"ok": True, "pid": pid, "started_pending": False}

    # ── desktop sidecar shutdown ───────────────────────────────────

    @app.post("/api/shutdown")
    def api_shutdown():
        """Stop every lane process this launcher spawned (adopted ones keep
        running, same rule as the lifespan), then exit the launcher. The
        desktop app calls this on quit."""
        return _shutdown_all()

    def _shutdown_all() -> dict:
        stopped, left_running = [], []
        for name, sup in [(primary_lane.name, supervisor)] + [
            (rt.config.name, rt.supervisor) for rt in lane_runtimes
        ]:
            try:
                running = sup.is_running() is True
                if running and sup.owns_process() is True:
                    sup.stop(reason="desktop app quit")
                    stopped.append(name)
                elif running:
                    left_running.append(name)
            except Exception:
                log.warning("shutdown: stopping lane %s failed", name, exc_info=True)
                left_running.append(name)
        if observability_control is not None:
            observability_control.shutdown()
        if plugin_services is not None:
            try:
                plugin_services.stop_all()  # idempotent
            except Exception:
                log.warning("shutdown: stopping plugin services failed", exc_info=True)
        server = getattr(app.state, "uvicorn_server", None)
        if server is not None:
            server.should_exit = True
        return {"ok": True, "stopped": stopped, "left_running": left_running}

    app.state.shutdown_all = _shutdown_all  # also used by the parent watchdog
    return app


_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_PLUGIN_ERROR = {"error": "plugin error"}
_PANEL_UNAVAILABLE = '<p class="muted">Plugin panel unavailable</p>'


def _install_plugin_support(
    app: FastAPI,
    plugin_list: List["LoadedPlugin"],
    plugin_services: Optional["PluginServiceSupervisor"],
) -> None:
    """Wire plugin routes, the guard middleware, /api/plugins, actions, panels.

    Everything a plugin contributes runs through ``call_hook`` so a failing
    plugin is disabled instead of breaking the launcher.
    """
    from fastapi import APIRouter
    from fastapi.routing import APIRoute
    from starlette.routing import Route

    from ..plugins.api import MenuItem, Panel
    from ..plugins.loader import call_hook
    from .loopback import non_local_reason

    def _find(name: str) -> Optional["LoadedPlugin"]:
        for lp in plugin_list:
            if lp.name == name and lp.status == "loaded":
                return lp
        return None

    def _disable(lp: "LoadedPlugin", why: str) -> None:
        log.warning("plugin %s disabled: %s", lp.name, why)
        lp.status = "disabled"
        lp.reason = why

    # -- plugin routers ------------------------------------------------
    for lp in plugin_list:
        if lp.status != "loaded":
            continue
        router = call_hook(lp, "routes", default=None)
        if router is None:
            continue
        if not isinstance(router, APIRouter):
            _disable(lp, f"routes() returned {type(router).__name__}, expected APIRouter")
            continue
        if not _PLUGIN_NAME_RE.match(lp.name):
            _disable(lp, "plugin name is not usable in a URL")
            continue
        if any(not isinstance(r, (APIRoute, Route)) for r in router.routes):
            _disable(lp, "router contains non-HTTP routes (WebSocket routes are refused)")
            continue
        try:
            app.include_router(router, prefix=f"/api/plugins/{lp.name}")
        except Exception as exc:  # noqa: BLE001 - plugin-supplied router
            _disable(lp, f"include_router failed: {exc!r}")

    # -- guard + containment (one middleware, cannot be bypassed by routers)
    @app.middleware("http")
    async def _plugin_guard(request: Request, call_next):
        path = request.url.path
        if path != "/api/plugins" and not path.startswith("/api/plugins/"):
            return await call_next(request)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("x-cymatix-action") != "1":
                return JSONResponse(
                    {"error": "plugin action requires X-Cymatix-Action header"},
                    status_code=403,
                )
        # Every method: neither a DNS-rebinding page nor a remote client may read
        # plugin data. A launcher token is checked as well, not instead.
        # Scoped to plugin paths; the core dashboard may serve a non-loopback --host.
        reason = non_local_reason(request)
        if reason:
            return JSONResponse({"error": reason}, status_code=403)
        if path == "/api/plugins":
            return await call_next(request)
        name = path[len("/api/plugins/"):].split("/", 1)[0]
        lp = _find(name)
        if lp is None:
            return JSONResponse({"error": "unknown plugin"}, status_code=404)
        try:
            return await call_next(request)
        except Exception:  # noqa: BLE001 - containment boundary for plugin routes
            log.warning("plugin %s route failed", lp.name, exc_info=True)
            _disable(lp, "route handler raised")
            return JSONResponse(_PLUGIN_ERROR, status_code=500)

    # -- JSON surface ----------------------------------------------------
    def _menu(lp: "LoadedPlugin") -> List[dict]:
        items = call_hook(lp, "menu", default=[])
        if not isinstance(items, list):
            return []
        return [
            {"id": m.id, "label": m.label, "enabled": bool(m.enabled)}
            for m in items if isinstance(m, MenuItem)
        ]

    def _status_info(lp: "LoadedPlugin") -> dict:
        if lp.status != "loaded":
            return {"level": "warn" if lp.status == "skipped" else "error",
                    "text": lp.reason or lp.status}
        info = call_hook(lp, "status", default=None)
        if info is None:
            return {"level": "ok", "text": ""}
        if (
            not isinstance(info, dict)
            or info.get("level") not in ("ok", "warn", "error")
            or not isinstance(info.get("text"), str)
        ):
            _disable(lp, "status() returned an invalid value")
            return {"level": "error", "text": lp.reason or ""}
        return {"level": info["level"], "text": info["text"]}

    @app.get("/api/plugins")
    def api_plugins():
        rows = []
        for lp in plugin_list:
            menu = _menu(lp) if lp.status == "loaded" else []
            info = _status_info(lp)
            rows.append({
                "name": lp.name, "version": lp.version, "source": lp.source,
                "signed": lp.signed, "status": lp.status, "reason": lp.reason,
                "menu": menu if lp.status == "loaded" else [],
                "status_info": info,
            })
        services = plugin_services.snapshot() if plugin_services is not None else []
        return {"plugins": rows, "services": services}

    @app.post("/api/plugins/{name}/actions/{action_id}")
    def api_plugin_action(name: str, action_id: str):
        lp = _find(name)
        if lp is None:
            return JSONResponse({"error": "unknown plugin"}, status_code=404)
        menu_ids = {m["id"] for m in _menu(lp)}
        if lp.status != "loaded":
            return JSONResponse(_PLUGIN_ERROR, status_code=500)
        if action_id not in menu_ids:
            return JSONResponse({"error": "unknown action"}, status_code=404)
        result = call_hook(lp, "on_action", action_id, default=None)
        if lp.status != "loaded":
            return JSONResponse(_PLUGIN_ERROR, status_code=500)
        if not isinstance(result, dict):
            _disable(lp, "on_action() did not return a dict")
            return JSONResponse(_PLUGIN_ERROR, status_code=500)
        return {"ok": True, "result": result}

    # -- dashboard panels --------------------------------------------------
    def plugin_panels(request: Request) -> List[dict]:
        # Panels may hold add-on secrets (e.g. a one-time code): render them only
        # for a local request, so a DNS-rebinding page or a remote client gets
        # the core panels alone.
        if non_local_reason(request):
            return []
        out: List[dict] = []
        for lp in plugin_list:
            if lp.status != "loaded":
                continue
            panels = call_hook(lp, "panels", default=[])
            if not isinstance(panels, list):
                continue
            for panel in panels:
                if not isinstance(panel, Panel):
                    continue
                try:
                    title = str(panel.title)
                    html = panel.render()
                    if not isinstance(html, str):
                        raise TypeError(f"render() returned {type(html).__name__}")
                except (Exception, SystemExit) as exc:  # noqa: BLE001 - plugin boundary
                    log.warning("plugin %s panel %s failed", lp.name, panel.id, exc_info=True)
                    _disable(lp, f"panel {panel.id} render failed: {exc!r}")
                    out.append({"id": f"plugin-{lp.name}-{panel.id}",
                                "title": "Plugin", "html": _PANEL_UNAVAILABLE})
                    break
                out.append({"id": f"plugin-{lp.name}-{panel.id}",
                            "title": title, "html": html})
        return out

    app.state.plugin_panels = plugin_panels


PARENT_PID_ENV = "CYMATIX_DESKTOP_PARENT_PID"


def _parent_pid_from_env(environ) -> Optional[int]:
    try:
        pid = int(environ.get(PARENT_PID_ENV, ""))
    except ValueError:
        return None
    return pid if pid > 0 else None


def _pid_alive(pid: int) -> bool:
    import psutil
    return psutil.pid_exists(pid)


def watch_parent(pid: int, on_gone, is_alive=_pid_alive, interval_s: float = 2.0,
                 sleep=time.sleep) -> None:
    """Block until process *pid* is gone, then call *on_gone*. The desktop
    app's graceful quit calls /api/shutdown; this covers the app being
    killed, so its lanes are not orphaned."""
    while is_alive(pid):
        sleep(interval_s)
    log.warning("Desktop app (pid %d) is gone; shutting the launcher down", pid)
    on_gone()


def bind_listen_socket(host: str, port: int) -> socket.socket:
    """Bind and listen before serving, so the port is known (``port=0`` lets
    the OS pick a free one) and connections made the moment the READY line
    is read queue instead of being refused."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    if sys.platform != "win32":
        # Windows SO_REUSEADDR allows port hijacking; uvicorn skips it too.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


def _run_headless(app: FastAPI, sock: socket.socket) -> None:
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, log_level="info"))
    app.state.uvicorn_server = server
    server.run(sockets=[sock])


def _launcher_port(request: Request) -> int:
    """Extract the port the launcher is running on from the request."""
    try:
        return request.url.port or 11438
    except Exception:
        return 11438


# ── CLI entry ──────────────────────────────────────────────────────


def _parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog=invoked_prog(default="cymatix-launcher"),
        description="Supervisor + dashboard for a cymatix-context server.",
    )
    p.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "install-service", "uninstall-service"],
        help="Subcommand. 'run' (default) starts the launcher. "
             "'install-service' writes a systemd/launchd service file for "
             "the current platform. 'uninstall-service' removes it.",
    )
    p.add_argument("--host", default="127.0.0.1", help="Launcher UI bind host (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=11438,
                   help="Launcher UI port (default: 11438; 0 = any free port, with --headless)")
    p.add_argument(
        "--headless", action="store_true",
        help="Desktop-app sidecar mode: no browser, tray or window. Serves on "
             "--port (0 = free port), prints 'CYMATIX_LAUNCHER_READY {json}' "
             "once serving, and requires the token in $CYMATIX_LAUNCHER_TOKEN "
             "when set.",
    )
    p.add_argument(
        "--bench", action="store_true",
        help="Dev mode: also supervise a second cymatix on the bench port "
             "bound to the bench genome ([server] bench_* in cymatix.toml; "
             "overrides bench_enabled=false).",
    )
    p.add_argument(
        "--log-file", type=str, default=None,
        help="Append launcher logs to this file (enables fully headless "
             "pythonw starts where stderr has nowhere to go).",
    )
    p.add_argument("--cymatix-host", default="127.0.0.1", help="Host for supervised cymatix (default: 127.0.0.1)")
    p.add_argument("--cymatix-port", type=int, default=11437, help="Port for supervised cymatix (default: 11437)")
    p.add_argument("--no-autostart", action="store_true", help="Don't spawn cymatix on launcher start")
    p.add_argument("--no-browser", action="store_true", help="Don't open the dashboard in a browser")
    p.add_argument("--native", action="store_true", help="Use pywebview native window instead of browser")
    p.add_argument(
        "--tray", action="store_true",
        help="Run with a system tray icon (pystray required). "
             "Click the tray icon to open the dashboard, click Quit from "
             "its menu to stop the launcher. Mutually exclusive with --native.",
    )
    p.add_argument(
        "--ollama-base-url",
        default="http://127.0.0.1:11434",
        help="Ollama base URL for model discovery (default: http://127.0.0.1:11434)",
    )
    p.add_argument(
        "--grafana-url",
        default=None,
        help="If set, tray menu gains 'Open Grafana' item pointing here "
             "(e.g. http://localhost:3000/d/cymatix-overview/cymatix-overview)",
    )
    p.add_argument(
        "--prometheus-url",
        default=None,
        help="If set, tray menu gains 'Open Prometheus' item pointing here "
             "(e.g. http://localhost:9090/graph)",
    )
    p.add_argument(
        "--dry-run", action="store_true",
        help="For install-service / uninstall-service: show what would happen without making changes",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
    return p.parse_args(argv)


def _check_native_available() -> bool:
    """Return True if pywebview can be imported. Used to fail-fast in main()."""
    try:
        import webview  # noqa: F401  # type: ignore
        return True
    except ImportError:
        return False


def _check_tray_available() -> bool:
    """Return True if pystray + PIL can be imported. Used for --tray fail-fast."""
    from .tray import is_tray_available
    return is_tray_available()


def _open_ui(url: str, native: bool, window_title: str = "Cymatix Launcher") -> None:
    """Open the dashboard — browser tab (default) or native webview window.

    This is a blocking call when native=True (webview owns the main thread
    until the user closes the window). Browser mode is non-blocking — it
    just opens a tab and returns.

    Caller is responsible for verifying pywebview availability via
    _check_native_available() BEFORE starting any background work, so
    that --native with no pywebview installed fails fast.
    """
    if native:
        import webview  # noqa: F401  # type: ignore  -- caller already verified
        webview.create_window(
            window_title, url, width=1000, height=720, resizable=True,
        )
        webview.start()
    else:
        try:
            webbrowser.open(url)
        except Exception:
            log.warning("Failed to open browser — navigate manually to %s", url)


def _env_truthy(name: str) -> Optional[bool]:
    """Parse an env var as tristate: True/False/None (unset)."""
    v = os.environ.get(name)
    if v is None:
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


def _is_loopback_host(host: Optional[str]) -> bool:
    return (host or "").strip().lower() in {"127.0.0.1", "localhost", "::1"}


def _should_route_cymatix_upstream_via_headroom(cfg, auto_override: Optional[bool] = None) -> bool:
    """Decide whether the launcher should rewrite cymatix's chat upstream
    to dial the local Headroom proxy.

    Precedence (highest wins):

      1. ``auto_override`` (from ``CYMATIX_HEADROOM_ROUTE_UPSTREAM_AUTO``):
         truthy forces ON, falsy forces OFF, ``None`` defers to config.
      2. ``cfg.headroom.route_upstream``: must be ``True`` to route.
         Defaults False so a fresh install never silently rewrites the
         upstream to a proxy that isn't running. Separate from
         ``cfg.headroom.enabled`` (which is the proxy *lifecycle* switch)
         so an operator can run the proxy + dashboard without rerouting
         chat, or vice versa.
      3. Upstream must be a parseable non-loopback URL (local model
         servers like Ollama on localhost:11434 stay direct).
      4. Upstream must not already point at the configured Headroom
         (avoid double-route).
    """
    if auto_override is False:
        return False
    if auto_override is None and not getattr(cfg.headroom, "route_upstream", False):
        return False
    # auto_override is True OR config explicitly opted in.

    upstream = str(cfg.server.upstream or "").strip()
    if not upstream:
        return False

    parsed = urlparse(upstream)
    if not parsed.scheme or not parsed.hostname:
        return False

    if _is_loopback_host(parsed.hostname):
        return False

    headroom_host = getattr(cfg.headroom, "host", "127.0.0.1")
    headroom_port = int(getattr(cfg.headroom, "port", 8787))
    if parsed.hostname == headroom_host and parsed.port == headroom_port:
        return False

    return True


def _configure_cymatix_upstream_routing(cfg, auto_override: Optional[bool] = None) -> bool:
    """Set env overrides so Cymatix optionally routes chat upstream via Headroom.

    Returns True when Cymatix should point at the local Headroom proxy.
    """
    route_via_headroom = _should_route_cymatix_upstream_via_headroom(
        cfg, auto_override=auto_override,
    )
    if route_via_headroom:
        headroom_base = f"http://{cfg.headroom.host}:{cfg.headroom.port}"
        os.environ["OPENAI_TARGET_API_URL"] = str(cfg.server.upstream).rstrip("/")
        os.environ["CYMATIX_SERVER_UPSTREAM"] = headroom_base
        log.info(
            "Cymatix upstream auto-route ON: %s -> %s",
            cfg.server.upstream,
            headroom_base,
        )
        return True

    # Clear launcher-managed routing so local upstreams stay direct.
    os.environ.pop("CYMATIX_SERVER_UPSTREAM", None)
    os.environ.pop("OPENAI_TARGET_API_URL", None)
    log.info("Cymatix upstream auto-route OFF: using direct upstream %s", cfg.server.upstream)
    return False


def _maybe_build_headroom(
    store,
    autostart_override: Optional[bool] = None,
    enabled_override: Optional[bool] = None,
) -> tuple[Optional["HeadroomSupervisor"], Optional[str]]:
    """Build a HeadroomSupervisor + dashboard URL, or (None, None) if
    the feature isn't enabled for this environment.

    Resolution order:
        1. `cymatix-context[codec]` must be installed (headroom importable)
        2. Try to adopt an existing headroom proxy on the configured port.
        3. If no orphan found, require `[headroom] enabled = true` in
           cymatix.toml (or CYMATIX_HEADROOM_ENABLED=1).
        4. If enabled AND no orphan found AND
           (autostart=true OR CYMATIX_HEADROOM_AUTOSTART=1),
           spawn a new headroom child.

    Never raises — returns (None, None) on any failure. Headroom is an
    optional enhancement; a broken install should never block launcher start.
    """
    if not is_headroom_installed():
        log.debug("Headroom not installed — skipping headroom supervisor")
        return None, None

    try:
        from cymatix_context.config import load_config
        cfg = load_config()
        hcfg = cfg.headroom
    except Exception as exc:
        log.warning("Headroom: failed to load config, skipping (%s)", exc)
        return None, None

    headroom = HeadroomSupervisor(
        store=store,
        host=hcfg.host,
        port=hcfg.port,
        mode=hcfg.mode,
    )
    dashboard_url = f"http://{hcfg.host}:{hcfg.port}{hcfg.dashboard_path}"

    # Stage 1: adopt if a headroom is already running.
    if headroom.adopt():
        log.info(
            "Headroom: adopted existing process on %s:%d — will NOT stop on Quit",
            hcfg.host, hcfg.port,
        )
        return headroom, dashboard_url

    enabled = hcfg.enabled if enabled_override is None else enabled_override
    if not enabled:
        log.debug(
            "Headroom: [headroom] enabled=false and no running proxy found — skipping"
        )
        return None, None

    autostart = hcfg.autostart if autostart_override is None else autostart_override
    if autostart:
        # Stage 2: spawn a new one.
        try:
            log.info("Headroom: starting on %s:%d (mode=%s)",
                     hcfg.host, hcfg.port, hcfg.mode)
            headroom.start()
        except HeadroomNotInstalled:
            log.warning("Headroom: package not installed; disabling")
            return None, None
        except Exception as exc:
            log.warning("Headroom: autostart failed (%s); continuing without", exc)
            # Keep the supervisor so the tray still shows Start Headroom.

    return headroom, dashboard_url


def _observability_install_complete() -> bool:
    """True iff every binary AND every rendered config is present."""
    if not all(binary_path(s).exists() for s in ALL_SERVICES):
        return False
    cfg = configs_dir()
    return all((cfg / r).exists() for r in ALL_CONFIG_FILES)


def _should_skip_observability() -> bool:
    """True iff CYMATIX_OBSERVABILITY is explicitly set to an opt-out token.

    The default is opt-IN: unset or unrecognized strings yield False
    (run observability). The opt-out vocabulary is "0"/"false"/"no"/"off"
    (case-insensitive). Distinct from `_env_truthy` semantics (which
    matches OPT-IN tokens — the inverse vocabulary), so we keep this as
    a small named helper rather than forcing a negate-of-truthy fit.
    """
    return os.environ.get("CYMATIX_OBSERVABILITY", "1").strip().lower() in (
        "0", "false", "no", "off",
    )


def _maybe_build_observability() -> tuple[
    Optional["ObservabilitySupervisor"], bool,
]:
    """Return (supervisor, install_pending).

    supervisor is None when:
        - CYMATIX_OBSERVABILITY is opt-out (install_pending=False)
        - install is incomplete (install_pending=True — tray will balloon)
        - import error / extras not installed (install_pending=False)

    install_pending is True only when the bin/config layout is incomplete
    and the caller should schedule the install-needed balloon.
    """
    if _should_skip_observability():
        log.info("Observability skipped: CYMATIX_OBSERVABILITY=0")
        return None, False

    if not _observability_install_complete():
        log.info(
            "Observability install incomplete; tray will surface a balloon. "
            "Run scripts/install-native-observability.ps1 to enable."
        )
        return None, True

    try:
        from .observability_supervisor import ObservabilitySupervisor
        return ObservabilitySupervisor(), False
    except ImportError:
        log.warning(
            "Observability deps missing — install with "
            "pip install cymatix-context[launcher-tray]",
            exc_info=True,
        )
        return None, False


def _export_otel_env_for_backend() -> None:
    """Point the cymatix child's OTel exporter at the observability stack.

    Called after ObservabilitySupervisor.start_all() returns without
    raising (services spawned or adopted as external). Without this, the
    default boot ran a full Grafana/Tempo/Loki/Prometheus stack while the
    backend emitted nothing — CYMATIX_OTEL_ENABLED defaults off — so a
    fresh install got an empty cymatix-overview dashboard.

    Mutates the launcher's own os.environ BEFORE the cymatix child spawns;
    CymatixSupervisor.start() passes the environment through (env=None
    inherits, extra_env copies os.environ first), so main + bench children
    both pick it up, as do tray-menu restarts.

    Guards:
    - An EXPLICIT user CYMATIX_OTEL_ENABLED — on or off — is never
      overridden. (Env-over-toml precedence is otherwise intentional:
      the export must beat the shipped ``[telemetry] enabled=false``
      default.)
    - The collector's OTLP port must actually accept connections.
      start_all() returning is NOT proof of that — a service that spawns
      but never becomes ready is logged STATUS_RED and start_all returns
      normally, and ``_maybe_external`` can be satisfied by a squatter on
      any collector port (e.g. :8889 alone). A backend dialing a dead
      :4317 wedges its gRPC channel and drops metrics even after the
      collector later binds, so no reachable port -> no export.

    The endpoint is deliberately NOT exported: the backend's own
    resolution chain (env > [telemetry] toml > default) already lands on
    localhost:4317, and a synthesized env endpoint would override an
    explicit user [telemetry] endpoint in cymatix.toml.
    """
    if os.environ.get("CYMATIX_OTEL_ENABLED", "").strip():
        return
    from .observability_health import SERVICE_PORTS, is_port_bound
    otlp_port = SERVICE_PORTS["collector"][0]
    if not is_port_bound("127.0.0.1", otlp_port):
        log.warning(
            "Observability start reported success but the collector OTLP "
            "port :%d is not accepting connections — NOT exporting "
            "CYMATIX_OTEL_ENABLED for the cymatix child (a backend dialing a "
            "dead collector wedges its gRPC channel)",
            otlp_port,
        )
        return
    os.environ["CYMATIX_OTEL_ENABLED"] = "1"
    log.info(
        "Observability stack up — exported CYMATIX_OTEL_ENABLED=1 for cymatix "
        "children spawned by this launcher (collector :%d)",
        otlp_port,
    )


def _start_observability_stack(
    observability_sup: Optional["ObservabilitySupervisor"],
) -> None:
    """start_all() + on success export the OTel env for the cymatix child.

    A failed start deliberately skips the export — pointing the backend
    at a dead collector wedges its gRPC channel (see the start-order
    comment at the call site).
    """
    if observability_sup is None:
        return
    try:
        observability_sup.start_all()
    except Exception:
        log.warning(
            "ObservabilitySupervisor.start_all failed; tray will "
            "indicate via per-service red status",
            exc_info=True,
        )
    else:
        _export_otel_env_for_backend()


def _start_observability_stack_strict(observability_sup: "ObservabilitySupervisor") -> None:
    """Start the stack for the dashboard's Enable button.

    Unlike the tray's boot-time helper this does not swallow failures: the
    control reports them, and must not restart the backend toward a
    collector that is not there.
    """
    observability_sup.start_all()
    _export_otel_env_for_backend()
    from .observability_health import SERVICE_PORTS, is_port_bound
    otlp_port = SERVICE_PORTS["collector"][0]
    if not is_port_bound("127.0.0.1", otlp_port):
        raise RuntimeError(
            f"the collector is not accepting connections on :{otlp_port}"
        )


def _build_observability_control(supervisor) -> "ObservabilityControl":
    """The desktop launcher's Enable/Stop observability controller."""
    from .observability_control import ObservabilityControl

    def _restart_backend() -> None:
        if supervisor.is_running():
            supervisor.restart(reason="observability toggled (dashboard)")

    def _build():
        sup, _pending = _maybe_build_observability()
        return sup

    return ObservabilityControl(
        build=_build,
        start=_start_observability_stack_strict,
        restart_backend=_restart_backend,
        is_installed=_observability_install_complete,
        is_opted_out=_should_skip_observability,
    )


def _handle_service_command(command: str, dry_run: bool, port: int = 11438) -> int:
    """Handle install-service / uninstall-service subcommands.

    Returns exit code 0 on success, non-zero on failure. Prints the
    result (which includes next-step instructions) to stdout.
    """
    from .installer import install_service, uninstall_service
    if command == "install-service":
        ok, msg = install_service(dry_run=dry_run, port=port)
    else:  # uninstall-service
        ok, msg = uninstall_service(dry_run=dry_run)
    print(msg)
    return 0 if ok else 1


def _configure_logging(verbose: bool) -> None:
    """Attach a console handler AND a rotating file handler at
    ``~/.cymatix/launcher/launcher.log``.

    Without the file handler, autostart failures are invisible — the
    ``start "..." /B python -m cymatix_context.launcher.app`` invocation in
    ``start-cymatix-tray.bat`` redirects stdout/stderr to the calling cmd
    window, which exits immediately, so any WARN/ERROR from
    ``_maybe_build_headroom`` or ``supervisor.start()`` is lost.
    """
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "[%(asctime)s] %(name)s %(levelname)s: %(message)s"
    root = logging.getLogger()
    root.setLevel(level)
    # Drop any handlers basicConfig may have left so we own configuration.
    for h in list(root.handlers):
        root.removeHandler(h)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(logging.Formatter(fmt))
    root.addHandler(stream_handler)

    try:
        from logging.handlers import RotatingFileHandler

        log_dir = Path.home() / ".cymatix" / "launcher"
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir / "launcher.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(logging.Formatter(fmt))
        root.addHandler(file_handler)
    except Exception as exc:
        # Console-only is acceptable; don't fail launcher boot for a log file.
        log.warning("launcher.log file handler unavailable: %s", exc)


def _ensure_streams(log_file: Optional[str]) -> None:
    """Give the process usable stdio under pythonw (v0.7.0 hotfix).

    A detached ``pythonw`` start has ``sys.stdout``/``sys.stderr`` set to
    None; uvicorn's default logging config writes to those streams, so
    the launcher's own uvicorn thread died before binding the UI port
    (observed: ":11438 did not bind within 3.0s" with no traceback).
    Route the streams into the --log-file (or os.devnull) so every
    print/StreamHandler in the stack stays harmless when headless.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    target = log_file or os.devnull
    try:
        sink = open(target, "a", encoding="utf-8", buffering=1)
    except OSError:
        sink = open(os.devnull, "a", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = sink
    if sys.stderr is None:
        sys.stderr = sink


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(argv)

    if args.log_file:
        _fh = logging.FileHandler(args.log_file, encoding="utf-8")
        _fh.setFormatter(logging.Formatter(
            "[%(asctime)s] %(name)s %(levelname)s: %(message)s",
        ))
        logging.getLogger().addHandler(_fh)
        logging.getLogger().setLevel(logging.INFO)
    _ensure_streams(args.log_file)

    _configure_logging(verbose=args.verbose)

    # Service install/uninstall subcommands — do not start any server.
    if args.command in ("install-service", "uninstall-service"):
        return _handle_service_command(args.command, dry_run=args.dry_run, port=args.port)

    # --tray and --native combined is only supported on Windows today.
    #
    # Approach: pywebview on main thread, pystray on a detached background
    # thread. Windows allows pystray's Win32 message pump to run outside
    # the main thread when spawned via threading.Thread + icon.run(). On
    # macOS this is fundamentally impossible because pystray's Cocoa
    # backend requires main-thread + NSApplication event loop, which
    # conflicts with pywebview's WebKit main loop. On Linux it depends
    # on the pystray backend (AppIndicator works from a thread, Xlib
    # does not), so we reject it too — opt into it explicitly later
    # once the Linux-backend story is tested.
    if args.tray and args.native:
        if sys.platform != "win32":
            log.error(
                "--tray --native is only supported on Windows in this "
                "release. On macOS and Linux, pystray's backend needs "
                "the main thread and cannot be combined with pywebview. "
                "Pick --tray or --native, not both."
            )
            return 2

    # Desktop sidecar: bind first so the port is known before the app (and
    # its READY line) is built. The token is taken out of the environment so
    # the lane children this launcher spawns do not inherit it.
    headless_sock = None
    headless_token = None
    if args.headless:
        if args.tray or args.native:
            log.error("--headless cannot be combined with --tray or --native")
            return 2
        args.no_browser = True
        headless_token = os.environ.pop(TOKEN_ENV, "").strip() or None
        try:
            headless_sock = bind_listen_socket(args.host, args.port)
        except OSError as exc:
            log.error("Cannot bind %s:%d: %s", args.host, args.port, exc)
            return 1

    # Fail fast if --native is requested but pywebview isn't installed.
    if args.native and not _check_native_available():
        log.error(
            "--native requires pywebview. Install with: "
            "pip install cymatix-context[launcher-native]"
        )
        return 1

    # Fail fast if --tray is requested but pystray/PIL aren't installed.
    if args.tray and not _check_tray_available():
        log.error(
            "--tray requires pystray + Pillow. Install with: "
            "pip install cymatix-context[launcher-tray]"
        )
        return 1

    store = StateStore()
    store.set_launcher(pid=_current_pid())

    # Re-apply a durable tray genome selection (issue #286) BEFORE the
    # supervisor spawns cymatix, so the child inherits CYMATIX_GENOME_PATH.
    # An explicit env var (bench wrapper, dev shell) still wins.
    try:
        from . import genome_registry as _gr_boot
        _gr_boot.apply_persisted_selection()
    except Exception:
        log.warning("Failed to apply persisted genome selection", exc_info=True)

    from cymatix_context.config import load_config
    runtime_cfg = load_config()
    route_cymatix_via_headroom = _configure_cymatix_upstream_routing(
        runtime_cfg,
        auto_override=_env_truthy("CYMATIX_HEADROOM_ROUTE_UPSTREAM_AUTO"),
    )

    supervisor = CymatixSupervisor(
        store=store,
        cymatix_host=args.cymatix_host,
        cymatix_port=args.cymatix_port,
    )

    # ── lanes: extra cymatix instances, one per knowledge store ──
    # The primary chat stays on the primary lane; bench / staging / other
    # [[lanes]] each get their own port, store and supervisor. A final
    # deployment with no [[lanes]] and bench off gets exactly one server.
    primary_lane = LaneConfig(
        name=PRIMARY_LANE, port=args.cymatix_port,
        genome_path=runtime_cfg.genome.path, role=PRIMARY_LANE,
    )
    try:
        from . import genome_registry as _gr_lane
        primary_lane.genome_path = str(_gr_lane.active_genome_path())
    except Exception:
        log.warning("Could not resolve the active genome for the primary lane",
                    exc_info=True)
    lane_runtimes: List[LaneRuntime] = []
    try:
        lane_runtimes = build_lane_runtimes(
            runtime_cfg, host=args.cymatix_host, bench=args.bench,
            primary_port=args.cymatix_port,
        )
    except LaneConfigError as exc:
        log.error("Lane config rejected; serving the primary lane only: %s", exc)
    except Exception:
        log.warning("Lane setup failed; serving the primary lane only",
                    exc_info=True)
    for rt in lane_runtimes:
        log.info("Lane %s planned on :%d (genome=%s%s)",
                 rt.config.name, rt.config.port, rt.config.genome_path,
                 "".join(f", {what}={value}" for what, value in (
                     ("engine", rt.config.engine_path), ("program", rt.config.program)) if value))

    # First-boot db-selection gate: if the active genome file does not
    # exist yet, do NOT silently autostart onto an empty store — let the
    # dashboard pop the select-or-create dialog instead.
    #
    # TEMPORARILY OPT-IN (issue #314): the exists() probe false-positives
    # on a live server with an active genome (modal pops over a Running
    # dashboard and its auto-dismiss doesn't fire), so the gate is
    # disabled unless CYMATIX_DB_SELECT_MODAL=1. Re-flip the default once
    # the false trigger is root-caused. While disabled, first boot falls
    # back to the pre-#308 behaviour (autostart creates the store).
    needs_db_selection = False
    if _env_truthy("CYMATIX_DB_SELECT_MODAL"):
        try:
            from . import genome_registry as _gr
            needs_db_selection = not _gr.active_genome_path().exists()
        except Exception:
            needs_db_selection = False

    update_checker = UpdateChecker()

    collector = StateCollector(
        supervisor=supervisor,
        ollama_base_url=args.ollama_base_url,
        update_checker=update_checker,
    )

    # Optional Headroom proxy — if a proxy is already running on the
    # configured port, adopt it and surface it in the tray even when
    # [headroom] enabled=false. The enabled flag still controls whether
    # the launcher may provision a new Headroom child.
    headroom_supervisor, headroom_dashboard_url = _maybe_build_headroom(
        store=store,
        autostart_override=_env_truthy("CYMATIX_HEADROOM_AUTOSTART"),
        enabled_override=_env_truthy("CYMATIX_HEADROOM_ENABLED"),
    )

    # Build + start the observability stack BEFORE cymatix in tray mode so
    # the collector is already bound to :4317 when cymatix's OTLP exporter
    # dials it. Otherwise cymatix dials a dead port at startup, the gRPC
    # channel wedges, and metrics drop with `StatusCode.UNIMPLEMENTED`
    # even after the collector eventually binds.
    observability_sup: Optional["ObservabilitySupervisor"] = None
    observability_install_pending = False
    if args.tray:
        observability_sup, observability_install_pending = (
            _maybe_build_observability()
        )
        # On success this also exports CYMATIX_OTEL_ENABLED=1 (+ endpoint)
        # into our env so the cymatix child spawned below actually emits
        # into the stack we just started. Explicit user env wins.
        _start_observability_stack(observability_sup)

    # The desktop app's headless launcher does not start the sidecar at boot
    # (the tray does); its dashboard gets an Enable button instead.
    observability_control = None
    if args.headless and not args.tray:
        observability_control = _build_observability_control(supervisor)

    # Adopt or start cymatix before the UI comes up.
    if needs_db_selection:
        log.info(
            "No genome found at the active path — skipping autostart; "
            "the dashboard will prompt to select or create a database.",
        )
    if not supervisor.adopt() and not args.no_autostart and not needs_db_selection:
        try:
            if route_cymatix_via_headroom:
                log.info(
                    "Starting cymatix on %s:%d via Headroom upstream %s",
                    args.cymatix_host,
                    args.cymatix_port,
                    os.environ.get("CYMATIX_SERVER_UPSTREAM"),
                )
            else:
                log.info("Starting cymatix on %s:%d", args.cymatix_host, args.cymatix_port)
            supervisor.start()
        except AlreadyRunning:
            pass
        except Exception as exc:
            log.error("Failed to start cymatix: %s", exc)
            log.info("Launcher will continue; use the Start button once the issue is fixed")

    for rt in lane_runtimes:
        if args.no_autostart:
            break
        try:
            # Always re-adopt a surviving child; only spawn when autostart.
            if not rt.supervisor.adopt() and rt.config.autostart:
                ensure_snapshot(rt)  # first start of a snapshot lane
                rt.supervisor.start()
        except AlreadyRunning:
            pass
        except Exception as exc:
            log.error("Failed to start lane %s: %s", rt.config.name, exc)

    try:
        plugins = get_plugins()
    except Exception:  # noqa: BLE001 - core must run without plugins
        log.warning("plugin discovery failed; continuing without plugins", exc_info=True)
        plugins = []
    plugin_services = PluginServiceSupervisor(plugins)
    plugin_services.start_all()  # exactly once, after the lanes are up
    plugin_services.run_in_thread()
    # Idempotent: covers tray/native quit paths that never call /api/shutdown.
    atexit.register(plugin_services.stop_all)

    app = create_app(
        store=store,
        supervisor=supervisor,
        collector=collector,
        plugins=plugins,
        plugin_services=plugin_services,
        observability=observability_sup,
        observability_install_pending=observability_install_pending,
        grafana_url=args.grafana_url,
        prometheus_url=args.prometheus_url,
        needs_db_selection=needs_db_selection,
        lanes=lane_runtimes,
        primary_lane=primary_lane,
        observability_control=observability_control,
        token=headless_token,
        local_only=_is_loopback_host(args.host),
        ready_info=(
            {"host": args.host, "port": headless_sock.getsockname()[1]}
            if headless_sock is not None else None
        ),
    )

    if headless_sock is not None:
        log.info("Headless sidecar mode on %s:%d", args.host,
                 headless_sock.getsockname()[1])
        parent_pid = _parent_pid_from_env(os.environ)
        if parent_pid is not None:
            threading.Thread(
                target=watch_parent, args=(parent_pid, app.state.shutdown_all),
                daemon=True, name="desktop-parent-watchdog",
            ).start()
        _run_headless(app, headless_sock)
        return 0

    url = f"http://{args.host}:{args.port}/"

    if args.tray and args.native:
        # Windows-only combined mode — see platform guard above.
        return _run_tray_native_combined(
            app, args.host, args.port, url, supervisor,
            grafana_url=args.grafana_url,
            prometheus_url=args.prometheus_url,
        )

    if args.tray:
        # Uvicorn in daemon thread, pystray on main.
        # pystray owns the process lifecycle — Quit from the tray menu
        # calls icon.stop() which unblocks this main thread; main() returns
        # and the daemon thread dies with the process.
        from .tray import CymatixTrayIcon

        server_thread = threading.Thread(
            target=_run_uvicorn,
            args=(app, args.host, args.port),
            daemon=True,
            name="launcher-uvicorn",
        )
        server_thread.start()
        _wait_for_port_bound(args.host, args.port)  # replaces 0.4s race

        # observability_sup was built + started above (BEFORE cymatix), so the
        # collector is already bound to :4317 when cymatix's OTLP exporter
        # dials on first metric push. Only the menu URLs need wiring here.
        if observability_sup is not None:
            if args.grafana_url is None:
                args.grafana_url = DEFAULT_GRAFANA_URL
            if args.prometheus_url is None:
                args.prometheus_url = DEFAULT_PROMETHEUS_URL

        tray_icon = CymatixTrayIcon(
            supervisor=supervisor,
            dashboard_url=url,
            grafana_url=args.grafana_url,
            prometheus_url=args.prometheus_url,
            headroom_supervisor=headroom_supervisor,
            headroom_dashboard_url=headroom_dashboard_url,
            observability_supervisor=observability_sup,
            install_pending=observability_install_pending,
            update_checker=update_checker,
            lanes=lane_runtimes,
            plugins=plugins,
        )

        # Surface the install-needed balloon if the build helper flagged it.
        if observability_install_pending:
            try:
                # Defer one tick so the icon is fully constructed.
                threading.Timer(1.0, tray_icon.notify_install_needed).start()
            except Exception:
                log.warning("install-needed balloon scheduling failed", exc_info=True)
        try:
            threading.Timer(2.0, tray_icon.notify_update_available).start()
        except Exception:
            log.warning("update balloon scheduling failed", exc_info=True)

        # Surface the hardware-fallback balloon (spec §6 third surface) —
        # fires once per (requested, active) state change. Mirrors the
        # install-pending balloon pattern above. Defer past notify_update
        # so balloons don't stack on top of each other on startup.
        try:
            threading.Timer(3.0, tray_icon.notify_hardware_fallback).start()
        except Exception:
            log.warning("hardware-fallback balloon scheduling failed", exc_info=True)

        log.info("Tray mode active — dashboard at %s", url)
        log.info("Click the tray icon to open the dashboard; Quit from its menu to exit.")
        tray_icon.run()  # blocks until Quit

        # Tray exited — shut down observability (Job Object would do this on
        # Windows even on hard exit, but the clean path is courteous).
        if observability_sup is not None:
            try:
                observability_sup.shutdown()
            except Exception:
                log.warning("ObservabilitySupervisor.shutdown failed", exc_info=True)
        return 0

    if args.native:
        # Start uvicorn in a background thread so pywebview can own the main thread.
        server_thread = threading.Thread(
            target=_run_uvicorn,
            args=(app, args.host, args.port),
            daemon=True,
            name="launcher-uvicorn",
        )
        server_thread.start()
        # Poll until uvicorn binds (replaces 0.4s race).
        _wait_for_port_bound(args.host, args.port)
        _open_ui(url, native=True)
    else:
        if not args.no_browser:
            # Browser tab opened just before uvicorn blocks the main thread.
            _schedule_open(url)
        _run_uvicorn(app, args.host, args.port)

    return 0


def _current_pid() -> int:
    import os
    return os.getpid()


def _run_tray_native_combined(
    app: FastAPI,
    host: str,
    port: int,
    url: str,
    supervisor: CymatixSupervisor,
    grafana_url: Optional[str] = None,
    prometheus_url: Optional[str] = None,
) -> int:
    """Close-to-tray mode: pywebview window + persistent tray icon.

    Windows-only (see _run_args guard). Threading model:

      - Main thread:        pywebview (WebView2 message pump)
      - Background thread:  uvicorn (daemon)
      - Background thread:  pystray (daemon, owns tray icon message pump)

    Window close behavior:
      - User clicks X → closing event returns False, window.hide()
      - Tray "Show Window" → window.show()
      - Tray "Hide to Tray" → window.hide()
      - Tray "Quit" → set flag, window.destroy() → closing returns True
                     → webview.start() returns → main() exits

    On quit, the daemon threads (uvicorn + pystray) are cleaned up
    automatically when the process exits. The tray icon.stop() is also
    called explicitly for good measure.
    """
    import webview  # type: ignore
    import pystray  # type: ignore
    from .tray import _build_icon_image

    log.info("Tray + native mode — pywebview on main, pystray detached")

    # ── background uvicorn ────────────────────────────────────────
    server_thread = threading.Thread(
        target=_run_uvicorn,
        args=(app, host, port),
        daemon=True,
        name="launcher-uvicorn",
    )
    server_thread.start()
    time.sleep(0.4)  # let uvicorn bind

    # ── shared state for the close-to-tray dance ──────────────────
    quitting = threading.Event()
    window_holder: list = [None]  # mutable holder shared between threads
    tray_holder: list = [None]

    def on_window_closing():
        """Hook for window.events.closing — intercept close, hide instead."""
        if quitting.is_set():
            return True  # allow close
        w = window_holder[0]
        if w is not None:
            try:
                w.hide()
            except Exception:
                log.warning("Hide-on-close failed", exc_info=True)
        return False  # cancel the close

    # ── tray menu action handlers ─────────────────────────────────
    def _show_window(icon, item):  # noqa: ARG001
        w = window_holder[0]
        if w is not None:
            try:
                w.show()
            except Exception:
                log.warning("Show window failed", exc_info=True)

    def _hide_window(icon, item):  # noqa: ARG001
        w = window_holder[0]
        if w is not None:
            try:
                w.hide()
            except Exception:
                log.warning("Hide window failed", exc_info=True)

    def _open_browser(icon, item):  # noqa: ARG001
        try:
            webbrowser.open(url)
        except Exception:
            log.warning("Open browser failed", exc_info=True)

    def _start_cymatix(icon, item):  # noqa: ARG001
        try:
            supervisor.start()
        except Exception:
            log.warning("Tray start failed", exc_info=True)

    def _restart_cymatix(icon, item):  # noqa: ARG001
        try:
            supervisor.restart(reason="manual restart from tray menu")
        except Exception:
            log.warning("Tray restart failed", exc_info=True)

    def _stop_cymatix(icon, item):  # noqa: ARG001
        try:
            supervisor.stop(reason="manual stop from tray menu")
        except Exception:
            log.warning("Tray stop failed", exc_info=True)

    def _quit_all(icon, item):  # noqa: ARG001
        log.info("Tray Quit — destroying window")
        quitting.set()

        # Only stop a cymatix this launcher spawned — adopted instances
        # (started outside the launcher) survive Quit.
        stop_on_quit(supervisor, reason="launcher quit from tray menu (native)")

        w = window_holder[0]
        if w is not None:
            try:
                w.destroy()
            except Exception:
                log.warning("Window destroy failed", exc_info=True)

        tray = tray_holder[0]
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                log.warning("Tray stop failed", exc_info=True)

    def _open_grafana(icon, item):  # noqa: ARG001
        if grafana_url:
            try:
                webbrowser.open(grafana_url)
            except Exception:
                log.warning("Open Grafana failed", exc_info=True)

    def _open_prometheus(icon, item):  # noqa: ARG001
        if prometheus_url:
            try:
                webbrowser.open(prometheus_url)
            except Exception:
                log.warning("Open Prometheus failed", exc_info=True)

    # ── build the tray menu ───────────────────────────────────────
    menu_items = [
        pystray.MenuItem("Show Window", _show_window, default=True),
        pystray.MenuItem("Hide to Tray", _hide_window),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open in Browser", _open_browser),
    ]
    if grafana_url:
        menu_items.append(pystray.MenuItem("Open Grafana", _open_grafana))
    if prometheus_url:
        menu_items.append(pystray.MenuItem("Open Prometheus", _open_prometheus))
    menu_items.extend([
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Start cymatix", _start_cymatix,
            enabled=lambda item: not supervisor.is_running(),  # noqa: ARG005
        ),
        pystray.MenuItem(
            "Restart cymatix", _restart_cymatix,
            enabled=lambda item: supervisor.is_running(),  # noqa: ARG005
        ),
        pystray.MenuItem(
            "Stop cymatix", _stop_cymatix,
            enabled=lambda item: supervisor.is_running(),  # noqa: ARG005
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", _quit_all),
    ])
    tray_menu = pystray.Menu(*menu_items)

    tray_icon = pystray.Icon(
        name="cymatix-launcher",
        icon=_build_icon_image(),
        title="Cymatix Launcher",
        menu=tray_menu,
    )
    tray_holder[0] = tray_icon

    # ── start pystray on a background thread ──────────────────────
    tray_thread = threading.Thread(
        target=tray_icon.run,
        daemon=True,
        name="launcher-tray",
    )
    tray_thread.start()

    # ── create the pywebview window on main thread ────────────────
    window = webview.create_window(
        "Cymatix Launcher",
        url,
        width=1000,
        height=720,
        resizable=True,
    )
    window_holder[0] = window

    # Hook closing BEFORE start so the first close attempt is intercepted.
    try:
        window.events.closing += on_window_closing
    except Exception:
        log.warning("Could not hook window.events.closing — close-to-tray disabled", exc_info=True)

    log.info("Combined mode active — dashboard at %s", url)
    log.info("Close the window to hide to tray; Quit from tray menu to exit.")

    webview.start()  # blocks until window.destroy() is called by _quit_all

    # Cleanup
    try:
        tray_icon.stop()
    except Exception:
        pass
    log.info("Combined mode: exited cleanly")
    return 0


def _schedule_open(url: str) -> None:
    """Fire a browser open after a short delay so uvicorn has time to bind."""
    def _worker() -> None:
        time.sleep(0.6)
        _open_ui(url, native=False)
    t = threading.Thread(target=_worker, daemon=True, name="launcher-browser-open")
    t.start()


def _wait_for_port_bound(host: str, port: int, timeout: float = 3.0) -> bool:
    """Poll until the uvicorn server binds the port, or timeout.

    Replaces `time.sleep(0.4)` (a race — the server may not yet have
    bound when the UI tries to connect). Returns True if the port is
    reachable, False on timeout. Keeps polling cheap (50ms gap).
    """
    import socket as _socket
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
                s.settimeout(0.1)
                s.connect((host, port))
            return True
        except (ConnectionRefusedError, OSError):
            time.sleep(0.05)
    log.warning("Port %s:%d did not bind within %.1fs — continuing anyway",
                host, port, timeout)
    return False


def _run_uvicorn(app: FastAPI, host: str, port: int) -> None:
    import uvicorn
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    sys.exit(main())
