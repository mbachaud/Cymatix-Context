"""Tests for core OSS enterprise/security extension seams and HTTP hardening."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from cymatix_context.config import (
    GenomeConfig,
    PluginsConfig,
    RibosomeConfig,
    ServerConfig,
)
from cymatix_context.plugins.api import (
    AuditEvent,
    AuthzDecision,
    IngestDecision,
    Principal,
    QueryScope,
)
from cymatix_context.schemas import ChromatinState, Gene, PromoterTags
from cymatix_context.server import create_app
from cymatix_context.sharding import ShardedGenomeAdapter
from cymatix_context.shard_router import ShardRouter

from tests.conftest import MockCompressorBackend, make_cymatix_config


def _make_plugin_client(config=None, plugins=None) -> TestClient:
    cfg = config if config is not None else make_cymatix_config()
    app = create_app(cfg, plugins=plugins if plugins is not None else [])
    app.state.cymatix.ribosome.backend = MockCompressorBackend()
    return TestClient(app)


def _seed_gene(genome, registry, *, gene_id: str, text: str, domain: str,
               org_id: Optional[str] = None, party_id: Optional[str] = None,
               acl_tags: Optional[List[str]] = None) -> None:
    meta: Dict[str, Any] = {"path": f"{org_id or 'unattr'}/{gene_id}.md"}
    if acl_tags is not None:
        meta["acl_tags"] = acl_tags
    gene = Gene(
        gene_id=gene_id,
        content=text,
        complement=text[:80],
        codons=[],
        promoter=PromoterTags(
            domains=[domain],
            entities=[domain],
            intent="reference",
            summary=text[:60],
            metadata=meta,
        ),
        chromatin=ChromatinState.EUCHROMATIN,
        source_id=meta["path"],
    )
    genome.upsert_doc(gene)
    if org_id or party_id:
        if org_id:
            registry.local_org(org_id)
        eff_party = party_id or f"{org_id}-host"
        registry.attribute_gene(
            gene_id=gene_id,
            party_id=eff_party,
            org_id=org_id,
        )


class _MockSecurityPlugin:
    name = "mock-sec"
    version = "1.0.0"
    requires_core = ">=0.12.0"

    def __init__(
        self,
        *,
        fail_auth: bool = False,
        fail_authz: bool = False,
        deny_actions: Optional[set[str]] = None,
        redact_secret: bool = False,
        block_secret: bool = False,
    ) -> None:
        self.fail_auth = fail_auth
        self.fail_authz = fail_authz
        self.deny_actions = deny_actions or set()
        self.redact_secret = redact_secret
        self.block_secret = block_secret
        self.events: List[AuditEvent] = []

    def authenticate(self, request):
        if self.fail_auth:
            raise RuntimeError("auth backend down")
        auth = request.headers.get("authorization", "")
        if auth == "Bearer alice-orgA":
            return Principal(
                subject="alice",
                org_id="org-a",
                party_id="party-a",
                roles=("member",),
                auth_method="bearer",
            )
        if auth == "Bearer bob-orgB":
            return Principal(
                subject="bob",
                org_id="org-b",
                party_id="party-b",
                roles=("member",),
                auth_method="bearer",
            )
        if auth == "Bearer admin-orgA":
            return Principal(
                subject="admin-a",
                org_id="org-a",
                party_id="party-a",
                roles=("admin",),
                auth_method="bearer",
            )
        if auth == "Bearer orgadmin-orgA":
            return Principal(
                subject="orgadmin-a",
                org_id="org-a",
                party_id="party-a",
                roles=("org_admin",),
                auth_method="bearer",
            )
        if auth == "Bearer default-org":
            return Principal(subject="dee", org_id="default", party_id="party-d",
                             roles=("member",), auth_method="bearer")
        if auth == "Bearer noorg":
            return Principal(subject="drifter", roles=("member",), auth_method="bearer")
        return None

    def authorize(self, principal, action, resource):
        if self.fail_authz:
            raise RuntimeError("authz policy crashed")
        if principal is None:
            return AuthzDecision(allowed=False, reason="unauthenticated", status_code=401)
        if action in self.deny_actions:
            return AuthzDecision(allowed=False, reason=f"action {action} denied", status_code=403)
        if action.startswith("admin.") and "admin" not in principal.roles:
            return AuthzDecision(allowed=False, reason="admin role required", status_code=403)
        return AuthzDecision(allowed=True)

    def retrieval_scope(self, principal, request_meta):
        if principal is None:
            return QueryScope(allow_unattributed=False, deny_all=True)
        return QueryScope(
            org_id=principal.org_id,
            allow_unattributed=False,
        )

    def ingest_policy(self, content, content_type, metadata, principal):
        if self.block_secret and "TOPSECRET" in content:
            return IngestDecision(allowed=False, reason="secret detected")
        if self.redact_secret and "SECRET_VAL" in content:
            return IngestDecision(
                allowed=True,
                content=content.replace("SECRET_VAL", "[REDACTED]"),
                metadata_patch={"redacted": True, "acl_tags": ["internal"]},
            )
        return IngestDecision(allowed=True)

    def on_audit_event(self, event: AuditEvent) -> None:
        self.events.append(event)

    def server_routes(self, app_context):
        router = APIRouter(prefix="/enterprise")

        @router.get("/ping")
        def ping():
            return {"ok": True}

        return router


class TestQueryScopeAlgebra:
    def test_intersect_narrows_and_conflicts_fail_closed(self):
        s1 = QueryScope(org_id="org-a", allowed_acl_tags=("eng", "pub"), allow_unattributed=True)
        s2 = QueryScope(party_id="p1", allowed_acl_tags=("eng", "fin"), allow_unattributed=False, denied_source_kinds=("log",))
        merged = s1.intersect(s2)
        assert merged.org_id == "org-a"
        assert merged.party_id == "p1"
        assert merged.allowed_acl_tags == ("eng",)
        assert merged.allow_unattributed is False
        assert merged.denied_source_kinds == ("log",)
        assert not merged.deny_all

        conflict = QueryScope(org_id="org-a").intersect(QueryScope(org_id="org-b"))
        assert conflict.deny_all is True
        assert conflict.allow_unattributed is False


class TestCoreServerSecurityBasics:
    def test_default_inert_without_plugins(self):
        client = _make_plugin_client()
        assert client.get("/stats").status_code == 200
        assert client.post("/admin/refresh").status_code == 200

    def test_require_auth_refuses_insecure_non_loopback_startup(self):
        cfg = make_cymatix_config(
            server=ServerConfig(host="0.0.0.0", upstream="http://localhost:11434", require_auth=True),
        )
        with pytest.raises(RuntimeError, match="require_auth=true"):
            create_app(cfg, plugins=[])

    def test_require_auth_enforces_401_across_routes_except_health(self):
        cfg = make_cymatix_config(
            server=ServerConfig(
                upstream="http://localhost:11434",
                require_auth=True,
                admin_token="top-bearer",
            ),
        )
        client = _make_plugin_client(cfg, plugins=[])
        assert client.get("/health").status_code == 200
        for method, path in (
            ("GET", "/stats"),
            ("POST", "/context"),
            ("POST", "/context/packet"),
            ("GET", "/genes/missing"),
            ("GET", "/debug/preview?query=test"),
            ("GET", "/sessions"),
            ("POST", "/admin/refresh"),
        ):
            r = client.request(method, path)
            assert r.status_code == 401, f"{method} {path} returned {r.status_code}"

        hdrs = {"Authorization": "Bearer top-bearer"}
        assert client.get("/stats", headers=hdrs).status_code == 200
        assert client.post("/admin/refresh", headers=hdrs).status_code == 200

    def test_max_request_bytes_and_rate_limit(self):
        cfg = make_cymatix_config(
            server=ServerConfig(
                upstream="http://localhost:11434",
                max_request_bytes=64,
                rate_limit_rpm=2,
            ),
        )
        client = _make_plugin_client(cfg, plugins=[])
        big = client.post("/context", json={"query": "x" * 200})
        assert big.status_code == 413

        assert client.get("/stats").status_code == 200
        assert client.get("/stats").status_code == 200
        limited = client.get("/stats")
        assert limited.status_code == 429
        assert "retry-after" in {k.lower() for k in limited.headers.keys()}

    def test_cors_and_trusted_hosts(self):
        cfg = make_cymatix_config(
            server=ServerConfig(
                upstream="http://localhost:11434",
                cors_allowed_origins=["https://app.cymatix.tech"],
                trusted_hosts=["api.cymatix.tech", "testserver"],
            ),
        )
        client = _make_plugin_client(cfg, plugins=[])
        ok = client.get("/health", headers={"Host": "api.cymatix.tech", "Origin": "https://app.cymatix.tech"})
        assert ok.status_code == 200
        assert ok.headers.get("access-control-allow-origin") == "https://app.cymatix.tech"

        bad_host = client.get("/health", headers={"Host": "evil.example"})
        assert bad_host.status_code == 400


class TestPluginSecurityHooksAndIsolation:
    def test_fail_closed_when_auth_or_authz_plugin_raises(self):
        c_auth = _make_plugin_client(plugins=[_MockSecurityPlugin(fail_auth=True)])
        assert c_auth.get("/stats", headers={"Authorization": "Bearer alice-orgA"}).status_code == 503

        c_authz = _make_plugin_client(plugins=[_MockSecurityPlugin(fail_authz=True)])
        assert c_authz.get("/stats", headers={"Authorization": "Bearer alice-orgA"}).status_code == 503

    def test_cross_org_isolation_and_audit_and_ingest_policy(self):
        plugin = _MockSecurityPlugin(redact_secret=True, block_secret=True)
        cfg = make_cymatix_config(
            server=ServerConfig(upstream="http://localhost:11434", admin_token="static-admin"),
        )
        client = _make_plugin_client(cfg, plugins=[plugin])
        genome = client.app.state.cymatix.genome
        registry = client.app.state.registry

        _seed_gene(genome, registry, gene_id="g_org_a", text="alpha secret roadmap for orgA", domain="roadmap", org_id="org-a", party_id="party-a")
        _seed_gene(genome, registry, gene_id="g_org_b", text="beta secret roadmap for orgB", domain="roadmap", org_id="org-b", party_id="party-b")
        _seed_gene(genome, registry, gene_id="g_unattr", text="legacy unattributed roadmap", domain="roadmap")

        alice = {"Authorization": "Bearer alice-orgA"}
        bob = {"Authorization": "Bearer bob-orgB"}
        admin_a = {"Authorization": "Bearer admin-orgA"}

        # Custom plugin route mounted & protected
        assert client.get("/enterprise/ping").status_code == 401
        assert client.get("/enterprise/ping", headers=alice).status_code == 200

        # Non-admin denied /admin/refresh; admin-orgA allowed WITHOUT static admin_token
        assert client.post("/admin/refresh", headers=alice).status_code == 403
        assert client.post("/admin/refresh", headers=admin_a).status_code == 200

        # Cross-org isolation on /genes/{id} & /documents/{id}
        assert client.get("/genes/g_org_a", headers=alice).status_code == 200
        assert client.get("/genes/g_org_b", headers=alice).status_code == 404
        assert client.get("/documents/g_unattr", headers=alice).status_code == 404
        assert client.get("/genes/g_org_b", headers=bob).status_code == 200

        # Cross-org isolation on /context (even if client tries to spoof party_id)
        ctx_a = client.post(
            "/context",
            headers=alice,
            json={"query": "roadmap", "party_id": "party-b", "ignore_delivered": True},
        )
        assert ctx_a.status_code == 200
        body_a = ctx_a.json()[0]
        assert "alpha secret roadmap" in body_a["content"]
        assert "beta secret roadmap" not in body_a["content"]
        assert "legacy unattributed" not in body_a["content"]

        # Cross-org isolation on /context/packet and /debug/preview
        pkt_b = client.post("/context/packet", headers=bob, json={"query": "roadmap", "include_raw": True})
        assert pkt_b.status_code == 200
        pkt_txt = json.dumps(pkt_b.json())
        assert "beta secret roadmap" in pkt_txt
        assert "alpha secret roadmap" not in pkt_txt

        prev_a = client.get("/debug/preview", params={"query": "roadmap"}, headers=alice)
        assert prev_a.status_code == 200
        prev_ids = {c["gene_id"] for c in prev_a.json()["candidates"]}
        assert prev_ids == {"g_org_a"}

        # Ingest policy: block secret, redact SECRET_VAL, bind verified org_id ignoring spoofed body
        blocked = client.post("/ingest", headers=alice, json={"content": "do not store TOPSECRET"})
        assert blocked.status_code == 403

        redacted = client.post(
            "/ingest",
            headers=alice,
            json={"content": "alice token is SECRET_VAL", "org_id": "org-b", "party_id": "party-b"},
        )
        assert redacted.status_code == 200
        ing_ids = redacted.json()["gene_ids"]
        assert ing_ids
        stored = genome.get_doc(ing_ids[0])
        assert stored is not None
        assert "SECRET_VAL" not in stored.content
        assert "[REDACTED]" in stored.content
        # Verify attribution bound to org-a, not spoofed org-b
        row = genome.conn.execute(
            "SELECT org_id, party_id FROM gene_attribution WHERE gene_id = ?", (ing_ids[0],)
        ).fetchone()
        assert row["org_id"] == "org-a"
        assert row["party_id"] == "party-a"

        # Audit events recorded for allow, deny, admin, and ingest
        outcomes = {(e.action, e.outcome) for e in plugin.events}
        assert ("admin.write", "deny") in outcomes
        assert ("admin.write", "allow") in outcomes
        assert ("ingest.write", "deny") in outcomes
        assert ("ingest.write", "allow") in outcomes
        assert ("context.query", "allow") in outcomes

    def test_two_orgs_cannot_race_to_register_one_new_party(self, monkeypatch):
        """Registration runs in worker threads, so the org check and the
        insert must be one step."""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        cfg = make_cymatix_config(server=ServerConfig(upstream="http://localhost:11434"))
        client = _make_plugin_client(cfg, plugins=[_MockSecurityPlugin()])
        registry = client.app.state.registry
        register, both_in, entered = registry.register_participant, threading.Event(), []

        def slow_register(**kw):
            entered.append(1)
            if len(entered) == 2:
                both_in.set()
            both_in.wait(1.0)  # hold the first caller where the race is
            return register(**kw)

        monkeypatch.setattr(registry, "register_participant", slow_register)

        def post(token):
            return client.post("/sessions/register", headers={"Authorization": f"Bearer {token}"},
                               json={"party_id": "fresh-party", "handle": "agent"}).status_code

        with ThreadPoolExecutor(2) as pool:
            codes = sorted(pool.map(post, ["alice-orgA", "bob-orgB"]))
        assert codes == [200, 403]
        assert registry.genome.conn.execute(
            "SELECT COUNT(*) FROM participants WHERE party_id = 'fresh-party'").fetchone()[0] == 1

    def test_sharded_adapter_enforces_query_scope(self, tmp_path: Path):
        import time as _time
        from cymatix_context.knowledge_store import KnowledgeStore
        from cymatix_context.identity.registry import Registry
        from cymatix_context.shard_schema import init_main_db, open_main_db

        main_db = tmp_path / "main.db"
        shard_db = tmp_path / "shard_a.db"
        main_conn = open_main_db(str(main_db))
        init_main_db(main_conn)
        now = _time.time()
        main_conn.execute(
            "INSERT INTO shards (shard_name, category, path, created_at, updated_at, gene_count, byte_size, health) "
            "VALUES ('s1', 'docs', ?, ?, ?, 2, 1024, 'ok')",
            (str(shard_db), now, now),
        )
        shard = KnowledgeStore(path=str(shard_db))
        reg = Registry(shard)
        _seed_gene(shard, reg, gene_id="sg_a", text="sharded alpha deploy", domain="deploy", org_id="org-a", party_id="pa")
        _seed_gene(shard, reg, gene_id="sg_b", text="sharded beta deploy", domain="deploy", org_id="org-b", party_id="pb")
        for gid in ("sg_a", "sg_b"):
            main_conn.execute(
                "INSERT INTO fingerprint_index (gene_id, shard_name, source_id, domains, entities, updated_at) "
                "VALUES (?, 's1', ?, '[\"deploy\"]', '[\"deploy\"]', ?)",
                (gid, f"path/{gid}.md", now),
            )
        main_conn.commit()
        shard.close()
        main_conn.close()

        adapter = ShardedGenomeAdapter(str(main_db))
        try:
            scope_a = QueryScope(org_id="org-a", allow_unattributed=False)
            docs = adapter.query_docs(["deploy"], ["deploy"], max_genes=5, query_scope=scope_a)
            assert [d.gene_id for d in docs] == ["sg_a"]
            assert adapter.get_doc("sg_a", query_scope=scope_a) is not None
            assert adapter.get_doc("sg_b", query_scope=scope_a) is None
            cites = adapter.get_citation_rows(["sg_a", "sg_b"], query_scope=scope_a)
            assert set(cites.keys()) == {"sg_a"}
        finally:
            adapter._router.close()


class TestMcpHttpNonLoopbackGuard:
    def test_non_loopback_requires_opt_in_and_token(self, monkeypatch):
        from cymatix_context.mcp import mcp_server

        monkeypatch.delenv("CYMATIX_MCP_ALLOW_NON_LOOPBACK", raising=False)
        monkeypatch.delenv("CYMATIX_MCP_HTTP_TOKEN", raising=False)
        with pytest.raises(ValueError, match="CYMATIX_MCP_ALLOW_NON_LOOPBACK"):
            mcp_server.serve_http(11441, host="0.0.0.0")

        monkeypatch.setenv("CYMATIX_MCP_ALLOW_NON_LOOPBACK", "1")
        with pytest.raises(ValueError, match="CYMATIX_MCP_HTTP_TOKEN"):
            mcp_server.serve_http(11441, host="0.0.0.0")

        called = {}
        monkeypatch.setenv("CYMATIX_MCP_HTTP_TOKEN", "mcp-secret")
        monkeypatch.setattr("uvicorn.run", lambda app, **kw: called.update(kw))
        monkeypatch.setattr(mcp_server, "_register_with_registry", lambda: None)
        mcp_server.serve_http(11441, host="0.0.0.0")
        assert called["host"] == "0.0.0.0"
        assert called["port"] == 11441

        # Forward auth also unlocks non-loopback bind without a static shared token,
        # once the upstream is shown to reject unauthenticated requests (#618).
        import io
        import urllib.error

        def _upstream_401(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "unauthorized", {}, io.BytesIO(b""))

        monkeypatch.setattr(mcp_server.urllib.request, "urlopen", _upstream_401)
        monkeypatch.delenv("CYMATIX_MCP_HTTP_TOKEN", raising=False)
        monkeypatch.setenv("CYMATIX_MCP_FORWARD_AUTH", "1")
        mcp_server.serve_http(11442, host="0.0.0.0")
        assert called["port"] == 11442


class _AuthOnlyPlugin:
    name = "auth-only"
    version = "0.1.0"
    requires_core = ">=0.13.0"

    def authenticate(self, request):
        if request.headers.get("authorization") == "Bearer user-tok":
            return Principal(subject="user1", org_id="org-a", roles=("member",), auth_method="api_key")
        return None


class TestEgmSecurityRegressionFixes:
    def test_context_response_mode_packet_enforces_query_scope(self):
        plugin = _MockSecurityPlugin()
        cfg = make_cymatix_config(server=ServerConfig(upstream="http://localhost:11434", require_auth=True))
        client = _make_plugin_client(cfg, plugins=[plugin])
        assert client.post(
            "/ingest",
            headers={"Authorization": "Bearer alice-orgA"},
            json={"content": "orgA packet-only secret token"},
        ).status_code == 200
        assert client.post(
            "/ingest",
            headers={"Authorization": "Bearer bob-orgB"},
            json={"content": "orgB isolated note"},
        ).status_code == 200

        res = client.post(
            "/context",
            headers={"Authorization": "Bearer bob-orgB"},
            json={"query": "packet-only secret", "response_mode": "packet", "ignore_delivered": True},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["response_mode"] == "packet"
        delivered_text = " ".join(it.get("content", "") for it in body.get("verified", []) + body.get("stale_risk", []))
        assert "orgA packet-only" not in delivered_text

    def test_filter_gene_ids_by_scope_with_acl_tags_and_source_kinds(self, tmp_path):
        from cymatix_context.knowledge_store import KnowledgeStore, filter_gene_ids_by_scope
        from cymatix_context.identity.registry import Registry
        from cymatix_context.schemas import DocumentTags, Gene

        store = KnowledgeStore(path=str(tmp_path / "acl.db"))
        reg = Registry(store)
        try:
            g1 = Gene(
                gene_id="g_pub",
                content="public doc",
                complement="public doc",
                codons=["public"],
                source_kind="markdown",
                promoter=DocumentTags(domains=["doc"], metadata={"acl_tags": ["eng", "public"]}),
            )
            g2 = Gene(
                gene_id="g_sec",
                content="secret doc",
                complement="secret doc",
                codons=["secret"],
                source_kind="secret",
                promoter=DocumentTags(domains=["doc"], metadata={"acl_tags": ["exec"]}),
            )
            store.upsert_doc(g1)
            store.upsert_doc(g2)
            reg.attribute_gene(gene_id="g_pub", party_id="p1", org_id="org-a")
            reg.attribute_gene(gene_id="g_sec", party_id="p1", org_id="org-a")

            scope = QueryScope(
                org_id="org-a",
                allowed_acl_tags=("eng",),
                denied_source_kinds=("secret",),
                allow_unattributed=False,
            )
            allowed = filter_gene_ids_by_scope(store.read_conn.cursor(), ["g_pub", "g_sec"], scope)
            assert allowed == {"g_pub"}
        finally:
            store.close()

    def test_auth_only_plugin_does_not_bypass_admin_token(self):
        cfg = make_cymatix_config(
            server=ServerConfig(upstream="http://localhost:11434", require_auth=True, admin_token="root-tok")
        )
        client = _make_plugin_client(cfg, plugins=[_AuthOnlyPlugin()])
        # Non-admin user from auth-only plugin must NOT bypass admin_token on /admin/refresh or /ingest
        assert client.post("/ingest", headers={"Authorization": "Bearer user-tok"}, json={"content": "x"}).status_code == 401
        assert client.post("/ingest", headers={"Authorization": "Bearer root-tok"}, json={"content": "x"}).status_code == 200

    def test_health_minimal_and_cors_wildcard_rejected_under_require_auth(self):
        bad_cfg = make_cymatix_config(
            server=ServerConfig(
                upstream="http://localhost:11434",
                require_auth=True,
                admin_token="tok",
                cors_allowed_origins=["*"],
            )
        )
        with pytest.raises(RuntimeError, match="cors_allowed_origins"):
            create_app(bad_cfg, plugins=[])

        cfg = make_cymatix_config(
            server=ServerConfig(upstream="http://localhost:11434", require_auth=True, admin_token="tok")
        )
        client = _make_plugin_client(cfg, plugins=[])
        unauth = client.get("/health")
        assert unauth.status_code == 200
        assert unauth.json() == {"status": "ok"}

    def test_ingest_strips_spoofed_attribution_and_preserves_org_without_local_federation(self):
        plugin = _MockSecurityPlugin()
        cfg = make_cymatix_config(server=ServerConfig(upstream="http://localhost:11434", require_auth=True))
        client = _make_plugin_client(cfg, plugins=[plugin])
        res = client.post(
            "/ingest",
            headers={"Authorization": "Bearer alice-orgA"},
            json={"content": "tenant a forced attribution", "org_id": "org-evil", "local_federation": False},
        )
        assert res.status_code == 200
        gid = res.json()["gene_ids"][0]
        # Bob (org-b) still cannot read Alice's doc despite local_federation=False and spoofed org_id
        assert client.get(f"/genes/{gid}", headers={"Authorization": "Bearer bob-orgB"}).status_code == 404
        assert client.get(f"/genes/{gid}", headers={"Authorization": "Bearer alice-orgA"}).status_code == 200


def test_a_verified_caller_without_a_party_cannot_ingest_for_everyone():
    client = _make_plugin_client(plugins=[_RoleTokenPlugin()])

    def ingest(token, **extra):
        return client.post("/ingest", headers={"Authorization": f"Bearer {token}"},
                           json={"content": "a note", "local_federation": False, **extra}).status_code

    assert ingest("nobody-tok") == 400
    assert ingest("nobody-tok", party_id="party-a") == 400
    stored = client.app.state.cymatix.genome.conn.execute("SELECT COUNT(*) FROM genes")
    assert stored.fetchone()[0] == 0
    assert ingest("oa-tok") == 200


class _CookiePlugin:
    """Signs people in by something other than the Authorization header."""
    name = "cookie"
    version = "0.1.0"
    requires_core = ">=0.13.0"
    tried = 0

    def authenticate(self, request):
        type(self).tried += 1
        if request.cookies.get("session") == "right":
            return Principal(subject="user1", org_id="org-a", roles=("member",), auth_method="cookie")
        return None


def test_health_does_not_tell_whether_a_cookie_is_right():
    """Nobody counts the tries there, so there must be nothing to learn."""
    _CookiePlugin.tried = 0
    server = ServerConfig(upstream="http://localhost:11434", require_auth=True, rate_limit_rpm=50)
    client = _make_plugin_client(make_cymatix_config(server=server), plugins=[_CookiePlugin()])
    for cookie in ("wrong", "right"):
        reply = client.get("/health", headers={"Cookie": f"session={cookie}"})
        assert (reply.status_code, reply.json()) == (200, {"status": "ok"})
    assert _CookiePlugin.tried == 0
    assert client.get("/stats", headers={"Cookie": "session=right"}).status_code == 200


class _RoleTokenPlugin:
    """Auth-only plugin (no authorize hook), so the admin-token gate decides."""
    name = "role-token"
    version = "0.1.0"
    requires_core = ">=0.13.0"

    def authenticate(self, request):
        auth = request.headers.get("authorization", "")
        if auth == "Bearer oa-tok":
            return Principal(subject="oa", org_id="org-a", party_id="party-a",
                             roles=("org_admin",), auth_method="api_key")
        if auth == "Bearer nobody-tok":
            return Principal(subject="", roles=("member",), auth_method="api_key")
        if auth == "Bearer ga-tok":
            return Principal(subject="ga", org_id="org-a", roles=("admin",), auth_method="api_key")
        return None


class TestTraceReadsFilterOnStampedOrg:
    """Trace records carry the emitting caller's org as a field; reads match it
    exactly instead of trusting a caller-supplied session_id prefix."""

    def _client(self, tmp_path):
        from cymatix_context.config import TraceConfig
        cfg = make_cymatix_config(trace=TraceConfig(enabled=True, path=str(tmp_path / "traces")))
        return _make_plugin_client(cfg, plugins=[_MockSecurityPlugin()])

    def _packet(self, client, token, session_id):
        res = client.post("/context/packet", headers={"Authorization": f"Bearer {token}"},
                          json={"query": "quarterly roadmap", "session_id": session_id})
        assert res.status_code == 200
        pid = res.headers.get("x-cymatix-packet-id")
        assert pid
        return pid

    def test_spoofed_session_prefix_does_not_cross_orgs(self, tmp_path):
        client = self._client(tmp_path)
        bob_pid = self._packet(client, "bob-orgB", "org-a:spoof")
        alice_pid = self._packet(client, "alice-orgA", "s1")
        alice = {"Authorization": "Bearer alice-orgA"}
        assert client.get(f"/trace/{bob_pid}", headers=alice).status_code == 404
        assert client.get(f"/trace/{alice_pid}", headers=alice).status_code == 200
        seen = {r["packet_id"] for r in client.get("/trace/recent", headers=alice).json()}
        assert alice_pid in seen and bob_pid not in seen
        rec = client.get(f"/trace/{alice_pid}", headers=alice).json()
        assert rec["org_id"] == "org-a"
        # the global admin sees both; a principal without an org sees nothing
        admin = {"Authorization": "Bearer admin-orgA"}
        assert {bob_pid, alice_pid} <= {r["packet_id"] for r in client.get("/trace/recent", headers=admin).json()}
        assert client.get("/trace/recent", headers={"Authorization": "Bearer noorg"}).json() == []
        assert client.get(f"/trace/{alice_pid}", headers={"Authorization": "Bearer noorg"}).status_code == 404

    def test_org_named_default_does_not_read_orgless_callers_traces(self, tmp_path):
        client = self._client(tmp_path)
        drifter_pid = self._packet(client, "noorg", "s1")
        dee = {"Authorization": "Bearer default-org"}
        assert client.get(f"/trace/{drifter_pid}", headers=dee).status_code == 404
        assert drifter_pid not in {r["packet_id"] for r in client.get("/trace/recent", headers=dee).json()}


class TestOrgAdminCannotRunGlobalAdminOps:
    def test_org_admin_blocked_from_global_admin_routes_but_may_ingest(self):
        cfg = make_cymatix_config(
            server=ServerConfig(upstream="http://localhost:11434", admin_token="root-tok")
        )
        client = _make_plugin_client(cfg, plugins=[_RoleTokenPlugin()])
        oa = {"Authorization": "Bearer oa-tok"}
        for path in ("/admin/refresh", "/admin/checkpoint", "/admin/genes/tombstone"):
            assert client.post(path, headers=oa, json={}).status_code == 401, path
        assert client.get("/admin/config-dump", headers=oa).status_code == 401
        assert client.post("/ingest", headers=oa, json={"content": "org a admin note"}).status_code == 200
        assert client.post("/admin/refresh", headers={"Authorization": "Bearer ga-tok"}).status_code == 200
        assert client.post("/admin/refresh", headers={"Authorization": "Bearer root-tok"}).status_code == 200


class TestOrgAdminIsBoundedToItsOrg:
    """org_admin administers ONE org; only the global admin role is unrestricted.
    An authenticated principal with no org_id fails closed instead of seeing everything."""

    def _client_with_two_orgs(self):
        client = _make_plugin_client(plugins=[_MockSecurityPlugin()])
        registry = client.app.state.registry
        registry.local_participant("alice", "party-a", org_id="org-a")
        registry.local_participant("bob", "party-b", org_id="org-b")
        return client

    def _listed_parties(self, client, token):
        res = client.get("/sessions", headers={"Authorization": f"Bearer {token}"})
        assert res.status_code == 200
        return {p["party_id"] for p in res.json()["participants"]}

    def test_constraint_helper(self):
        from cymatix_context.server.security import NO_ORG_SENTINEL, caller_org_constraint

        assert caller_org_constraint(None) is None
        assert caller_org_constraint(Principal(subject="anon", auth_method="anonymous")) is None
        assert caller_org_constraint(
            Principal(subject="root", roles=("admin", "org_admin"), auth_method="bearer_admin")
        ) is None
        assert caller_org_constraint(
            Principal(subject="oa", org_id="org-a", roles=("org_admin",), auth_method="bearer")
        ) == "org-a"
        assert caller_org_constraint(
            Principal(subject="m", org_id="org-b", roles=("member",), auth_method="bearer")
        ) == "org-b"
        assert caller_org_constraint(
            Principal(subject="x", roles=("member",), auth_method="bearer")
        ) == NO_ORG_SENTINEL
        assert caller_org_constraint(
            Principal(subject="y", roles=("org_admin",), auth_method="bearer")
        ) == NO_ORG_SENTINEL

    def test_org_admin_session_list_is_bounded_to_own_org(self):
        client = self._client_with_two_orgs()
        assert self._listed_parties(client, "orgadmin-orgA") == {"party-a"}

    def test_global_admin_session_list_is_unbounded(self):
        client = self._client_with_two_orgs()
        assert {"party-a", "party-b"} <= self._listed_parties(client, "admin-orgA")

    def test_authenticated_principal_without_org_sees_nothing(self):
        client = self._client_with_two_orgs()
        assert self._listed_parties(client, "noorg") == set()

    def test_org_admin_cannot_ingest_into_another_org(self):
        client = self._client_with_two_orgs()
        hdr = {"Authorization": "Bearer orgadmin-orgA"}
        assert client.post("/ingest", headers=hdr,
                           json={"content": "cross org write", "org_id": "org-b"}).status_code == 403
        assert client.post("/ingest", headers=hdr,
                           json={"content": "cross party write", "party_id": "party-b"}).status_code == 403

    def test_org_admin_cannot_claim_unknown_or_orgless_party(self):
        client = self._client_with_two_orgs()
        # a party registered without an org link (legacy / trust-on-first-use row)
        client.app.state.registry.register_participant(party_id="party-orphan", handle="ghost")
        hdr = {"Authorization": "Bearer orgadmin-orgA"}
        for party in ("party-orphan", "party-never-registered"):
            res = client.post("/ingest", headers=hdr, json={"content": f"claim {party}", "party_id": party})
            assert res.status_code == 403, party
        conn = client.app.state.registry.genome.conn
        row = conn.execute("SELECT org_id FROM parties WHERE party_id = 'party-orphan'").fetchone()
        assert not row[0]
        # its own org's party and its own party stay allowed
        assert client.post("/ingest", headers=hdr,
                           json={"content": "own party note", "party_id": "party-a"}).status_code == 200

    def test_bounded_register_rejects_other_or_orgless_party(self):
        client = self._client_with_two_orgs()
        client.app.state.registry.register_participant(party_id="party-orphan", handle="ghost")
        hdr = {"Authorization": "Bearer orgadmin-orgA"}
        for party in ("party-b", "party-orphan"):
            res = client.post("/sessions/register", headers=hdr, json={"party_id": party, "handle": "intruder"})
            assert res.status_code == 403, party
        # own-org party and a brand-new party (linked to the caller's org) are fine
        assert client.post("/sessions/register", headers=hdr,
                           json={"party_id": "party-a", "handle": "helper"}).status_code == 200
        assert client.post("/sessions/register", headers=hdr,
                           json={"party_id": "party-a2", "handle": "helper"}).status_code == 200
        conn = client.app.state.registry.genome.conn
        assert conn.execute("SELECT org_id FROM parties WHERE party_id='party-a2'").fetchone()[0] == "org-a"
        assert client.post("/sessions/register", headers={"Authorization": "Bearer noorg"},
                           json={"party_id": "party-zz", "handle": "drift"}).status_code == 403

    def test_bounded_hitl_emit_rejects_other_org(self):
        client = self._client_with_two_orgs()
        conn = client.app.state.registry.genome.conn
        bob_pid = conn.execute("SELECT participant_id FROM participants WHERE party_id='party-b'").fetchone()[0]
        alice_pid = conn.execute("SELECT participant_id FROM participants WHERE party_id='party-a'").fetchone()[0]
        hdr = {"Authorization": "Bearer orgadmin-orgA"}
        assert client.post("/hitl/emit", headers=hdr,
                           json={"pause_type": "permission", "party_id": "party-b"}).status_code == 403
        assert client.post("/hitl/emit", headers=hdr,
                           json={"pause_type": "permission", "participant_id": bob_pid}).status_code == 403
        assert client.post("/hitl/emit", headers=hdr,
                           json={"pause_type": "permission", "party_id": "party-unknown"}).status_code == 403
        assert client.post("/hitl/emit", headers=hdr,
                           json={"pause_type": "permission", "participant_id": alice_pid}).status_code == 200

    def test_org_admin_ingest_lands_in_own_org(self):
        client = self._client_with_two_orgs()
        res = client.post("/ingest", headers={"Authorization": "Bearer orgadmin-orgA"},
                          json={"content": "org a admin note about quarterly plans", "org_id": "org-a"})
        assert res.status_code == 200
        gid = res.json()["gene_ids"][0]
        assert client.get(f"/genes/{gid}", headers={"Authorization": "Bearer bob-orgB"}).status_code == 404
        assert client.get(f"/genes/{gid}", headers={"Authorization": "Bearer alice-orgA"}).status_code == 200
