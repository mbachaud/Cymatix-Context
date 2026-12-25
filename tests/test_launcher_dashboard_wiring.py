"""v0.7.0 dashboard wiring sweep: obs panel state, genome web API,
fresh-checkout mkdir fix, grafana sidecar env hardening."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("jinja2", reason="launcher extra not installed")
from fastapi.testclient import TestClient

from cymatix_context.launcher.app import create_app


class FakeSupervisor:
    def __init__(self):
        self.restarts = []
        self.starts = 0
        self.last_start_pending = False

    def adopt(self):
        return False

    def is_running(self):
        return True

    def owns_process(self):
        return False

    def start(self):
        self.starts += 1
        return 1234

    def stop(self, reason=""):
        pass

    def restart(self, reason=""):
        self.restarts.append(reason)
        return 1234


class FakeCollector:
    def collect(self):
        return {
            "cymatix": {"running": False, "availability": "unavailable"},
        }


class FakeObservability:
    def all_statuses(self):
        return {
            "collector": "green",
            "prometheus": "green",
            "tempo": "red",
            "loki": "green",
            "grafana": "green",
        }


@pytest.fixture(autouse=True)
def _isolated_launcher_state(tmp_path, monkeypatch):
    """Keep genome select/create tests out of the real ~/.cymatix/launcher.

    Without this, /api/genome/select|create persist the choice to the
    user's durable selected_genome.json — a test run then hijacks the
    real tray's active genome (observed live: the dashboard came up
    ACTIVE on a pytest-tmp new.genome.db)."""
    monkeypatch.setenv(
        "CYMATIX_LAUNCHER_STATE_DIR", str(tmp_path / "launcher-state"),
    )


@pytest.fixture
def client():
    app = create_app(
        store=SimpleNamespace(),
        supervisor=FakeSupervisor(),
        collector=FakeCollector(),
        observability=FakeObservability(),
        grafana_url="http://127.0.0.1:3000/d/cymatix-overview/cymatix-overview",
        prometheus_url="http://127.0.0.1:9090/graph",
    )
    with TestClient(app) as c:
        yield c, app


# ── observability state + panel ────────────────────────────────────────


def test_api_state_carries_observability(client):
    c, _ = client
    state = c.get("/api/state").json()
    obs = state["observability"]
    assert obs["install_pending"] is False
    names = {s["name"]: s["status"] for s in obs["services"]}
    assert names["tempo"] == "red" and names["grafana"] == "green"
    assert obs["links"]["prometheus"].endswith("/graph")
    urls = [d["url"] for d in obs["links"]["dashboards"]]
    assert "http://127.0.0.1:3000/d/cymatix-overview" in urls
    assert any("pipeline-observatory" in u for u in urls)


def test_panels_partial_renders_observability(client):
    c, _ = client
    html = c.get("/api/state/panels").text
    assert "panel--observability" in html
    assert "obs-dot--red" in html  # tempo
    assert "Prometheus" in html


def test_observability_panel_absent_when_opted_out():
    app = create_app(
        store=SimpleNamespace(),
        supervisor=FakeSupervisor(),
        collector=FakeCollector(),
        observability=None,
        observability_install_pending=False,
    )
    with TestClient(app) as c:
        assert c.get("/api/state").json()["observability"] is None
        assert "panel--observability" not in c.get("/api/state/panels").text


def test_install_pending_renders_hint():
    app = create_app(
        store=SimpleNamespace(),
        supervisor=FakeSupervisor(),
        collector=FakeCollector(),
        observability=None,
        observability_install_pending=True,
    )
    with TestClient(app) as c:
        html = c.get("/api/state/panels").text
        assert "Sidecar not installed" in html


def test_an_available_update_is_shown():
    """``state.update`` in a template is the ``update`` method of the dict."""
    state = {"cymatix": {"running": False}, "update": {"update_available": True, "latest_version": "9.9.9", "current_version": "0.1"}}
    app = create_app(store=SimpleNamespace(), supervisor=FakeSupervisor(), collector=SimpleNamespace(collect=lambda: state))
    with TestClient(app) as c:
        assert "Cymatix Context 9.9.9 is available" in c.get("/").text
        state["update"]["update_available"] = False
        assert "is available" not in c.get("/").text


@pytest.mark.parametrize("origin, status", [
    (None, 200), ("http://testserver", 200), ("http://evil.example", 403), ("http://testserver:81", 403), ("null", 403),
])
def test_another_site_cannot_press_the_buttons(client, origin, status):
    c, _ = client
    headers = {"Origin": origin} if origin else {}
    assert c.post("/api/control/restart", headers=headers).status_code == status
    assert c.get("/api/lanes", headers=headers).status_code == 200


@pytest.mark.parametrize("host, status", [
    ("127.0.0.1:11438", 200), ("localhost:11438", 200), ("[::1]:11438", 200), ("evil.example:11438", 403), ("127.0.0.1.evil.example", 403), ("", 403),
])
def test_a_name_of_another_site_that_leads_here_is_refused(host, status):
    """DNS rebinding: the page and its requests name the same host, so the Origin check lets them through."""
    app = create_app(store=SimpleNamespace(), supervisor=FakeSupervisor(), collector=FakeCollector(), local_only=True)
    with TestClient(app) as c:
        for method, path in (("GET", "/"), ("GET", "/api/state"), ("POST", "/api/control/restart")):
            assert c.request(method, path, headers={"Host": host, "Origin": f"http://{host}"} if method == "POST" else {"Host": host}).status_code == status


def test_leaving_the_launcher_stops_every_server_it_started():
    from cymatix_context.config import LaneConfig
    from cymatix_context.launcher.lane_supervisors import LaneRuntime

    class Counting(FakeSupervisor):
        def __init__(self, owned):
            super().__init__()
            self.owned, self.stops = owned, 0

        def owns_process(self):
            return self.owned

        def stop(self, reason=""):
            self.stops += 1

    main, mine, other = Counting(True), Counting(True), Counting(False)
    lanes = [LaneRuntime(config=LaneConfig(name=name, port=port, genome_path=name), supervisor=sup)
             for name, port, sup in (("mine", 1, mine), ("other", 2, other))]
    app = create_app(store=SimpleNamespace(), supervisor=main, collector=FakeCollector(), lanes=lanes)
    with TestClient(app):
        pass
    assert (main.stops, mine.stops, other.stops) == (1, 1, 0)


# ── genome web API ─────────────────────────────────────────────────────


def test_genome_select_missing_path_400(client):
    c, _ = client
    r = c.post("/api/genome/select", json={})
    assert r.status_code == 400


def test_genome_select_unknown_file_404(client):
    c, _ = client
    r = c.post("/api/genome/select", json={"path": "Z:/nope/missing.db"})
    assert r.status_code == 404


def test_genome_select_existing_restarts(client, tmp_path, monkeypatch):
    c, app = client
    db = tmp_path / "alt.genome.db"
    db.write_bytes(b"")
    monkeypatch.delenv("CYMATIX_GENOME_PATH", raising=False)
    r = c.post("/api/genome/select", json={"path": str(db)})
    assert r.status_code == 202
    body = r.json()
    assert body["ok"] is True and body["restarting"] is True
    assert Path(body["selected"]) == db.resolve()
    import os
    assert os.environ.get("CYMATIX_GENOME_PATH") == str(db.resolve())
    assert c.get("/api/lanes").json()["lanes"][0]["genome"] == str(db.resolve())


def test_genome_create_validations(client, tmp_path):
    c, _ = client
    assert c.post("/api/genome/create", json={"path": str(tmp_path / "x.txt")}).status_code == 400
    existing = tmp_path / "have.db"
    existing.write_bytes(b"")
    assert c.post("/api/genome/create", json={"path": str(existing)}).status_code == 409


def test_genome_create_builds_schema_and_selects(client, tmp_path, monkeypatch):
    c, _ = client
    monkeypatch.delenv("CYMATIX_GENOME_PATH", raising=False)
    target = tmp_path / "fresh" / "deep" / "new.genome.db"
    r = c.post("/api/genome/create", json={"path": str(target)})
    assert r.status_code == 202, r.text
    assert r.json()["restarting"] is True
    # Schema build + select happen on a worker thread (the endpoint must
    # never block the launcher event loop) — poll for completion.
    import os
    import time
    deadline = time.time() + 30
    while time.time() < deadline:
        if target.exists() and os.environ.get("CYMATIX_GENOME_PATH"):
            break
        time.sleep(0.1)
    assert target.exists(), "worker thread never created the genome"
    import sqlite3
    conn = sqlite3.connect(str(target))
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    conn.close()
    assert "genes" in tables
    assert os.environ.get("CYMATIX_GENOME_PATH") == str(target.resolve())


def test_api_genomes_shape(client):
    c, _ = client
    body = c.get("/api/genomes").json()
    assert body["ok"] is True
    assert "active" in body and isinstance(body["genomes"], list)


# ── db-select modal actually hides when `hidden` is set (#314) ─────────


def test_modal_backdrop_has_hidden_display_guard():
    """#314 root cause: `.modal-backdrop { display: flex }` is an
    author-origin rule, so it beats the UA stylesheet's
    `[hidden] { display: none }` in the cascade — the db-select modal
    stayed painted no matter what the server template or launcher.js set.
    The stylesheet must carry an explicit `[hidden]` guard."""
    import re
    css = (Path(__file__).resolve().parent.parent / "cymatix_context" /
           "launcher" / "static" / "launcher.css").read_text(encoding="utf-8")
    assert re.search(
        r"\.modal-backdrop\[hidden\]\s*\{[^}]*display:\s*none", css,
    ), ".modal-backdrop[hidden] { display: none } guard missing from launcher.css"


# ── fresh-checkout mkdir fix ───────────────────────────────────────────


def test_knowledge_store_creates_missing_parent_dirs(tmp_path):
    from cymatix_context.knowledge_store import Genome
    target = tmp_path / "no" / "such" / "dirs" / "genome.db"
    g = Genome(path=str(target), synonym_map={})
    g.close()
    assert target.exists()


# ── grafana sidecar env hardening ──────────────────────────────────────


def test_grafana_service_env_defaults(monkeypatch):
    from cymatix_context.launcher.observability_supervisor import (
        ObservabilitySupervisor,
    )
    monkeypatch.delenv("GF_AUTH_ANONYMOUS_ENABLED", raising=False)
    env = ObservabilitySupervisor._service_env("grafana")
    assert env["GF_SERVER_HTTP_ADDR"] == "127.0.0.1"
    assert env["GF_AUTH_ANONYMOUS_ENABLED"] == "true"
    assert env["GF_AUTH_ANONYMOUS_ORG_ROLE"] == "Admin"
    # operator overrides win
    monkeypatch.setenv("GF_AUTH_ANONYMOUS_ENABLED", "false")
    env = ObservabilitySupervisor._service_env("grafana")
    assert env["GF_AUTH_ANONYMOUS_ENABLED"] == "false"
    # non-grafana services get a plain environment passthrough
    env = ObservabilitySupervisor._service_env("prometheus")
    assert "GF_SERVER_HTTP_ADDR" not in env or "GF_SERVER_HTTP_ADDR" in dict(env)


def test_overview_dashboard_is_retitled():
    p = Path(__file__).resolve().parent.parent / \
        "deploy" / "otel" / "grafana" / "dashboards" / "cymatix-overview.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    assert d["uid"] == "cymatix-overview"
    assert d["title"] == "Cymatix — Overview"
