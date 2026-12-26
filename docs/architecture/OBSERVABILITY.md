# Observability: metrics in Grafana

Cymatix sends metrics over OpenTelemetry when you switch them on. Which metrics
there are, and what the dashboards show, is in the wiki:
[Observability](../../wiki/Observability.md). This page is about running the
stack in `deploy/otel` and about changing it.

## Run it

```bash
cd deploy/otel && docker compose up -d        # collector, Prometheus, Grafana, and Tempo and Loki
CYMATIX_OTEL_ENABLED=1 cymatix serve          # in the folder of your store
```

Then open <http://localhost:3000/d/cymatix-overview> (`admin` / `admin`).

- `[telemetry] enabled = true` in `cymatix.toml` does the same as the variable.
  A variable goes before the file, in both directions.
- `CYMATIX_OTEL_ENDPOINT` or `[telemetry] endpoint` names another collector. It
  has to take OTLP over gRPC. `CYMATIX_OTEL_INSECURE=0` asks for TLS.
- The stack is a **template for this computer only**: the ports bind to
  `127.0.0.1`, and Loki and the other APIs inside have no sign-in. Read
  [`deploy/otel/README.md`](../../deploy/otel/README.md) before you let other
  computers in.

## What is not there

Up to 0.15.0 Cymatix also sent traces and logs, and brought its own copies of
the programs of the stack for computers without Docker. Neither exists any more.
Tempo and Loki are still part of the Docker stack and stay empty, and so do a few
panels: proxy logs, the answer cache, the compressor, dense cosine, and shards.
The [packet trace](../../wiki/Observability.md#packet-trace) is something else,
and works without any of this.

## Changing metrics and dashboards

- Names of metrics are a contract: dashboards and alerts of users ask for them.
  They are not renamed, also where they say `genome` or `chromatin`.
- `tests/parity/metrics.json` lists those that are sent, and those left out with
  the reason. `rust/cymatix-server/src/telemetry.rs` sends them.
- The dashboards are the JSON files in `deploy/otel/grafana/dashboards/`. Their
  titles use the software words, and the description names the old one.
- The gauges that come from `/stats` are only as fresh as the last time somebody
  asked for `/stats`.
- What the Know/Miss dashboard is for:
  [goal gates](../specs/2026-07-01-goal-gates-hallucination-visibility.md).

## Does it work?

```bash
curl -s -X POST http://localhost:11437/context -H "Content-Type: application/json" \
  -d '{"query":"what port does cymatix use"}' > /dev/null
curl -s http://localhost:11437/stats > /dev/null
curl -s 'http://localhost:9090/api/v1/query?query=cymatix_context_latency_seconds_count'
```

If the last answer has a `data.result[0].value`, metrics arrive. If not, look at
<http://localhost:9090/targets>, where `otel-collector` should be `UP`, and at
`docker compose logs otel-collector`.

## Stop it

```bash
docker compose down        # -v also deletes what was measured
```
