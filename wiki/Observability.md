# Observability

- Cymatix sends OpenTelemetry **metrics** covering everything upstream of the
  LLM answer: pipeline stage timings, which retrieval signals fired, know/miss
  decisions, freshness demotions, store and WAL health, and the token counts of
  the chat proxy. Traces and logs, which the Python version also sent, are gone.
- It is **off by default**. Turn it on with `CYMATIX_OTEL_ENABLED=1` or
  `[telemetry] enabled = true`.
- The Grafana stack runs in Docker, from `deploy/otel`. Any other collector
  that takes OTLP over gRPC works too.
- **Metric names are a Prometheus contract and do not get renamed.** Several
  carry the project's legacy biology vocabulary (`cymatix_genome_*`,
  `cymatix_chromatin_state_total`). Dashboard
  *panel titles* use the software vocabulary and reference the legacy term
  inline, so navigation stays one step. The bidirectional index is
  [Lexicon](Lexicon).
- Seven Grafana dashboards ship with the repo and are auto-provisioned.
- Separate from OTel, a **packet trace** (0.11.2; on by default from 0.13.2)
  writes one local JSONL record per `/context` or `/context/packet` request:
  what was delivered, as keyed hashes, ranks and scores, plus the verdict.
  [See below](#packet-trace).

## Bring the stack up

```bash
cd deploy/otel
docker compose up -d
```

| Service | Port | Purpose |
|---|---|---|
| OTel Collector | 4317 (gRPC), 4318 (HTTP) | Receives OTLP from cymatix |
| Prometheus | 9090 | Metrics storage |
| Grafana | 3000 | Dashboards (`admin` / `admin`) |

The stack also starts Tempo (3200) and Loki (3100). This version sends them
nothing, so panels on traces and logs stay empty.

Landing dashboard: <http://localhost:3000/d/cymatix-overview>.

## Turning it on

Either env vars:

```bash
export CYMATIX_OTEL_ENABLED=1
export CYMATIX_OTEL_ENDPOINT=localhost:4317   # default
cymatix serve
```

or the TOML section:

```toml
[telemetry]
enabled  = true
endpoint = "localhost:4317"
```

- **Precedence is per knob: env var > `[telemetry]` TOML > code default**, and
  **env wins in both directions** — an explicit `CYMATIX_OTEL_ENABLED=0` silences
  a TOML `enabled = true`. An env var set to the empty string counts as unset.

| Env var | `[telemetry]` key | Default | Purpose |
|---|---|---|---|
| `CYMATIX_OTEL_ENABLED` | `enabled` | off | Master switch (env: `1` = on) |
| `CYMATIX_OTEL_ENDPOINT` | `endpoint` | `localhost:4317` | OTLP gRPC endpoint |
| `CYMATIX_OTEL_INSECURE` | `insecure` | on | Plain gRPC, for local dev |

`sampler_ratio`, `redact_query`, `logs_enabled` and `logs_level` are still
accepted and have no effect.

Full env-precedence context, including the non-telemetry `CYMATIX_*` variables:
[Configuration](Configuration).

## The seven dashboards

All live under `deploy/otel/grafana/dashboards/`, and the stack loads them from
there.

| Dashboard | File | What it shows |
|---|---|---|
| **Operations Overview** | `cymatix-overview.json` | The default landing view: `/context` request rate, latency p50/p95/p99 by health, per-stage pipeline latency, knowledge-store size and WAL health. Cross-links to the rest |
| **Agent Usage** | `cymatix-agent-usage.json` | `/context` call mix and latency bucketed by `caller_model_class` |
| **Pipeline Observatory** | `cymatix-pipeline-observatory.json` | Research panels on real instrument names: retrieval-signal activation share, per-signal store latency, A/B bucket accumulation, p99 `/context` latency, co-activation edges by provenance, lifecycle-tier distribution, hub concentration and inbound-degree stats |
| **Internals & Research** | `cymatix-internals.json` | The tuning view: know/miss/abstain decision mix, session-elision token savings, splice compression ratio by caller class. For deep-design work, not day-to-day operations |
| **GenAI** | `cymatix-genai.json` | The OTel `gen_ai.*` standard surface: token throughput by type, TTFT quantiles per model, finish-reason mix, cost per hour and top spend by model |
| **Retrieval Quality + HITL** | `cymatix-retrieval-hitl.json` | Per-query ellipticity distribution, health-status mix, the denatured-rate alert stat, budget-tier mix, ellipticity percentiles, and human-in-the-loop pause events (alignment, override, escalation) broken down by party |
| **Know/Miss (Hallucination Visibility)** | `cymatix-know-miss.json` | The goal-gates view: non-know share against its 10% budget, miss rate by reason, know-confidence percentiles against `emit_floor`, abstain fires by gate, freshness demotions, the splice-ratio/abstain balancing pair, session-elision savings, and a latency row with load-annotation discipline |

- **Internals and Know/Miss overlap on purpose.** Internals is the tuning view;
  Know/Miss is the goal-gates view. Same series, different question.
- **Some panels stay empty** in this version: proxy logs, the answer cache, the
  compressor, dense cosine and shards. What they showed is gone.
- The Know/Miss dashboard is where the
  [#287](https://github.com/mbachaud/Cymatix-Context/issues/287) calibration
  problem is visible: at shipped defaults `cymatix_know_confidence` sits far below
  `[know] emit_floor`, so the know share is ~0 and every decision lands on the
  miss side. That is the fail-safe direction, not a broken panel — see
  [Agent Contract](Agent-Contract).

## Metric families

Names below are **verbatim** — they are the query contract.

### Request and pipeline

| Metric | Type | Labels |
|---|---|---|
| `cymatix_context_latency_seconds` | histogram | `health`, `budget_tier`, `cold_tier_used`, `class`, `agent` |
| `cymatix_context_calls_by_class` | counter | `class` ∈ {generic, small_moe, frontier}, `agent` — Prometheus appends `_total` |
| `cymatix_budget_tier_total` | counter | `tier` ∈ {tight, focused, broad, abstain} |
| `cymatix_pipeline_stage_seconds` | histogram | `stage` — the seven stages as `classify`, `extract`, `express` (Retrieve), `rerank`, `splice`, `assemble`, `persist`; plus the sub-stages `tail_writes` and `delivery_lookup`, and the ingest stages `ingest_chunk` / `_encode` / `_tag` / `_upsert` / `_commit` |
| `cymatix_context_health_status_total` | counter | `status` ∈ {aligned, sparse, stale, denatured} |
| `cymatix_context_ellipticity` | histogram | `party` — coverage × density × freshness per query |
| `cymatix_splice_ratio` | histogram | `caller_model_class` — assembled-window compression ratio |

### Retrieval signals

| Metric | Type | Labels |
|---|---|---|
| `cymatix_tier_fired_total` | counter | `tier` — which retrieval signal fired |
| `cymatix_tier_contribution_score` | histogram | `tier` — score magnitude that signal added |

### Agent contract and delivery

| Metric | Type | Labels |
|---|---|---|
| `cymatix_know_decision_total` | counter | `outcome` ∈ {know, miss, abstain}, `reason` |
| `cymatix_know_confidence` | histogram | none — know outcomes only |
| `cymatix_abstain_total` | counter | `gate` ∈ {floor_and_ratio, ratio_only}, `fusion_mode` |
| `cymatix_freshness_demotion_total` | counter | `status` ∈ {stale, missing, unknown, superseded} |
| `cymatix_session_elided_total` | counter | none — elision-stub events |
| `cymatix_session_tokens_saved_total` | counter | none — session working-set elision savings |

- **`cymatix_session_tokens_saved_total` is the counter that would turn the ~40%
  multi-turn savings figure from an unverified design estimate into a receipt.**
  It is instrumented; there is no published run. See
  [Benchmarks and Receipts](Benchmarks-and-Receipts).

### Knowledge store and graph

| Metric | Type | Labels |
|---|---|---|
| `cymatix_genome_size_bytes` | gauge | `kind` ∈ {raw, compressed} |
| `cymatix_genome_wal_size_bytes` | gauge | none — SQLite WAL file size |
| `cymatix_genome_signal_seconds` | histogram | `signal` — per-signal SQLite query latency |
| `cymatix_genome_checkpoint_blocked_total` | counter | none — WAL checkpoint contention |
| `cymatix_chromatin_state_total` | gauge | `state` ∈ {open, euchromatin, heterochromatin} — the document lifecycle tiers |
| `cymatix_harmonic_edges_total` | gauge | `source` ∈ {seeded, co_retrieved, cwola_validated} — co-activation edges by provenance |
| `cymatix_hub_concentration_ratio` | gauge | none — top-1% inbound over mean inbound |
| `cymatix_hub_inbound_degree` | gauge | `stat` ∈ {max, p99, p95, p50, mean} |
| `cymatix_cwola_bucket_total` | counter | `bucket` ∈ {A, B, pending} — A/B partition fill |
| `cymatix_hitl_events_total` | counter | `pause_type`, `party` — human-in-the-loop pause events |

- **The `/stats`-sourced gauges go stale unless something polls `/stats`.**
  Prometheus scrapes every 15 s, but these gauges only refresh when the endpoint
  is hit. A scheduled `curl` of `/stats` keeps them live.

### Chat proxy (GenAI)

| Metric | Type | Labels |
|---|---|---|
| `cymatix_genai_client_token_usage` | histogram | `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.operation.name`, `gen_ai.token.type` ∈ {input, output, cached, reasoning} |
| `cymatix_genai_time_to_first_chunk_seconds` | histogram | as above, minus `token.type` — streaming path only |
| `cymatix_genai_cost_usd` | histogram | as above, minus `token.type` — 0.0 for local or unpriced models |
| `cymatix_genai_finish_reasons_total` | counter | `finish_reason` |

- The `cymatix_genai_*` family follows the OTel GenAI semantic conventions; the
  spec name (`gen_ai.client.token.usage`, …) lives in each instrument's
  description while the metric itself carries the `cymatix_` namespace. In
  Prometheus the dotted attribute names arrive with `.` replaced by `_`, so
  `gen_ai.provider.name` becomes the label `gen_ai_provider_name`.
- They are sent from `/v1/chat/completions` only: nothing else in Cymatix calls a
  model.

## Packet trace

- **Experimental, on by default** at the `metadata` level since the release
  from 0.13.2; opt-in on 0.13.1 and earlier
  ([#493](https://github.com/mbachaud/Cymatix-Context/issues/493), still
  open). Set `[trace] enabled = false` to write nothing. It is not part of the
  OTel stack: records go to a local
  append-only JSONL file and never leave the machine unless you export them.
- **Always on, even with tracing off:** every `/context` and `/context/packet`
  response carries a ULID `packet_id` (body field and `X-Cymatix-Packet-Id`
  header). An inbound W3C `traceparent` is validated and recorded.
- **What a record holds** at the default `metadata` level: HMAC-keyed query
  and content hashes, delivered chunk and document ids, ranks, scores, lane
  contributions, the know/miss verdict, total timing, and a replay fingerprint
  (document count, config hash, version, git SHA). No raw query or chunk text.
  `full` adds the raw text, for local debugging only. The HMAC key is
  `<trace dir>/.trace_key`, created on first use.
- **Who can read it:** on Linux and macOS only the account that runs the
  server (from 0.15.0; in 0.14.2 and earlier the files got the system's
  default permissions). Files of earlier versions are changed before the next
  record is written. A trace folder that already exists keeps its permissions.
- **Cost:** since 0.11.3 the per-request trace work at 947k is 0.19 ms at p50
  and 0.70 ms at p95 (metadata level); on 0.11.2 it was 47 / 57 ms. The 0.11.3
  release witness ran with tracing on and reproduced the previous release
  exactly.

| Env var | `[trace]` key | Default | Purpose |
|---|---|---|---|
| `CYMATIX_TRACE_ENABLED` | `enabled` | on | Master switch (env: `1` = on, any other value = off). Off means no file and no writer thread |
| `CYMATIX_TRACE_LEVEL` | `level` | `metadata` | `off`, `metadata` or `full` |
| `CYMATIX_TRACE_PATH` | `path` | `""` | Trace directory; empty = `<genome dir>/traces` |
| — | `hash_chain` | `false` | Each record carries the sha256 of the previous line |
| — | `sampler_ratio` | `1.0` | Fraction of requests recorded |
| — | `rotate_bytes` | 64 MiB | Rotate `packets.jsonl` past this size |

- Precedence is env > `[trace]` TOML > default, resolved at use time, the
  same split as `[telemetry]`.
- **Read it back** with `GET /trace/{packet_id}` and
  `GET /trace/recent?session_id=&limit=&event=`; `POST /trace/action` records
  an agent tool call joined to the session's latest packet (arguments
  HMAC-hashed server-side). All three sit behind the `[server] admin_token`
  guard. Shapes: [HTTP API](HTTP-API).
- **Share it** with `cymatix trace export --in … --out …` (0.11.3). It refuses `full`-level records, re-keys every hash
  and content- or path-derived id under a fresh per-export key, drops raw text
  and the chain hash, aborts on a secret-scan hit, and writes a per-field
  manifest.
- Also in 0.11.3: pure eval checks over records (delivery hit and rank,
  know/miss compliance, over-delivery) and a `label` event with a security
  taxonomy. **No detectors ship yet**, and the OWASP and MITRE ATLAS mappings
  are marked unverified.

## Privacy and redaction

- **Metrics hold no text** of questions, answers or documents: only counts,
  times and the labels above.
- Telemetry is a **local** stack by default: the collector, Prometheus, Tempo,
  Loki and Grafana all bind on your own machine, and nothing is exported off-box
  unless you point `CYMATIX_OTEL_ENDPOINT` somewhere else.

## Verify it end to end

```bash
export CYMATIX_OTEL_ENABLED=1
cymatix serve

# Ask something
curl -s -X POST http://localhost:11437/context \
  -H "Content-Type: application/json" \
  -d '{"query":"what port does cymatix use","verbose":true}'

# Refresh the /stats-sourced gauges
curl -s http://localhost:11437/stats > /dev/null

# Confirm Prometheus received them
curl -s 'http://localhost:9090/api/v1/query?query=cymatix_context_latency_seconds_count'
```

If the final call returns `data.result[0].value`, metrics are flowing end to end.

## When it does not work

- **Nothing arrives** — the server reads `CYMATIX_OTEL_ENABLED` and `[telemetry]
  enabled` when it starts, and an explicit `CYMATIX_OTEL_ENABLED=0` wins.
- **Grafana shows no data** — check `http://localhost:9090/targets`; the
  `otel-collector` target should be `UP`.
- **You run Prometheus yourself** — it needs `--web.enable-remote-write-receiver`,
  as in the stack here.
- **A gauge is flatlined** — it is probably `/stats`-sourced. Poll `/stats`.

Symptom-first coverage of the rest of the system: [Troubleshooting](Troubleshooting).

## Go deeper

- [`docs/architecture/OBSERVABILITY.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/architecture/OBSERVABILITY.md) — the full instrumentation surface: every metric, and how to stop the stack
- [`docs/ROSETTA.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/ROSETTA.md) — the metric and panel-title vocabulary table, and why metric names are never renamed
- [`deploy/otel/grafana/dashboards/`](https://github.com/mbachaud/Cymatix-Context/tree/master/deploy/otel/grafana/dashboards) — the seven dashboard JSON files
- [`deploy/otel/README.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/deploy/otel/README.md) — the stack
- [`docs/specs/packet-trace-v0.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/specs/packet-trace-v0.md) — the packet trace record schema, levels, read endpoints, and overhead receipts
- [`docs/specs/2026-07-01-goal-gates-hallucination-visibility.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/specs/2026-07-01-goal-gates-hallucination-visibility.md) — the gates and alert queries the Know/Miss dashboard was built against
- Next: [Configuration](Configuration) · [Agent Contract](Agent-Contract) · [Benchmarks and Receipts](Benchmarks-and-Receipts) · [Troubleshooting](Troubleshooting)
