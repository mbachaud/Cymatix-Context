"""Core HTTP security middleware and plugin hook runtime.

Default-inert in local-trust mode: when ``[server] require_auth = false``,
limits are 0, and no security plugins are loaded, request handling behaves
identically to pre-hardening local mode.

When ``require_auth = true`` or security/audit plugins are active, this module
enforces:
  - Fail-closed startup guard on non-loopback binds without auth.
  - Request ID propagation (``X-Request-Id``).
  - Request body size limits (``max_request_bytes`` -> 413).
  - Per-principal / per-IP sliding-window rate limits (``rate_limit_rpm`` -> 429).
  - Plugin authentication + fallback ``admin_token`` bearer check.
  - Plugin authorization (deny-by-default; plugin exceptions fail closed 503).
  - Retrieval ``QueryScope`` intersection attached to ``request.state.query_scope``.
  - Metadata-only ``AuditEvent`` dispatch to registered audit sinks.
"""

from __future__ import annotations

import hmac
import inspect
import ipaddress
import logging
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Any, Deque, Dict, Iterable, List, Optional, Tuple

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request

from ..plugins.api import AuditEvent, AuthzDecision, IngestDecision, Principal, QueryScope

log = logging.getLogger("cymatix.server.security")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_REQ_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


#: Org constraint for an authenticated principal that carries no org_id. It matches
#: no party's org and no trace-session prefix, so every org-scoped filter denies.
NO_ORG_SENTINEL = "\x00no-org"


def caller_org_constraint(principal: Optional[Principal]) -> Optional[str]:
    """The org that bounds what *principal* may list, read or write.

    ``None`` means unrestricted: no principal or an anonymous one (route auth
    decides; this is the default no-plugin server), or the global ``admin`` role.
    ``org_admin`` administers one org and is bounded to its own ``org_id``.
    An authenticated principal without an ``org_id`` fails closed with
    :data:`NO_ORG_SENTINEL` rather than seeing every org.
    """
    if principal is None or getattr(principal, "auth_method", "anonymous") == "anonymous":
        return None
    roles = set(getattr(principal, "roles", ()) or ())
    if "admin" in roles:
        return None
    return getattr(principal, "org_id", None) or NO_ORG_SENTINEL


class _SecurityError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def classify_route(method: str, path: str) -> str:
    """Map an HTTP method and path to a canonical RBAC/audit action name."""
    m = (method or "GET").upper()
    p = re.sub(r"/+", "/", path or "/").rstrip("/") or "/"

    if p == "/health" or p.startswith("/health/"):
        return "health.read"
    if p == "/stats":
        return "stats.read"
    if p.startswith("/metrics"):
        return "metrics.read"
    if p in ("/v1/chat/completions", "/context"):
        return "context.query"
    if p in ("/context/packet", "/context/refresh-plan", "/fingerprint"):
        return "context.packet"
    if p == "/context/expand":
        return "document.read"
    if p.startswith("/genes/") or p.startswith("/documents/"):
        return "document.read"
    if p.startswith("/debug/"):
        return "debug.read"
    if p == "/ingest":
        return "ingest.write"
    if p == "/consolidate":
        return "consolidate.write"
    if p == "/sessions" or (p.startswith("/sessions/") and m == "GET"):
        return "session.read"
    if p.startswith("/sessions/") or p == "/hitl/emit":
        return "session.write"
    if p.startswith("/session/") and p.endswith("/manifest"):
        return "session.read"
    if p == "/hitl/recent":
        return "session.read"
    if p == "/replicas":
        return "replica.read"
    if p.startswith("/replicas/"):
        return "replica.admin"
    if p == "/bridge/status":
        return "bridge.read"
    if p.startswith("/bridge/"):
        return "bridge.write"
    if p == "/vault/status":
        return "vault.read"
    if p == "/export/obsidian" or p.startswith("/vault/"):
        return "vault.write"
    if p == "/sync/status":
        return "sync.read"
    if p.startswith("/sync/"):
        return "sync.admin"
    if p.startswith("/trace/"):
        return "trace.read" if m == "GET" else "trace.write"
    if p == "/admin/swap-db":
        return "admin.swap_db"
    if p in ("/admin/shutdown", "/admin/announce_restart"):
        return "admin.shutdown"
    if p == "/admin/genes/tombstone":
        return "admin.tombstone"
    if p.startswith("/admin/"):
        return "admin.read" if m in ("GET", "HEAD") else "admin.write"
    if p.startswith("/plugins/"):
        parts = p.split("/")
        pname = parts[2] if len(parts) > 2 else "unknown"
        return f"plugin.{pname}"
    return "api.read" if m in ("GET", "HEAD") else "api.write"


class _SlidingWindowLimiter:
    """Thread-safe 60-second sliding-window rate limiter with bounded buckets."""

    def __init__(self, rpm: int, window_s: float = 60.0, max_buckets: int = 10000) -> None:
        self.rpm = max(1, int(rpm))
        self.window_s = window_s
        self.max_buckets = max(64, int(max_buckets))
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)

    def _evict_expired(self, cutoff: float) -> None:
        stale = [k for k, q in self._buckets.items() if not q or q[-1] <= cutoff]
        for k in stale:
            del self._buckets[k]
        while len(self._buckets) >= self.max_buckets:
            oldest_key = next(iter(self._buckets))
            del self._buckets[oldest_key]

    def is_limited(self, key: str, now: Optional[float] = None) -> Tuple[bool, int]:
        """Read-only check whether ``key`` has already exhausted the current window."""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_s
        with self._lock:
            q = self._buckets.get(key)
            if not q:
                return False, 0
            while q and q[0] <= cutoff:
                q.popleft()
            if not q:
                del self._buckets[key]
                return False, 0
            if len(q) >= self.rpm:
                retry_after = max(1, int(self.window_s - (ts - q[0])) + 1)
                return True, retry_after
            return False, 0

    def allow(self, key: str, now: Optional[float] = None) -> Tuple[bool, int]:
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_s
        with self._lock:
            if key not in self._buckets and len(self._buckets) > 1024:
                self._evict_expired(cutoff)
            q = self._buckets[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.rpm:
                retry_after = max(1, int(self.window_s - (ts - q[0])) + 1)
                return False, retry_after
            q.append(ts)
            return True, 0


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def _unwrap_plugins(plugins: Optional[Iterable[Any]]) -> List[Any]:
    out: List[Any] = []
    for item in plugins or ():
        if item is None:
            continue
        if hasattr(item, "obj"):
            if getattr(item, "status", "loaded") != "loaded":
                continue
            candidate = getattr(item, "obj", None)
        else:
            candidate = item
        if candidate is not None and bool(getattr(candidate, "security_enabled", True)):
            out.append(candidate)
    return out


class SecurityRuntime:
    """Coordinates plugin security hooks, core enforcement, and audit dispatch."""

    def __init__(self, config: Any, plugins: Optional[Iterable[Any]] = None) -> None:
        self.config = config
        self.plugins = _unwrap_plugins(plugins)
        self.auth_plugins = [p for p in self.plugins if callable(getattr(p, "authenticate", None))]
        self.authz_plugins = [p for p in self.plugins if callable(getattr(p, "authorize", None))]
        self.scope_plugins = [p for p in self.plugins if callable(getattr(p, "retrieval_scope", None))]
        self.ingest_plugins = [p for p in self.plugins if callable(getattr(p, "ingest_policy", None))]
        self.audit_plugins = [p for p in self.plugins if callable(getattr(p, "on_audit_event", None))]
        self.route_plugins = [p for p in self.plugins if callable(getattr(p, "server_routes", None))]
        self.route_classifiers = [p for p in self.plugins if callable(getattr(p, "classify_route", None))]

        rpm = int(getattr(config.server, "rate_limit_rpm", 0) or 0)
        self._limiter = _SlidingWindowLimiter(rpm) if rpm > 0 else None
        self._auth_fail_limiter = _SlidingWindowLimiter(rpm) if rpm > 0 else None

    def classify_request_route(self, method: str, path: str) -> str:
        norm_path = re.sub(r"/+", "/", path or "/").rstrip("/") or "/"
        for plugin in self.route_classifiers:
            try:
                override = plugin.classify_route(method, norm_path)
                if isinstance(override, str) and override:
                    return override
            except Exception:
                log.warning(
                    "classify_route plugin %s failed; falling back to core",
                    getattr(plugin, "name", type(plugin).__name__),
                    exc_info=True,
                )
        return classify_route(method, norm_path)

    @property
    def controls_access(self) -> bool:
        """Whether who is asking can change what they may see.

        The middleware enforces each of these on its own, so any one of them
        is enough; ``require_auth`` alone is not the test.
        """
        return bool(
            getattr(self.config.server, "require_auth", False)
            or self.auth_plugins
            or self.authz_plugins
            or self.scope_plugins
        )

    @property
    def active(self) -> bool:
        srv = self.config.server
        return bool(
            getattr(srv, "require_auth", False)
            or int(getattr(srv, "max_request_bytes", 0) or 0) > 0
            or self._limiter is not None
            or self.auth_plugins
            or self.authz_plugins
            or self.scope_plugins
            or self.audit_plugins
        )

    def validate_startup(self) -> None:
        """Fail closed when require_auth is on and non-loopback bind lacks auth."""
        srv = self.config.server
        if not getattr(srv, "require_auth", False):
            return
        bind_host = (getattr(srv, "host", "") or "").strip().lower()
        has_token = bool(getattr(srv, "admin_token", ""))
        if bind_host not in _LOOPBACK_HOSTS and not has_token and not self.auth_plugins:
            raise RuntimeError(
                "Refusing insecure non-loopback startup with [server] require_auth=true "
                "and neither [server] admin_token nor an authentication plugin configured."
            )

    async def authenticate_request(self, request: Request) -> Optional[Principal]:
        for plugin in self.auth_plugins:
            try:
                principal = await _maybe_await(plugin.authenticate(request))
            except Exception as exc:
                log.warning(
                    "Auth plugin %s raised error; failing closed",
                    getattr(plugin, "name", type(plugin).__name__),
                    exc_info=True,
                )
                raise _SecurityError(503, "Authentication service unavailable") from exc
            if principal is not None:
                return principal

        token = getattr(self.config.server, "admin_token", "") or ""
        if token:
            supplied = request.headers.get("authorization", "")
            expected = f"Bearer {token}"
            if supplied and hmac.compare_digest(
                supplied.encode("utf-8"), expected.encode("utf-8")
            ):
                return Principal(
                    subject="admin_token",
                    roles=("admin", "org_admin"),
                    scopes=("*",),
                    auth_method="bearer_admin",
                )
        return None

    async def authorize_request(
        self,
        principal: Optional[Principal],
        action: str,
        resource: Dict[str, Any],
    ) -> AuthzDecision:
        if not self.authz_plugins:
            return AuthzDecision(allowed=True)

        for plugin in self.authz_plugins:
            try:
                decision = await _maybe_await(plugin.authorize(principal, action, resource))
            except Exception as exc:
                log.warning(
                    "Authz plugin %s raised error; failing closed",
                    getattr(plugin, "name", type(plugin).__name__),
                    exc_info=True,
                )
                raise _SecurityError(503, "Authorization service unavailable") from exc
            if decision is None:
                return AuthzDecision(allowed=False, reason="Authorization denied", status_code=403)
            if not decision.allowed:
                return decision
        return AuthzDecision(allowed=True)

    async def resolve_query_scope(
        self,
        principal: Optional[Principal],
        request_meta: Dict[str, Any],
    ) -> Optional[QueryScope]:
        if not self.scope_plugins:
            return None
        combined: Optional[QueryScope] = None
        for plugin in self.scope_plugins:
            try:
                scope = await _maybe_await(plugin.retrieval_scope(principal, request_meta))
            except Exception as exc:
                log.warning(
                    "Retrieval scope plugin %s raised error; failing closed",
                    getattr(plugin, "name", type(plugin).__name__),
                    exc_info=True,
                )
                raise _SecurityError(503, "Retrieval scope unavailable") from exc
            if scope is not None:
                combined = scope if combined is None else combined.intersect(scope)
        return combined

    def evaluate_ingest_policy(
        self,
        content: str,
        content_type: str,
        metadata: Optional[Dict[str, Any]],
        principal: Optional[Principal],
    ) -> IngestDecision:
        if not self.ingest_plugins:
            return IngestDecision(allowed=True)
        current_content = content
        merged_patch: Dict[str, Any] = {}
        current_meta = dict(metadata or {})
        for plugin in self.ingest_plugins:
            try:
                decision = plugin.ingest_policy(
                    current_content, content_type, current_meta, principal
                )
            except Exception:
                log.warning(
                    "Ingest policy plugin %s raised error; failing closed",
                    getattr(plugin, "name", type(plugin).__name__),
                    exc_info=True,
                )
                return IngestDecision(allowed=False, reason="Ingest policy check failed")
            if decision is None or not decision.allowed:
                reason = decision.reason if decision is not None and decision.reason else "Blocked by ingest policy"
                return IngestDecision(allowed=False, reason=reason)
            if decision.content is not None:
                current_content = decision.content
            if decision.metadata_patch:
                merged_patch.update(decision.metadata_patch)
                current_meta.update(decision.metadata_patch)
        return IngestDecision(
            allowed=True,
            content=current_content if current_content != content else None,
            metadata_patch=merged_patch,
        )

    def emit_audit_event(self, event: AuditEvent) -> None:
        for plugin in self.audit_plugins:
            try:
                plugin.on_audit_event(event)
            except Exception:
                log.warning(
                    "Audit sink plugin %s failed",
                    getattr(plugin, "name", type(plugin).__name__),
                    exc_info=True,
                )


def _resolve_client_ip(request: Request, trust_proxy: bool) -> Optional[str]:
    peer = request.client.host if request.client else None
    if trust_proxy and peer in (_LOOPBACK_HOSTS | {"testclient"}):
        # The client can send lines of its own; the proxy's comes last.
        lines = request.headers.getlist("x-forwarded-for")
        rightmost = lines[-1].rsplit(",", 1)[-1].strip() if lines else ""
        try:
            return str(ipaddress.ip_address(rightmost))
        except ValueError:
            pass
    return peer


def _resolve_request_id(request: Request) -> str:
    raw = (request.headers.get("x-request-id") or "").strip()
    if raw and _REQ_ID_RE.match(raw):
        return raw
    return uuid.uuid4().hex


class _PayloadTooLarge(Exception):
    pass


class _SecurityASGIMiddleware:
    """ASGI middleware enforcing limits, AuthN, AuthZ, QueryScope, and Audit."""

    def __init__(self, app: Any, runtime: SecurityRuntime, config: Any) -> None:
        self.app = app
        self.runtime = runtime
        self.config = config

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        request = Request(scope)
        method = scope.get("method", "GET").upper()
        path = re.sub(r"/+", "/", scope.get("path", "/")).rstrip("/") or "/"
        action = self.runtime.classify_request_route(method, path)
        req_id = _resolve_request_id(request)
        trust_proxy = bool(getattr(self.config.server, "trust_proxy_headers", False))
        client_ip = _resolve_client_ip(request, trust_proxy)

        state["request_id"] = req_id
        state["principal"] = None
        state["query_scope"] = None
        state["audit_resource_ids"] = ()
        state["audit_reason"] = None

        status_holder = {"status": 500, "started": False}

        async def _send_with_request_id(message: Dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status_holder["started"] = True
                status_holder["status"] = int(message.get("status", 200))
                headers = list(message.get("headers") or [])
                has_rid = any(k.lower() == b"x-request-id" for k, _ in headers)
                if not has_rid:
                    headers.append((b"x-request-id", req_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        async def _reply_json(status: int, payload: Dict[str, Any], extra_headers: Optional[Dict[str, str]] = None, *, outcome: str = "deny", reason: Optional[str] = None, principal: Optional[Principal] = None) -> None:
            resp = JSONResponse(payload, status_code=status, headers=extra_headers)
            resp.headers.setdefault("X-Request-Id", req_id)
            await resp(scope, receive, _send_with_request_id)
            self._emit_audit(
                action=action,
                outcome=outcome,
                method=method,
                path=path,
                status_code=status,
                principal=principal,
                request_id=req_id,
                client_ip=client_ip,
                resource_ids=tuple(state.get("audit_resource_ids") or ()),
                reason=reason,
            )

        # 1. Body size guard (Content-Length + streaming byte counter).
        max_bytes = int(getattr(self.config.server, "max_request_bytes", 0) or 0)
        if max_bytes > 0:
            raw_cl = request.headers.get("content-length")
            if raw_cl is not None:
                try:
                    cl_val = int(raw_cl)
                except ValueError:
                    await _reply_json(400, {"error": "Invalid Content-Length"}, reason="invalid_content_length")
                    return
                if cl_val > max_bytes:
                    await _reply_json(413, {"error": "Request body too large"}, reason="body_too_large")
                    return

        # 2. Pre-auth IP abuse throttle + Authentication.
        # /health tells a right token from a wrong one, so a request that brings
        # one counts there as anywhere else. Any other request to it is a probe:
        # nobody is signed in, whatever else a plugin might recognise in it.
        require_auth = bool(getattr(self.config.server, "require_auth", False))
        enforce_auth = require_auth or bool(self.runtime.auth_plugins)
        is_probe = path == "/health" and not (enforce_auth and request.headers.get("authorization"))
        if self.runtime._auth_fail_limiter is not None and not is_probe:
            pre_limited, pre_retry = self.runtime._auth_fail_limiter.is_limited(f"ip:{client_ip or 'unknown'}")
            if pre_limited:
                await _reply_json(
                    429,
                    {"error": "Rate limit exceeded"},
                    extra_headers={"Retry-After": str(pre_retry)},
                    reason="rate_limited",
                )
                return

        principal: Optional[Principal] = None
        if enforce_auth and not is_probe:
            try:
                principal = await self.runtime.authenticate_request(request)
            except _SecurityError as exc:
                await _reply_json(exc.status_code, {"error": exc.detail}, outcome="error", reason=exc.detail)
                return
            state["principal"] = principal
            if principal is None and self.runtime._auth_fail_limiter is not None and not is_probe:
                self.runtime._auth_fail_limiter.allow(f"ip:{client_ip or 'unknown'}")

        # 3. Rate limiting (per principal subject when authenticated, else client IP).
        if self.runtime._limiter is not None and path != "/health":
            rate_key = f"sub:{principal.subject}" if principal is not None else f"ip:{client_ip or 'unknown'}"
            allowed, retry_after = self.runtime._limiter.allow(rate_key)
            if not allowed:
                await _reply_json(
                    429,
                    {"error": "Rate limit exceeded"},
                    extra_headers={"Retry-After": str(retry_after)},
                    reason="rate_limited",
                    principal=principal,
                )
                return

        # 4. Require authentication on all routes except /health when enforce_auth is active.
        is_public_health = path == "/health"
        if enforce_auth and principal is None and not is_public_health:
            await _reply_json(
                401,
                {"error": "Authentication required"},
                extra_headers={"WWW-Authenticate": "Bearer"},
                reason="unauthenticated",
            )
            return

        # 5. Plugin Authorization (skipped only for unauthenticated /health probe).
        if self.runtime.authz_plugins and not (is_public_health and principal is None):
            resource = {"path": path, "method": method, "action": action}
            try:
                decision = await self.runtime.authorize_request(principal, action, resource)
            except _SecurityError as exc:
                await _reply_json(
                    exc.status_code, {"error": exc.detail},
                    outcome="error", reason=exc.detail, principal=principal,
                )
                return
            if not decision.allowed:
                await _reply_json(
                    decision.status_code,
                    {"error": decision.reason or "Forbidden"},
                    reason=decision.reason or "forbidden",
                    principal=principal,
                )
                return

        # 6. Retrieval scope resolution.
        if self.runtime.scope_plugins and not (is_public_health and principal is None):
            try:
                q_scope = await self.runtime.resolve_query_scope(
                    principal, {"path": path, "method": method, "action": action}
                )
            except _SecurityError as exc:
                await _reply_json(
                    exc.status_code, {"error": exc.detail},
                    outcome="error", reason=exc.detail, principal=principal,
                )
                return
            state["query_scope"] = q_scope

        # 7. Streaming-safe body size wrapper if max_bytes > 0.
        effective_receive = receive
        if max_bytes > 0:
            total_read = 0

            async def _capped_receive() -> Dict[str, Any]:
                nonlocal total_read
                msg = await receive()
                if msg.get("type") == "http.request":
                    total_read += len(msg.get("body") or b"")
                    if total_read > max_bytes:
                        raise _PayloadTooLarge()
                return msg

            effective_receive = _capped_receive

        # 8. Execute downstream app & emit audit event on completion.
        try:
            await self.app(scope, effective_receive, _send_with_request_id)
        except _PayloadTooLarge:
            if not status_holder["started"]:
                await _reply_json(
                    413,
                    {"error": "Request body too large"},
                    reason="body_too_large",
                    principal=principal,
                )
            return
        except Exception as exc:
            self._emit_audit(
                action=action,
                outcome="error",
                method=method,
                path=path,
                status_code=500,
                principal=principal,
                request_id=req_id,
                client_ip=client_ip,
                resource_ids=tuple(state.get("audit_resource_ids") or ()),
                reason=type(exc).__name__,
            )
            raise

        status_code = status_holder["status"]
        outcome = "allow" if status_code < 400 else ("deny" if status_code in (401, 403, 429) else "error")
        self._emit_audit(
            action=action,
            outcome=outcome,
            method=method,
            path=path,
            status_code=status_code,
            principal=principal,
            request_id=req_id,
            client_ip=client_ip,
            resource_ids=tuple(state.get("audit_resource_ids") or ()),
            reason=state.get("audit_reason"),
        )

    def _emit_audit(
        self,
        *,
        action: str,
        outcome: str,
        method: str,
        path: str,
        status_code: int,
        principal: Optional[Principal],
        request_id: str,
        client_ip: Optional[str],
        resource_ids: Tuple[str, ...],
        reason: Optional[str],
    ) -> None:
        if not self.runtime.audit_plugins:
            return
        evt = AuditEvent(
            event_id=uuid.uuid4().hex,
            ts=time.time(),
            action=action,
            outcome=outcome,
            method=method,
            path=path,
            status_code=status_code,
            principal_subject=principal.subject if principal is not None else None,
            org_id=principal.org_id if principal is not None else None,
            party_id=principal.party_id if principal is not None else None,
            agent_id=principal.agent_id if principal is not None else None,
            auth_method=principal.auth_method if principal is not None else None,
            request_id=request_id,
            client_ip=client_ip,
            resource_ids=tuple(str(r) for r in resource_ids if r is not None),
            reason=reason,
        )
        self.runtime.emit_audit_event(evt)


def install_security_middleware(app: FastAPI, runtime: SecurityRuntime, config: Any) -> None:
    """Mount plugin server routes and install ASGI security/CORS/Host middleware."""
    app_context = {
        "app": app,
        "config": config,
        "cymatix": getattr(app.state, "cymatix", None),
        "registry": getattr(app.state, "registry", None),
        "bridge": getattr(app.state, "bridge", None),
        "security": runtime,
    }
    for plugin in runtime.route_plugins:
        try:
            router = plugin.server_routes(app_context)
            if router is not None:
                app.include_router(router)
        except Exception:
            if getattr(config.server, "require_auth", False):
                raise
            log.warning(
                "Plugin %s server_routes() failed; skipping its server routes",
                getattr(plugin, "name", type(plugin).__name__),
                exc_info=True,
            )

    if runtime.active:
        app.add_middleware(_SecurityASGIMiddleware, runtime=runtime, config=config)

    cors_origins = list(getattr(config.server, "cors_allowed_origins", []) or [])
    if cors_origins:
        has_wildcard = "*" in cors_origins
        if has_wildcard and getattr(config.server, "require_auth", False):
            raise RuntimeError(
                "Refusing wildcard cors_allowed_origins=['*'] when [server] require_auth=true."
            )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=not has_wildcard,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    trusted_hosts = list(getattr(config.server, "trusted_hosts", []) or [])
    if trusted_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts)
