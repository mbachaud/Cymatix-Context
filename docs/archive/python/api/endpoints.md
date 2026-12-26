# Cymatix Context — HTTP Endpoints

Full reference for all HTTP endpoints exposed by the cymatix server at `http://localhost:11437`.

## Retrieval

### POST /context

Retrieve and compress context for a query. Returns the assembled, compressed
content blob, structured per-document citations, `ContextHealth` metadata,
and an agent-mode `know`/`miss` block.

**Request:**
```json
{
  "query": "string",
  "session_context": {},
  "include_cold": null,
  "decoder_mode": "full",
  "party_id": "string"
}
```

**Response:** a single-element list wrapping the response dict.

```json
[
  {
    "name": "Cymatix Genome Context",
    "description": "5 genes expressed, 4.2x compression, health=aligned (Δε=0.32)",
    "content": "[gene=abc12345 ◆ fired=harmonic:2.3,lex_anchor:1.1 1200→320c]\nspliced text...\n---\n[gene=def67890 ◇ fired=sema_boost:1.8 180c]\n...",
    "context_health": {
      "status": "aligned",
      "ellipticity": 0.32,
      "genes_expressed": 5,
      "genes_available": 12
    },
    "agent": {
      "recommendation": "trust",
      "hint": "Context is well-grounded. Use directly.",
      "citations": [
        {"gene_id": "abc12345abc1", "source": "path/to/file.py", "score": 1.42},
        {"gene_id": "def67890def6", "source": "README.md", "score": 0.93}
      ],
      "latency_ms": 87.4,
      "total_tokens_est": 1820,
      "compression_ratio": 4.2,
      "budget_tier": "focused"
    },
    "know": {"found": true, "confidence": 0.74, "gene_id_match": "abc12345abc1"}
  }
]
```

Per-document metadata lives in `agent.citations[]` (gene_id, source,
score, optional `authored_by_party`/`authored_by_handle`). The inline
`[gene=...]` headers in `content` are the legibility-header format
described in `cymatix_context/encoding/legibility.py`.

> **Note (legacy format).** Cymatix used to embed each delivered document
> as `<GENE src="...">BODY</GENE>` inside `expressed_context`. The live
> renderer no longer emits that markup; parsers should consume
> `agent.citations` instead. The `<GENE src=...>` form survives only in
> historical JSONL captures -- see `benchmarks/_citations.py` for the
> shared parser that handles both shapes.

### POST /context/packet

Agent-safe retrieval. Returns pointers grouped by freshness status,
without assembling content.

**Request:** same as `/context`

**Response:** a `ContextPacket` (see
[`cymatix_context/schemas.py`](../../cymatix_context/schemas.py) for
the full model) — items are bucketed into `verified` / `stale_risk`,
not tagged with a per-item `verdict` field:

```json
{
  "task_type": "explain",
  "query": "how does auth work?",
  "verified": [
    {
      "gene_id": "c084a6dc",
      "title": "auth.py",
      "content": "...",
      "relevance_score": 0.92,
      "live_truth_score": 0.88,
      "source_id": "/path/to/file.py",
      "status": "verified",
      "citations": []
    }
  ],
  "stale_risk": [],
  "contradictions": [],
  "refresh_targets": [],
  "working_set_id": "ws-...",
  "notes": [],
  "coordinate_confidence": 0.92,
  "file_coverage": 1.0
}
```

`ContextItem.status` values: `verified` | `stale_risk` | `needs_refresh`.
Only `status == "verified"` items land in the `verified` list; both
`stale_risk` and `needs_refresh` items land in `stale_risk` (the item's
own `status` field still distinguishes the two). `contradictions` stays
empty until the Phase 2 claims work lands.

### POST /fingerprint

Navigation-first retrieval — scores and metadata without content. Supports `score_floor` filtering and honest accounting (`evaluated_total / above_floor_total / filtered_by_floor / truncated_by_cap`).

## Ingest / Lifecycle

### POST /ingest

Ingest a document or conversation exchange into the knowledge store.

**Request:**
```json
{
  "content": "string",
  "source_id": "/path/to/file.py",
  "source_kind": "code",
  "party_id": "string"
}
```

The documents belong to the caller's party: `party_id`, else the party of
`participant_id`, else the server's own party. With an unknown `participant_id`,
or with `local_federation: false`, they belong to `org:{org_id}` if you send an
`org_id`. Each party has its own copy of a text, and a party's ids do not depend
on what other parties stored. A text that is already stored without an owner
stays unowned and every party can still find it.

A caller that names an identity which leads to no party, such as an unknown
`participant_id` without a `party_id` or `org_id`, gets a **400** and nothing is
stored.

### POST /consolidate

Persist the session buffer back into the knowledge store as new,
distilled documents (co-activation learning). No request body — it
operates on the active session buffer, not a single document. See
[`docs/api/context-endpoint.md`](context-endpoint.md), section 9.4,
for the full contract. (There is no separate `/replicate` route.)

### POST /admin/compact

Compact the knowledge store — run the density gate over all OPEN
documents and demote low-signal ones to EUCHROMATIN/HETEROCHROMATIN.
`?dry_run=true` only counts. Returns `scanned`, `kept_open`,
`to_euchromatin`, `to_heterochromatin`, `skipped_no_embedding` and
`by_reason`. Admin-auth gated. (There is no separate top-level `/compact` route.)

## Admin / Maintenance

### GET /stats

Returns knowledge store size, compression ratio, and tier metrics. The
tier keys are the bare tier names (`open` / `euchromatin` /
`heterochromatin`), not `chromatin_*`-prefixed:

```json
{
  "total_genes": 18547,
  "compression_ratio": 5.0,
  "open": 14200,
  "euchromatin": 3100,
  "heterochromatin": 1247
}
```

### GET /health

Liveness check. Returns `{"status": "ok"}`.

### POST /admin/refresh

Hot-reload cymatix.toml config without restarting the server.

## OpenAI-compatible proxy

### POST /v1/chat/completions

Drop-in replacement for the OpenAI chat completions endpoint. Cymatix intercepts the messages, runs `/context` to build the context window, injects it into the system message, then forwards to the configured downstream model.

```bash
OPENAI_BASE_URL=http://localhost:11437/v1 your-app
```

An optional `party_id` in the body picks the party as on `/context`: the
injected context uses only that party's and unowned documents. It is removed
before the request is forwarded. The saved question and answer belong to that
party too.

(Cymatix does not register a `/v1/messages` route, so pointing
`ANTHROPIC_BASE_URL` at it will not work — the proxy is
OpenAI-chat-completions-shaped only.)
