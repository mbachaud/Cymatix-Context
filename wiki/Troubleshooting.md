# Troubleshooting

The failure modes that recur across user reports and git history, condensed to
symptom → fix. Sections are in the same order as
[`docs/TROUBLESHOOTING.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/TROUBLESHOOTING.md),
which is ordered by observed frequency in the issue tracker and carries the
full **Symptom / Cause / Fix / Verify / Prevention** treatment for each entry.
Entries for behaviour new in 0.11.x (hang fix, `401`s, frozen stores,
all-stale misses, packet traces) have no counterpart there yet.

Conventions: snippets are bash unless noted; on Windows use the PowerShell
equivalent (`$env:VAR=...`, `Get-Process`). The default proxy port is `11437`
(`[server] port` in `cymatix.toml`) and the default launcher UI port is
`11438` (`cymatix-launcher --port`).

## Server will not start

### Port 11437 is already in use

- **Symptom.** `OSError: [Errno 98] Address already in use` (POSIX) /
  `[WinError 10048]` (Windows), or `SupervisorError: Port 127.0.0.1:11437 is
  already in use by a non-cymatix process.`
- **Fix.** Identify the listener (`lsof -nP -iTCP:11437 -sTCP:LISTEN`, or
  `Get-NetTCPConnection -LocalPort 11437`), kill it if it is a stray cymatix
  process, or move cymatix to another port via `[server] port` — then update
  every client (Continue `apiBase`, `CYMATIX_MCP_URL`, retriever callers).
  The launcher auto-adopts an orphan cymatix on the same port; bare `uvicorn`
  does not.

### Missing extras

- **Symptom.** Install succeeds but startup fails on
  `ImportError: No module named 'sentence_transformers' / 'spacy' /
  'tree_sitter'`, or `cannot import name 'CpuTagger'`.
- **Fix.** The base wheel ships only the proxy spine; encoders, taggers,
  launcher, and codec live behind extras. Install the set that matches your
  deployment — `pip install -e ".[cpu,plr]"` (lean),
  `".[cpu,plr,launcher,launcher-tray]"` (desktop), or `".[all]"` — and
  restart. The `cpu` extra and `python -m spacy download en_core_web_sm` are
  needed only with `[ingestion] tagger_impl = "spacy"`, or on 0.13.1 and
  earlier, where spaCy is the only tagger. Verify with
  `python -c "import cymatix_context; print(cymatix_context.CpuTagger)"`. On
  0.13.1 and earlier a `None` means `spacy` or the pipeline is missing; from
  0.13.2 the class imports without spaCy, so a `None` points at another
  import failure in the server log. On 0.13.3 and earlier the proxy also
  wanted `embeddings` for the SEMA cache; SEMA was removed in 0.14.0
  (#593), so that reason is gone.

### `cymatix.toml` is malformed

- **Symptom.** `cymatix.toml is malformed (...) — using defaults` in the log,
  or `ConfigError: [abstain].mode='per_classifier' requires an
  [abstain.default] block`.
- **Fix.** Validate with
  `python -c "import tomllib; tomllib.load(open('cymatix.toml','rb'))"`. The
  usual causes: lists without brackets (`replicas = ["a", "b"]`), sub-tables
  interleaved with other sections instead of following their parent, and a
  deprecated `[compressor] device` (legacy: `[ribosome] device`) that should
  move to `[hardware]`. On the malformed path the loader silently falls back
  to defaults — port 11437, store path `genomes/main/genome.db` relative to
  cwd — which is rarely what you configured; the `[abstain]` case refuses to
  boot instead.

## Runtime and integration

### Ollama unreachable, wrong upstream, or model not pulled

- **Symptom.** `/v1/chat/completions` returns 502 or `httpx.ConnectError`.
  With the compressor enabled, `/health` also shows
  `"upstream_state": "unreachable"` (`"status": "degraded"`) and compressor
  calls raise `TranscriptionError`. With the compressor disabled (the
  default) `/health` does not probe the upstream and reports `"inactive"`,
  so a healthy `/health` does not prove the chat proxy can reach Ollama.
- **Fix.** Confirm Ollama is up (`curl -s http://localhost:11434/api/tags`
  must return JSON), confirm the URL cymatix is actually using via the
  `upstream` field of `/health`, correct `[server] upstream` or
  `CYMATIX_SERVER_UPSTREAM`, and pull the models you configured. Note the
  retrieval path itself never calls the upstream — this affects the chat
  proxy and the optional compressor only.

### The server stops answering, `/health` included

- **Symptom.** Under concurrent `/context` traffic the server wedges: every
  endpoint, `/health` included, stops responding until it is restarted. Seen
  with Python 3.14's `sqlite3`.
- **Fix.** Upgrade to 0.11.1 or later. Before that, a `/context` request
  could read through the shared writer connection while another request held
  the write lock mid-update; reads now use a per-thread connection.

### Knowledge store is locked

- **Symptom.** `sqlite3.OperationalError: database is locked` on ingest or
  `/context`, usually with two processes on the same store or a backfill
  script writing while the server is up.
- **Fix.** Stop all but one process pointing at the file, then checkpoint the
  WAL before touching it:

  ```bash
  curl -X POST "http://127.0.0.1:11437/admin/checkpoint?mode=TRUNCATE"
  sqlite3 genomes/main/genome.db "PRAGMA journal_mode; SELECT COUNT(*) FROM genes;"
  ```

  Expected: `wal` followed by an integer document count. One server per store —
  give a side deployment its own file with `CYMATIX_STORE_PATH` (legacy:
  `CYMATIX_GENOME_PATH`). Run long backfills against a snapshot copy and
  hot-swap during a maintenance window.

### `/ingest` returns 409 — the store is frozen

- **Symptom.** `/ingest` (and `cymatix_ingest` over MCP) answers HTTP 409
  `This knowledge store is frozen (read-only)`; `/consolidate` does the same,
  and `[sync]` never updates that store.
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
  is the caller's responsibility. Prepend
  `cymatix_context.agent_prompt.full_fragment()` to the agent's system prompt,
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

### "dense_embedding_enabled has been removed" warning

- **Symptom.** The log warns once that `retrieval.dense_embedding_enabled` (or
  `ingestion.dense_embed_on_ingest`) has been removed and is ignored, and
  `/admin/config-dump` lists it under `deprecated_knobs_set`.
- **Fix.** Delete the key from `cymatix.toml`. BGE-M3 dense retrieval was
  removed in 0.14.0
  ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)); it had been
  off by default since 2026-08-15. A config that sets one of the deleted dense
  or ANN tuning keys (`dense_model`, `ann_threshold_mode`, ...) gets the
  loader's "Unknown keys" warning instead. To run dense again, use 0.13.1 or
  tag `tombstone/encoders-v0.13.1`.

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

### FTS5 missing on macOS

- **Symptom.** `sqlite3.OperationalError: no such module: fts5`, or
  "FTS5 not available — content search disabled" in the log, and the
  full-text tier silently drops out of the fusion ranker.
- **Fix.** Apple's bundled CPython links a stripped system SQLite. Install
  `brew install sqlite`, rebuild or reinstall Python against it (pyenv needs
  `LDFLAGS` / `CPPFLAGS` pointing at the brewed prefix), recreate the venv,
  reinstall. Never use `/usr/bin/python3` for cymatix.

### Python 3.14 wheel mismatches for torch / pystray

- **Symptom.** `Could not find a version that satisfies the requirement
  torch`, `Failed building wheel for pystray`, or an import-time segfault.
- **Fix.** Build a venv on 3.12 or 3.13 and reinstall. If you must stay on
  3.14, install only `".[cpu,plr]"` — the proxy and CPU encoders work,
  the tray and the DeBERTa backend do not.

### Tray icon missing on Linux or macOS

- **Symptom.** `--tray requires pystray + Pillow`, or the launcher starts and
  the dashboard works but no icon appears in the panel.
- **Fix.** `pystray` is LGPL-3 and ships only via the opt-in extra:
  `pip install "cymatix-context[launcher-tray]"`. On GNOME 3.26+ also install
  and enable `gnome-shell-extension-appindicator`, then log out and back in;
  Wayland-only sessions need a StatusNotifier bridge such as waybar. Verify
  with
  `python -c "from cymatix_context.launcher.tray import is_tray_available; print(is_tray_available())"`.

## Ingest and calibration

### spaCy NER model not downloaded — `/ingest` returns 422

- **Applies to** `[ingestion] tagger_impl = "spacy"` (or
  `CYMATIX_TAGGER_IMPL=spacy`), and to every install on 0.13.1 and earlier.
  From 0.13.2 the default rules tagger has no model to download: if you did
  not opt into spaCy, check that `CYMATIX_TAGGER_IMPL` is unset.
- **Symptom.** Every `/ingest` POST returns HTTP 422 and nothing is ingested;
  the error body names the fix. On a contributor install the ingest-path tests
  skip with the same message.
- **Fix.** `python -m spacy download en_core_web_sm`, then restart — the
  tagger's pipeline cache is process-local. Re-send every document whose
  ingest failed; none of them were stored
  ([#313](https://github.com/mbachaud/Cymatix-Context/issues/313)). Or go
  back to the default rules tagger (remove `tagger_impl = "spacy"`, unset
  `CYMATIX_TAGGER_IMPL`); the two taggers build different stores, so re-ingest
  anything you need to compare.

### `tagger_impl must be 'rules' or 'spacy'`

- **Symptom.** The server or CLI exits at config load with
  `ValueError: [ingestion] tagger_impl must be 'rules' or 'spacy'`. Or config
  loads with a `CYMATIX_TAGGER_IMPL=... must be 'rules' or 'spacy'` warning
  and the first ingest then fails with
  `ValueError: CYMATIX_TAGGER_IMPL must be 'spacy' or 'rules'`.
- **Fix.** Set `tagger_impl` to `"rules"` or `"spacy"`, or unset
  `CYMATIX_TAGGER_IMPL`, and restart. Unlike most keys, a bad value here is
  an error rather than a warning.

### Calibration drift — `per_classifier` floors gone stale

- **Symptom.** `/context` abstains on queries it used to answer (or the
  reverse) and bench retrieval rates drift while no code has changed.
- **Fix.** The `[abstain.<cls>]` floors are fit empirically against a bench
  JSONL; a corpus that has grown or shifted topic mix invalidates them, and
  the loader accepts stale values without warning. Regenerate the located
  bench, re-run `scripts/calibrate_thresholds.py`, diff the new floors against
  the live ones (drift > 0.10 is suspicious), and paste them in. Falling back
  to `[abstain] mode = "global"` restores the pre-calibration behavior while
  you investigate. Recalibrate after any large ingest, shard split, compressor
  model change, or fusion-mode flip.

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
- **Sharded corpora.** On 0.14.0 and earlier, `CYMATIX_USE_SHARDS=1` refuses
  most queries and skips shards that hold the answer; upgrade.
  From 0.14.1 a sharded store delivers about as much as a single store on the
  three beds compared (gold document delivered, sharded against single:
  CodeRAG docs 221 / 212 of 709, SWE-bench 296 / 286 of 489, CodeRAG
  solutions 663 / 663; [#649](https://github.com/mbachaud/Cymatix-Context/pull/649)).
  Queries are several times slower: median 433 ms against 69 ms on SWE-bench.
  It needs the native extension and a current text index on every shard;
  without them the older, weaker merge runs. The ~31pp recall@10 gap measured
  earlier on the xl bed ([#275](https://github.com/mbachaud/Cymatix-Context/issues/275)) has
  not been re-run. Prefer a single store when query speed matters.
- **"Too many open files" on a large sharded store (Linux).** An open shard
  holds about 17 file handles. From 0.14.1 opening the store raises the
  process's own limit ([#651](https://github.com/mbachaud/Cymatix-Context/pull/651)); if the log
  warns that it is still too low, raise the system's hard limit (`ulimit -Hn` shows it).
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
  `found` / `reason`. The opt-in `[know] model = "lanes"` (0.11.2) can be
  calibrated per store with `scripts/calibrate_know_store.py`, which writes
  no floor when the store cannot reach the target precision.
- **Biology names in the code are not a different system.** `gene`, `genome`,
  and `ribosome` are the same things as document, knowledge store, and
  compressor. Both vocabularies work in code; wire fields and file paths keep
  the legacy spellings by default (`[budget] wire_format = "canonical"` is
  the experimental opt-in for canonical wire names). See [Lexicon](Lexicon).

## Still stuck

If your symptom is not above and `/health` reports a non-zero document count
with `"status": "ok"`, open an issue at
<https://github.com/mbachaud/Cymatix-Context/issues> with `/health`, `/stats`,
the relevant log lines, and your `cymatix.toml` with secrets redacted. Or ask
on Discord: <https://discord.gg/pX7x7pA3Da>.

## Go deeper

- [`docs/TROUBLESHOOTING.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/TROUBLESHOOTING.md) — the full symptom / cause / fix / verify / prevention document
- [`docs/SETUP.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/SETUP.md) — prerequisites, extras matrix, and the silent-failure section
- [`docs/operator-runbooks.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/operator-runbooks.md) — backfill and calibration runbooks with rollback steps
- [`docs/config-reference.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/config-reference.md) — every setting, default, and env override
- Next: [Getting Started](Getting-Started) · [Configuration](Configuration) · [Observability](Observability) · [Agent Contract](Agent-Contract)
