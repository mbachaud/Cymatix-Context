"""The Docker stack for metrics, traces and logs (``deploy/otel``)."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def test_the_readme_leads_to_the_stack():
    assert "docs/architecture/OBSERVABILITY.md" in _read("README.md")
    assert "deploy/otel" in _read("docs/SETUP.md")


def test_deploy_otel_readme_lists_all_five_services():
    body = _read("deploy/otel/README.md").lower()
    for svc in ("otel", "prometheus", "tempo", "loki", "grafana"):
        assert svc in body, f"deploy/otel/README.md is missing service: {svc}"


def test_deploy_otel_readme_documents_shared_ports():
    body = _read("deploy/otel/README.md")
    for port in ("4317", "4318", "8889", "9090", "3200", "3100", "3000"):
        assert port in body, (
            f"deploy/otel/README.md is missing port {port}"
        )


def test_docker_observability_ports_are_loopback_only():
    """Unauthenticated telemetry services must stay on the local host."""
    services = yaml.safe_load(_read("deploy/otel/docker-compose.yml"))["services"]
    ports = [(name, port) for name, service in services.items()
             for port in service.get("ports", [])]
    assert ports
    for name, port in ports:
        assert isinstance(port, str) and port.startswith("127.0.0.1:"), (name, port)


def test_docker_grafana_anonymous_access_is_opt_in():
    services = yaml.safe_load(_read("deploy/otel/docker-compose.yml"))["services"]
    environment = dict(item.split("=", 1) for item in services["grafana"]["environment"])
    assert environment["GF_AUTH_ANONYMOUS_ENABLED"] == "${CYMATIX_GRAFANA_ANON:-false}"
    assert environment["GF_SECURITY_ADMIN_PASSWORD"] == "${CYMATIX_GRAFANA_ADMIN_PASSWORD:-admin}"

