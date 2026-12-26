# deploy/otel/: metrics of Cymatix in Grafana

A Docker Compose stack for this computer: a collector, Prometheus and Grafana
with seven dashboards. Tempo and Loki are in it too, for traces and logs, which
Cymatix no longer sends.

## Components

| Service       | Image                                          | Port |
| ------------- | ---------------------------------------------- | ---- |
| OTel Collector| otel/opentelemetry-collector-contrib:0.105.0   | 4317, 4318, 8889 |
| Prometheus    | prom/prometheus:v2.54.1                        | 9090 |
| Tempo         | grafana/tempo:2.6.0                            | 3200 |
| Loki          | grafana/loki:3.2.0                             | 3100 |
| Grafana       | grafana/grafana:11.3.0                         | 3000 |

## Run

```bash
cd deploy/otel
docker compose up -d
```

Then start Cymatix with `CYMATIX_OTEL_ENABLED=1 cymatix serve`, and open
<http://localhost:3000/d/cymatix-overview>.

This is a **local-only template**: all published ports bind to `127.0.0.1`.
Grafana requires login; anonymous Viewer access is opt-in with
`CYMATIX_GRAFANA_ANON=true`. Set `CYMATIX_GRAFANA_ADMIN_PASSWORD` in your
environment before the first boot to override the local `admin` password.
The `admin` / `admin` fallback is only suitable for this loopback setup on a
trusted host. An existing Grafana data volume retains its password; rotate
it through Grafana instead of expecting the environment variable to reset it.

Loki and the other telemetry APIs have no authentication. Container peers
can reach them on the Compose network. Before allowing access from other
hosts, add authenticated TLS ingress, rotate credentials, keep the raw
service ports private, and restrict the network to trusted clients. See the
[hosted-session security review](../../docs/reviews/2026-09-01-hosted-session-security-review.md)
for the Proxmox and Ceph deployment controls.

## Configs

- `otel-collector-config.yaml` — what the collector does with what it gets.
- `prometheus.yml` — scrape config.
- `tempo.yaml` — Tempo storage + metrics-generator config.
- `loki-config.yaml` — explicit Loki config (mounted into the loki service).
- `grafana/provisioning/` — datasources + dashboard provisioning.
- `grafana/dashboards/` — the dashboards.

## Stop

```bash
docker compose down
```
