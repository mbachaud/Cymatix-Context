"""The server hands out a stage dump only when told to twice: environment and request."""
from __future__ import annotations

import pytest

from tests.conftest import make_client, make_cymatix_config, make_gene

PATHS = ["/context", "/context/packet"]
ASK = {"query": "cache eviction", "clean": True, "ignore_delivered": True}


@pytest.fixture
def client():
    with make_client() as c:
        for i in range(4):
            c.app.state.cymatix.genome.upsert_gene(make_gene(
                f"Cache eviction note {i} explains the policy.", domains=["cache", "eviction"],
                gene_id=f"cache{i:011d}"))
        yield c


def first(body):
    return body[0] if isinstance(body, list) else body


def ask(client, path, **extra):
    response = client.post(path, json={**ASK, **extra})
    assert response.status_code == 200
    return first(response.json())


def stable(body):
    """The answer without per-request ids and timings."""
    body = {k: v for k, v in body.items() if k not in ("packet_id", "stage_dump")}
    if "agent" in body:
        body["agent"] = {k: v for k, v in body["agent"].items() if k != "latency_ms"}
    return body


@pytest.mark.parametrize("path", PATHS)
def test_flag_alone_returns_no_dump(client, monkeypatch, path):
    monkeypatch.delenv("CYMATIX_STAGE_DUMP", raising=False)
    assert "stage_dump" not in ask(client, path, stage_dump=True)


@pytest.mark.parametrize("path", PATHS)
def test_env_alone_returns_no_dump(client, monkeypatch, path):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    assert "stage_dump" not in ask(client, path)


@pytest.mark.parametrize("path", PATHS)
def test_env_and_flag_return_dump_and_the_same_answer(client, monkeypatch, path):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    monkeypatch.setenv("CYMATIX_TEST_NOW", "1798000000")
    plain = ask(client, path)
    dumped = ask(client, path, stage_dump=True)
    assert dumped["stage_dump"]["version"] == 1
    assert {"signals", "ranked", "know"} <= set(dumped["stage_dump"]["stages"])
    assert stable(dumped) == stable(plain)


def test_context_dump_know_matches_the_answer(client, monkeypatch):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    body = ask(client, "/context", stage_dump=True)
    assert body["stage_dump"]["stages"]["know"] == (body.get("know") or body.get("miss"))


def test_named_stages_only(client, monkeypatch):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    body = ask(client, "/context", stage_dump=["ranked", "packet"])
    assert set(body["stage_dump"]["stages"]) == {"ranked", "packet"}


def test_packet_response_mode_returns_dump(client, monkeypatch):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    body = ask(client, "/context", response_mode="packet", stage_dump=True)
    assert "items" in body["stage_dump"]["stages"]


@pytest.mark.parametrize("value", ["yes", {"a": 1}, 1, [], False])
def test_only_true_or_a_list_of_names_counts(client, monkeypatch, value):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    assert "stage_dump" not in ask(client, "/context", stage_dump=value)


def test_a_broken_body_still_counts_as_activity(monkeypatch):
    """Idle detection saw the request before the body was read; keep it so."""
    from fastapi.testclient import TestClient

    from cymatix_context.server import create_app

    monkeypatch.delenv("CYMATIX_STAGE_DUMP", raising=False)
    app = create_app(make_cymatix_config(), plugins=[])
    app.state.cymatix._last_activity_ts = 0.0
    TestClient(app, raise_server_exceptions=False).post("/context", content=b"{bad")
    assert app.state.cymatix._last_activity_ts > 0


def test_config_dump_reports_the_test_settings(client, monkeypatch):
    for name in ("CYMATIX_TEST_NOW", "CYMATIX_MATH", "CYMATIX_STAGE_DUMP"):
        monkeypatch.delenv(name, raising=False)
    normal = client.get("/admin/config-dump").json()["test_settings"]
    assert normal["test_now"] is None and normal["math"] in ("numpy", "python")
    monkeypatch.setenv("CYMATIX_TEST_NOW", "1798000000")
    monkeypatch.setenv("CYMATIX_MATH", "loops")
    monkeypatch.setenv("PYTHONHASHSEED", "0")
    assert client.get("/admin/config-dump").json()["test_settings"] == {
        "test_now": 1798000000.0, "math": "loops", "hash_seed": "0"}


def test_error_answers_are_unchanged(client, monkeypatch):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    response = client.post("/context", json={"query": "", "stage_dump": True})
    assert response.status_code == 400
    assert response.json() == {"error": "No query provided"}


def test_server_that_requires_sign_in_refuses_dump(monkeypatch):
    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    config = make_cymatix_config()
    with make_client(config) as c:
        config.server.require_auth = True
        response = c.post("/context", json={**ASK, "stage_dump": True})
    assert response.status_code == 200  # answered, so the guard is what dropped the dump
    assert "stage_dump" not in response.text


class _SignIn:
    name, version, requires_core = "sign-in", "0.1.0", ">=0.13.0"

    def authenticate(self, request):
        from cymatix_context.plugins.api import Principal

        return Principal(subject="user1", auth_method="api_key")


class _AccessRules:
    name, version, requires_core = "access-rules", "0.1.0", ">=0.13.0"

    def authorize(self, principal, action, resource):
        from cymatix_context.plugins.api import AuthzDecision

        return AuthzDecision(allowed=True)


@pytest.mark.parametrize("plugin", [_SignIn, _AccessRules])
@pytest.mark.parametrize("path", PATHS)
def test_access_plugin_alone_refuses_dump(monkeypatch, path, plugin):
    """These plugins control access even with ``require_auth`` off."""
    from fastapi.testclient import TestClient

    from cymatix_context.server import create_app

    monkeypatch.setenv("CYMATIX_STAGE_DUMP", "1")
    app = create_app(make_cymatix_config(), plugins=[plugin()])
    response = TestClient(app).post(path, json={**ASK, "stage_dump": True})
    assert response.status_code == 200
    assert "stage_dump" not in response.text
