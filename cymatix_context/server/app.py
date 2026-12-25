"""Cymatix Context Server -- The cell membrane.

A FastAPI HTTP sidecar that acts as an OpenAI-compatible proxy.
Clients point their model endpoint at this server instead of Ollama directly.
Context compression happens transparently in the proxy layer.

Endpoints:
    POST /v1/chat/completions  -- proxy (primary integration)
    POST /ingest               -- manual content ingestion
    POST /context              -- Continue HTTP context provider format
    GET  /stats                -- knowledge store and compression metrics
    GET  /health               -- compressor model and document count

App factory lives here; route modules are in sibling files under
``cymatix_context/server/``.
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, List, Optional

import uvicorn
from fastapi import FastAPI

from ..config import CymatixConfig, load_config
from ..context_manager import CymatixContextManager
from ..identity.registry import Registry
from ..vault import VaultManager

from .helpers import (
    _background_checkpoint,
    _background_registry_sweep,
    _background_sync,
    _background_wal_gauge,
    _register_vault_routes,
)
from .routes_context import setup_context_routes
from .routes_ingest import setup_ingest_routes
from .routes_admin import setup_admin_routes
from .security import SecurityRuntime, install_security_middleware
from .routes_registry import setup_registry_routes

log = logging.getLogger("cymatix.server")

# Hosts that keep the port same-machine-only. Anything else ("0.0.0.0",
# "::", a LAN IP, a hostname) exposes the HTTP surface to the network.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def create_app(
    config: Optional[CymatixConfig] = None,
    plugins: Optional[List[Any]] = None,
) -> FastAPI:
    """Factory -- creates the FastAPI app with a CymatixContextManager."""
    from ..bridge import AgentBridge

    if config is None:
        config = load_config()

    if plugins is None:
        if getattr(getattr(config, "plugins", None), "enabled", True):
            try:
                from ..plugins.loader import discover_plugins
                plugins = discover_plugins(config.plugins)
            except Exception:  # pragma: no cover - plugin discovery must not break core
                if getattr(getattr(config, "server", None), "require_auth", False):
                    raise
                log.warning("plugin discovery failed; continuing without plugins", exc_info=True)
                plugins = []
        else:
            plugins = []
        if getattr(config.plugins, "required", None):
            from ..plugins.loader import refuse_without_required
            refuse_without_required(config.plugins, plugins)

    security_runtime = SecurityRuntime(config, plugins=plugins)
    security_runtime.validate_startup()

    # ---- Hardware init MUST happen BEFORE any backend constructs. ----
    from ..hardware import init_from_config
    init_from_config(
        config_device=config.hardware.device,
        batch_size_overrides=config.hardware.batch_sizes,
        layer_devices={
            "rerank": config.hardware.rerank_device,
        },
    )

    # ---- Cost-visibility startup warning (W2-B) ----
    _cost_class = config.ribosome.cost_class
    if _cost_class == "api+paid":
        log.warning(
            "RIBOSOME PAID-API ACTIVE: backend=%s model=%s. Every "
            "ingest/replicate/rerank call hits a metered API. Flip "
            "[ribosome] enabled=false (or switch to backend=deberta) "
            "for non-metered operation.",
            config.ribosome.effective_backend,
            config.ribosome.active_model,
        )
    elif _cost_class == "disabled":
        log.info(
            "Ribosome disabled: configured enabled=%s backend=%s",
            config.ribosome.enabled,
            config.ribosome.backend,
        )
    else:
        log.info(
            "Ribosome cost_class=%s backend=%s model=%s",
            _cost_class, config.ribosome.effective_backend, config.ribosome.active_model,
        )

    # ---- Exposure startup warning (#351 decision 1) ----
    # Non-loopback bind + no admin token = the unauthenticated admin
    # surface (/admin/* incl. shutdown and swap-db) plus /ingest and
    # /consolidate are reachable by ANYONE on the network. Warning only —
    # the bind is honored unchanged (no behavior change, no refusal).
    _bind_host = (config.server.host or "").strip().lower()
    if (
        _bind_host not in _LOOPBACK_HOSTS
        and not config.server.admin_token
        and not security_runtime.auth_plugins
    ):
        log.warning(
            "NETWORK-EXPOSED ADMIN SURFACE: [server] host = %r binds beyond "
            "loopback while [server] admin_token is empty — /admin/* "
            "(including /admin/shutdown and /admin/swap-db), /ingest and "
            "/consolidate accept requests from anyone who can reach this "
            "port, with no authentication. Set [server] admin_token to "
            "demand 'Authorization: Bearer <token>' on those routes, or "
            "bind [server] host back to 127.0.0.1. See "
            "docs/config-reference.md ([server] security knobs, #351).",
            config.server.host,
        )

    cymatix = CymatixContextManager(config)

    # Per-store settings (sidecar next to the .db): Freeze opens the store
    # read-only and keeps sync off; a sync block overrides the global [sync]
    # for this store only. No sidecar = nothing changes.
    from ..store_settings import apply_to_sync_config, load_settings
    _store_settings = load_settings(config.genome.path)
    if _store_settings.frozen:
        cymatix.genome.read_only = True
        log.info("Store %s is frozen: read-only, sync off", config.genome.path)
    config.sync = apply_to_sync_config(config.sync, _store_settings)

    # W2-B: emit the compressor info-metric for dashboard visibility.
    try:
        from ..telemetry import ribosome_info_gauge
        ribosome_info_gauge().set(
            1,
            attributes={
                "backend": config.ribosome.effective_backend,
                "model": config.ribosome.active_model,
                "cost_class": _cost_class,
            },
        )
    except Exception:  # pragma: no cover - telemetry must not break startup
        pass

    # Bridge instantiated up here so the lifespan closure can capture it.
    bridge = AgentBridge(cymatix_base_url=f"http://127.0.0.1:{config.server.port}")

    # Session registry -- presence + attribution.
    registry = Registry(cymatix.genome)

    # Vault manager -- operator-facing markdown export.
    vault = VaultManager(config=config, genome=cymatix.genome)

    # Delta sync of tracked folders -- opt-in ([sync] enabled).
    sync_worker = None
    if config.sync.enabled:
        try:
            from ..sync import SyncWorker
            sync_worker = SyncWorker(cymatix, config.sync)
        except Exception:
            log.warning("sync worker setup failed; continuing without sync",
                        exc_info=True)

    # Background rebuild of existing .tagidx / .tantivy sidecars after writes.
    sidecar_refresher = None
    if (config.ingestion.build_sidecars_on_ingest
            and config.ingestion.sidecar_refresh_quiet_s > 0):
        from ..storage.sidecar_refresh import SidecarRefresher
        sidecar_refresher = SidecarRefresher(
            lambda: cymatix.genome,
            quiet_s=config.ingestion.sidecar_refresh_quiet_s,
            tantivy_schema=config.retrieval.tantivy_schema,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """
        Startup: stamp server_state=running so observer sessions know
            a restart completed (or this is the first launch).
        Shutdown: WAL checkpoint + stamp server_state=stopped as a
            fallback for clean shutdowns (Ctrl+C, OS shutdown).
            Does NOT run under kill -9 -- agents should call
            bridge.announce_restart BEFORE killing the process.
        """
        # Stamp "running" so observer sessions know a restart completed.
        try:
            bridge.write_signal("server_state", {
                "state": "running",
                "actor": "lifespan",
                "reason": None,
                "pid": os.getpid(),
                "expected_downtime_s": 0,
                "phase": "up",
            })
            log.info("Startup: server_state=running stamped (pid=%d)", os.getpid())
        except Exception:
            log.warning("Startup: failed to stamp server_state signal", exc_info=True)

        task = asyncio.create_task(_background_checkpoint(cymatix))
        sweep_task = asyncio.create_task(_background_registry_sweep(registry))
        wal_gauge_task = asyncio.create_task(_background_wal_gauge(cymatix))
        sync_task = (
            asyncio.create_task(_background_sync(sync_worker))
            if sync_worker is not None else None
        )
        if sidecar_refresher is not None:
            sidecar_refresher.start()

        # Vault export -- opt-in, off if config.vault.enabled=false.
        try:
            vault.start()
        except Exception:
            log.warning("vault.start failed; continuing without vault", exc_info=True)

        yield
        if sidecar_refresher is not None:
            sidecar_refresher.stop()
        task.cancel()
        sweep_task.cancel()
        wal_gauge_task.cancel()
        if sync_task is not None:
            sync_task.cancel()
        for _t in (task, sweep_task, wal_gauge_task, sync_task):
            if _t is None:
                continue
            try:
                await _t
            except asyncio.CancelledError:
                pass
        if sync_worker is not None:
            sync_worker.close()
        cymatix.genome.checkpoint("TRUNCATE")

        try:
            vault.stop()
        except Exception:
            log.warning("vault.stop failed", exc_info=True)

        try:
            app.state.packet_tracer.close()
        except Exception:
            log.warning("packet tracer close failed", exc_info=True)

        # Flush token counter so lifetime totals persist across restart.
        try:
            cymatix.token_counter.flush()
        except Exception:
            log.warning("Token counter flush failed during shutdown", exc_info=True)

        # Belt-and-suspenders: stamp "stopped" on clean shutdown.
        try:
            bridge.write_signal("server_state", {
                "state": "stopped",
                "actor": "lifespan",
                "reason": "clean shutdown",
                "pid": os.getpid(),
                "expected_downtime_s": 0,
                "phase": "shutting_down",
            })
        except Exception:
            log.warning("Shutdown: failed to stamp server_state signal", exc_info=True)

        log.info("Shutdown: final WAL checkpoint completed")

    from .. import __version__ as _pkg_version
    app = FastAPI(title="Cymatix Context Proxy", version=_pkg_version, lifespan=lifespan)
    from ..wire import wire_route_class
    app.router.route_class = wire_route_class(config.budget.wire_format)
    app.state.cymatix = cymatix  # Expose for testing
    app.state.bridge = bridge  # Expose for testing
    app.state.registry = registry  # Expose for testing
    app.state.vault = vault

    # OpenTelemetry init (off unless CYMATIX_OTEL_ENABLED=1 or [telemetry]
    # enabled=true; env wins over toml — see otel.resolve_telemetry_settings).
    try:
        from ..telemetry import setup_telemetry
        setup_telemetry(app, service_name="cymatix-context", config=config.telemetry)
    except Exception:
        log.debug("OTel setup failed", exc_info=True)

    # ---- Register all route modules ----
    # Packet trace (opt-in, issue #493): the tracer is built here so the
    # context routes (writer) and trace routes (reader) share it.
    from ..telemetry.trace import PacketTracer
    from .routes_trace import setup_trace_routes
    app.state.packet_tracer = PacketTracer.from_config(
        config, getattr(config.genome, "path", None),
    )

    if app.state.packet_tracer.enabled:
        try:  # background, non-blocking: primes the replay block
            app.state.packet_tracer.prime(cymatix.genome, config)
        except Exception:
            log.debug("trace replay prime failed", exc_info=True)

    setup_context_routes(app, cymatix=cymatix, config=config, registry=registry)
    setup_trace_routes(app, config=config)
    setup_ingest_routes(app, cymatix=cymatix, config=config, registry=registry)
    setup_registry_routes(app, cymatix=cymatix, config=config, registry=registry)
    setup_admin_routes(app, cymatix=cymatix, config=config, registry=registry, bridge=bridge)

    # Register vault endpoints (export, status, trace, pin/unpin).
    _register_vault_routes(app)

    from .routes_sync import setup_sync_routes
    app.state.sync_worker = sync_worker
    app.state.sidecar_refresher = sidecar_refresher
    setup_sync_routes(app, config=config, worker=sync_worker)

    app.state.security = security_runtime
    install_security_middleware(app, security_runtime, config)

    return app


# -- Entry point -------------------------------------------------------

def main():
    config = load_config()
    app = create_app(config)
    log.info("Cymatix Context Proxy starting on %s:%d", config.server.host, config.server.port)
    log.info("Upstream: %s", config.server.upstream)
    uvicorn.run(app, host=config.server.host, port=config.server.port)


# Module-level app object is intentionally NOT created here.
# Importing server.py must not open a database connection -- doing so breaks
# pytest collection in any environment where the knowledge store path doesn't exist
# (e.g. git worktrees, fresh clones, CI without a test knowledge store).
#
# For uvicorn, use the dedicated entry point instead:
#   uvicorn cymatix_context._asgi:app
# See cymatix_context/_asgi.py.
