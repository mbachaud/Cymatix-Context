# Troubleshooting

What goes wrong most often, as symptom and fix. `cymatix status` checks the store,
the settings and the servers, and names the next step.

Commands are for bash unless they say otherwise. The server listens on port
`11437` (`[server] port`), the dashboard on `11438` (`cymatix launcher --port`).

## Server will not start

### Port 11437 is already in use

- **Symptom.** `cymatix: cannot listen on 127.0.0.1:11437: Address already in
  use`.
- **Fix.** Find out who listens (`lsof -nP -iTCP:11437 -sTCP:LISTEN`, or
  `Get-NetTCPConnection -LocalPort 11437`). If it is another Cymatix, use that
  one or end it. Or take another port with `[server] port` or `--port`, and tell
  every client (`apiBase` in Continue, `CYMATIX_MCP_URL`). The launcher uses a
  Cymatix that already runs on its port.

### `this version of Cymatix does not have these, so turn them off`

- **Symptom.** `cymatix serve` ends with this line and names settings, such as
  `ribosome.enabled` or `retrieval.rerank_model`.
- **Fix.** They belong to the Python version. Take them out of `cymatix.toml`.
  What there is instead: [Coming from Python](Coming-from-Python).

### The old version still starts

- **Symptom.** `cymatix --version` says 0.15.0 or older, or does not know
  `--version`; or a chat program starts `python -m cymatix_context.mcp_server`
  and gets `No module named cymatix_context`.
- **Fix.** `cymatix status` says which `cymatix` comes first on the `PATH` and
  which chat programs start the old one. Remove it
  (`pip uninstall cymatix-context`, in the environment it is in), and connect the
  chat programs again with `cymatix mcp install --host NAME`.

### `cymatix.toml` is malformed

- **Symptom.** `cymatix.toml is not valid TOML: line 12: …`, and nothing starts.
- **Fix.** The message names the line. Usual causes: a list without brackets
  (`replicas = ["a", "b"]`), and `\` in a path between `"`; write
  `'C:\Users\me'` or use `/`. A key it does not know is only a warning.

## Runtime and integration

### Ollama unreachable, wrong upstream, or model not pulled

- **Symptom.** `/v1/chat/completions` returns 502.
  `/health` does not ask the model server, so it can be `ok` all the same.
- **Fix.** Confirm Ollama is up (`curl -s http://localhost:11434/api/tags`
  must return JSON), correct `[server] upstream` or
  `CYMATIX_SERVER_UPSTREAM`, and pull the
  model your client asks for. Only the chat proxy needs the model server; search
  never calls it.

### Knowledge store is locked

- **Symptom.** `database is locked` on ingest or
  `/context`, usually with two processes on the same store.
- **Fix.** Stop all but one process pointing at the file, then checkpoint the
  WAL before touching it:

  ```bash
  curl -X POST "http://127.0.0.1:11437/admin/checkpoint?mode=TRUNCATE"
  sqlite3 genomes/main/genome.db "PRAGMA journal_mode; SELECT COUNT(*) FROM genes;"
  ```

  Expected: `wal` followed by an integer document count. One server per store —
  give a side deployment its own file with `CYMATIX_STORE_PATH` (legacy:
  `CYMATIX_GENOME_PATH`).

### `/ingest` returns 409 — the store is frozen

- **Symptom.** `/ingest` (and `cymatix_ingest` over MCP) answers HTTP 409
  `This knowledge store is frozen (read-only)`, and `[sync]` never updates that store.
- **Fix.** The store was frozen from the dashboard's Database panel (0.11.2):
  its sidecar `<store>.db.cymatix.json` carries the Freeze flag. Unfreeze it
  there. The server reads the sidecar at boot, so the change applies on the
  next start.

### `401` from `/ingest`, `/admin/*`, or `/trace/*`

- **Symptom.** Those routes answer 401 while `/context` works.
- **Fix.** `[server] admin_token` is set, and those routes need
  `Authorization: Bearer <token>`. For MCP, set `CYMATIX_ADMIN_TOKEN` in the
  MCP `env` block; the shim sends it on every call (0.11.0 and later).

### A frontier model answers anyway when `/context` returns a miss

- **Symptom.** The response carries `miss { do_not_answer_from_genome: true }`
  and a `<cymatix:no_match reason="..."/>` token, and the model answers from
  its training prior regardless.
- **Fix.** The server-side envelope is enforced; the *prompt-level* contract
  is the caller's responsibility. Put
  the text of [`docs/agent-sdk-fragment.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/agent-sdk-fragment.md)
  into the agent's system prompt,
  register the escalation tools named in `escalate_to`, and make the agent
  loop tool-call-before-answer. Keep `recommendation = "refresh"` (the answer
  is here but stale) distinct from `"escalate"` (the answer is not here).
  See [Agent Contract](Agent-Contract).

### Nearly every query returns `miss { reason: "stale" }`

- **Symptom.** Queries the store clearly covers come back as a stale miss with
  the top source as the refresh target. Typical on a store built on another
  machine, or one that has not been re-ingested for a couple of weeks.
- **Fix.** Under the default `[context] freshness_basis = "clock"`, freshness
  decays with time since verification (a static store reads all-stale about
  15 days after ingest), and in 0.15.0 and earlier a source file this machine
  cannot find counts as stale too (later: `unverified`, which may be answered
  from). Set `freshness_basis = "source"` (opt-in since 0.11.2,
  [#482](https://github.com/mbachaud/Cymatix-Context/issues/482)): a source
  unchanged on disk is verified, a changed one needs refresh, and one that is
  not on this disk is unknown (`stale_risk`) rather than stale.

### "… has been removed" warnings

- **Symptom.** The log warns once that a setting such as
  `retrieval.dense_embedding_enabled` or `ingestion.splade_enabled` has been
  removed and is ignored; `/admin/config-dump` lists it under
  `deprecated_knobs_set`.
- **Fix.** Delete it from `cymatix.toml`. The encoders behind these were removed
  in 0.14.0 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)) and
  had been off for months.

### `GET /trace/{packet_id}` returns 404

- **Symptom.** Responses carry a `packet_id` (and an `X-Cymatix-Packet-Id`
  header), but `GET /trace/{packet_id}` answers `trace not found` and
  `/trace/recent` is empty.
- **Fix.** The id is minted on every `/context` and `/context/packet`
  response; recording is on by default from 0.13.2 (opt-in on 0.13.1 and
  earlier). Check that neither `[trace] enabled = false` nor a
  `CYMATIX_TRACE_ENABLED` value other than `1` turned it off, then restart.
  Packets go to
  `<store dir>/traces` unless `[trace] path` says otherwise; ids from before
  the switch were never written.

## Platform

### `GLIBC_2.28 not found`

- **Fix.** The Linux needs glibc 2.28 or newer: Debian 10, Ubuntu 20.04, RHEL 8.
  On Alpine and others with musl there is no ready-made program; build it with
  `cargo build --release -p cymatix` in `rust/`.

### Windows or macOS warns about an unknown publisher

- **Why.** The programs have no certificate of Microsoft or Apple yet. What the
  scripts and `cymatix update` install is checked by its hash; `update` also
  checks our signature.
- **Fix.** On macOS, for an archive that a browser downloaded:
  `xattr -d com.apple.quarantine cymatix`. Files the install script or pip
  brings do not have that mark.

## Ingest and calibration

### Abstains more, or less, than it used to

- **Symptom.** `/context` finds nothing for questions it used to answer, or the
  reverse, though only the store has grown.
- **Fix.** The limits in `[abstain.<class>]` were fitted to one collection of
  documents. `[abstain] mode = "global"` goes back to the simple rule. There is
  no tool in this version to fit them again.

## Gotchas that look like bugs

- **"No relevant context" on a query you know is covered.** Retrieval matches
  query keywords against the tags assigned at ingest. Add mappings under
  `[synonyms]` in `cymatix.toml` before assuming retrieval is broken.
- **Store path.** The default is `genomes/main/genome.db`, relative to the run
  directory — not the project root. Delete the file to start fresh; it
  auto-creates on first use.
- **Fusion mode.** The default is `"rrf"` (since 2026-07-06; +12pp
  gold-document delivery over additive on the hardest internal bed, 0.74 vs
  0.62). The legacy additive accumulator was removed in 0.14.0 (#593);
  `"additive"` still parses, warns once and runs RRF. Under RRF the abstain gates run ratio-only —
  the absolute floors were calibrated for additive.
- **Session delivery elides repeats.** With
  `[budget] session_delivery_enabled = true`, documents already shipped to a
  session are not shipped again — which looks like missing context in a
  benchmark harness. Pass `ignore_delivered: true` in the `/context` body, or
  turn the flag off, when measuring. (The ~40% multi-turn saving is an
  **unverified design estimate** pending the
  `cymatix_session_tokens_saved_total` counter.)
- **`confidence` is not yet a trust signal.** The know/miss contract *shape*
  is stable and load-bearing, but the scalar is under active recalibration —
  at shipped defaults the KnowBlock does not fire
  ([#287](https://github.com/mbachaud/Cymatix-Context/issues/287),
  [#239](https://github.com/mbachaud/Cymatix-Context/issues/239)). Branch on
  `found` / `reason`. The Rust program has no way to fit it to a
  store.
- **Biology names in the code are not a different system.** `gene`, `genome`,
  and `ribosome` are the same things as document, knowledge store, and
  compressor. Both vocabularies work in code; wire fields and file paths keep
  the legacy spellings by default (`[budget] wire_format = "canonical"` is
  the experimental opt-in for canonical wire names). See [Lexicon](Lexicon).

## Still stuck

`cymatix report` writes one file with versions, settings and the last answers,
without questions, texts, paths or keys, so it is safe to share. Attach it to an
issue at <https://github.com/mbachaud/Cymatix-Context/issues>, or ask on Discord:
<https://discord.gg/pX7x7pA3Da>.

## Go deeper

- [`docs/SETUP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/SETUP.md) — installing, running at login, uninstalling
- [`docs/config-reference.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/config-reference.md) — every setting, default, and env override
- Next: [Getting Started](Getting-Started) · [Configuration](Configuration) · [Observability](Observability) · [Agent Contract](Agent-Contract)
