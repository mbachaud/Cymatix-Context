# Architecture Map

- One program, `cymatix`, written in Rust. It is the command line, the server,
  the MCP server and the launcher.
- One store per server: a **single SQLite file** in WAL mode with an FTS5
  index. Back it up by copying the file; delete it to start fresh.
- The server listens on `127.0.0.1:11437`, the optional launcher on `:11438`.
  The launcher can also run extra servers, one per `[[lanes]]` entry, each on its
  own port and store (0.11.0).
- This page is the *where things live* map. What the code does per turn is
  [Pipeline](Pipeline); what each retrieval signal is, is
  [Retrieval Dimensions](Retrieval-Dimensions).

## The code

All of it is under [`rust/`](https://github.com/mbachaud/Cymatix-Context/tree/master/rust).

| Crate | What is in it |
|---|---|
| `cymatix-core` | The engine: store, ingest, search, assembly. It knows nothing of HTTP |
| `cymatix-server` | The HTTP routes, the chat proxy, MCP, sign-in and metrics |
| `cymatix-plugins` | Finding, checking and running plugins, and the Plugins page |
| `cymatix` | The program: commands, launcher and dashboard, connecting chat programs, update and uninstall |
| `rerank-daemon` | A separate server that re-ranks with a model on a GPU. Nothing uses it in this version |

Where to look in `cymatix-core/src`:

- **Ingest:** `files.rs`, `chunk.rs` and `chunk_code.rs` cut files into
  documents, `tagger/` tags them, `upsert.rs` stores them, `build_sidecars.rs`
  writes the `.tagidx` and `.tantivy` files beside the store.
- **A question:** `signals.rs` and `tiers.rs` find candidates, `rank.rs` and
  `kernels/` order them, `budget.rs` and `assemble.rs` make the text,
  `know.rs` decides between `know` and `miss`. `window.rs` runs `/context`,
  `packet.rs` runs `/context/packet`.
- **Settings:** `config.rs`. The [settings reference](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/config-reference.md)
  is written from it.
- **The store:** `schema.json` and `schema.rs`, `store.rs`, `writer.rs`,
  `upkeep.rs`.
- **Folders:** `sync.rs`. **Traces:** `trace.rs`. **Names in answers:**
  `wire.rs`.

The desktop app is in [`desktop/`](https://github.com/mbachaud/Cymatix-Context/tree/master/desktop) and runs the launcher. The
engine gives the same answers as the Python version before it when it is set to
[learn and rank like it](Coming-from-Python#answers-that-differ), which is checked against recorded answers in [`tests/parity`](https://github.com/mbachaud/Cymatix-Context/tree/master/tests/parity).

## The knowledge store

Everything is one file. The table names below are the literal SQL identifiers,
which keep their legacy spellings; the software meaning is on the left.

| What it holds | Table |
|---|---|
| Documents — the primary node | `genes` |
| Full-text index over document content | `genes_fts` (FTS5 virtual table) + `genes_fts_vocab` |
| Tag index — the exact/prefix lookup tier | `promoter_index` |
| Compound path-and-key lookup (old stores only; the PKI tier was removed in 0.14.0) | `path_key_index` |
| Sparse expansion terms (old stores only; SPLADE removed in 0.14.0) | `splade_terms`, `splade_term_df` |
| Spectral co-activation edges | `harmonic_links` |
| Shared-entity edges | `entity_graph` |
| Semantic relations between documents | `gene_relations` |
| Symbol definitions for code chunks | `symbol_defs` |
| Cross-bundle links from OKF ingests | `okf_links` |
| Attribution — who authored which document | `gene_attribution` |
| Identity registry | `orgs`, `parties`, `participants`, `agents` |
| What each session has already been delivered | `session_delivery_log` |
| Human-in-the-loop pause events | `hitl_events` |
| Store health snapshots, calibration rows, CWoLa traces | `health_log`, `genome_calibration`, `cwola_log` |
| Delta-sync tracking (created on first use when `[sync]` is on) | `sync_tracked`, `sync_gene_owner`, `sync_lock` |

### A document row

Each document carries its content plus the derived structures the retrieval
signals read:

- **Content** — the full original text, and a dense summary of it.
- **Weighted term labels** and a **tag block** of domains and entities, both
  produced by the ingest tagger. These feed D1 and D2.
- **Extracted key-value pairs**, which feed the health/ellipticity
  diagnostics (they fed the path-key tier until it was removed in 0.14.0).
- **Legacy vector columns.** Stores built on 0.13.1 or earlier may hold a
  20-dimension SEMA vector and a 1024-dimension BGE-M3 vector. Both encoders
  were removed in 0.14.0 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)):
  nothing writes these columns now, and of the two only the SEMA vector is
  still read (by TCM, when present).
- **Access metadata** — a ring buffer of recent access timestamps, a decay
  score, and the per-document co-activation list. This is D4.
- **Provenance**, auto-populated at ingest from the source path: source kind
  (code / config / doc / log / db), a volatility class that sets the freshness
  half-life, and observed-at / last-verified-at timestamps. These are what the
  freshness gate and the `/context/packet` weighing layer read.
- **Lineage** — a monotonic version and a pointer to the document this one
  supersedes.

### Lifecycle tiers

Documents sit in one of three accessibility tiers. **Content is preserved
across all three** — the tier changes what gets queried, not what is kept.

| Tier | Column value | Legacy name | Default retrieval |
|---|---|---|---|
| Hot | `chromatin = 0` | OPEN | Always queried |
| Warm | `chromatin = 1` | EUCHROMATIN | Queried with hot |
| Cold | `chromatin = 2` | HETEROCHROMATIN | Excluded. The opt-in cold tier that searched it by SEMA vector was removed in 0.14.0 (#593) |

A density gate assigns the tier at ingest, and the working-set access rate can
pull a document back toward hot as it gets used. Delta sync's tombstones are
cold-tier moves too: a superseded chunk keeps its content and drops out of
default retrieval.

### Edges between documents

| Edge | Where it lives | Meaning |
|---|---|---|
| Co-activation | Per-document access metadata | "Retrieved together in the same query" |
| Harmonic link | `harmonic_links` | Spectral similarity from the cymatics spectrum, weighted |
| Entity link | `entity_graph` | The two documents share a named entity |
| Supersession | Document lineage column | Newer version of the same content |
| Relation | `gene_relations` | `entails` / `contradicts` / `neutral` |

**Ingest-cost knob — shipped off in 0.9.1
([#412](https://github.com/mbachaud/Cymatix-Context/pull/412)), on by default in 0.9.2
([#425](https://github.com/mbachaud/Cymatix-Context/pull/425)).** On
entity-hub-heavy corpora the auto-linker sweeps every posting row of every
probe entity before grouping, which made entity auto-linking 89.5% of writer
wall time on the EnronQA bed. `[ingestion] entity_autolink_hub_cutoff`
(**default `200` since 0.9.2; `0` = off = legacy, byte-identical**) drops
entities whose posting count exceeds the bound from the probe set. The
read-only replay receipt at cutoff 200: **0.53% of distinct entities hold
56.9% of all postings**; mean per-link cost falls **210.5 ms → 0.62 ms
(~340×)**. **The edge delta is why the knob shipped off first** — the same
replay lost **3,143 of 4,842** COVER relation edges (gaining 1,168). Those
edges are default-inert at query time, but a substantial edge-set change is
not something to ship silently, so the flip waited for two receipts: a paired
retrieval A/B on EnronQA (0/500 delivered flips, ledger row
`2026-08-30-entity-hub-cutoff-retrieval-ab`) and a post-tagger-v2 re-measure
showing the hubs persist (0.22% of entities hold 30.1% of postings at cutoff
200; per-link 4.15 → 0.42 ms at 85k, ledger row
`2026-08-31-entity-hub-cutoff-reprobe-85k`). Opt out with
`entity_autolink_hub_cutoff = 0` — see [Configuration](Configuration).

**0.9.1 tag hygiene
([#413](https://github.com/mbachaud/Cymatix-Context/pull/413)).** The ingest
tagger previously extracted email and MIME header plumbing as entities, with
spans crossing newlines into multi-line garbage. Those hubs are now rejected.
Because tags are part of a bed's content digest, this ships as
`TAGGER_VERSION = 2` and is recorded per bed: **beds built with tagger v1 are
not tag-comparable with v2 beds**, by design. A 2,000-file before/after receipt
measured entity-edge rows −16.7% and multi-line entities 2,818 → 0, with
document ids unchanged. The comparability rule is in
[`BASELINES.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/benchmarks/BASELINES.md).

## Session registry

Multiple agent sessions can share one server, and the registry is how they see
each other and tag what they write. It adds three concepts on top of the store:
a **party** (the stable principal — a human, tenant, or device context), a
**participant** (a live actor under that party, such as one editor panel or one
sub-agent), and an **authored-documents** view that returns a handle's most
recent documents in reverse-chronological order with no retrieval scoring at
all — a deliberate bypass for short broadcasts that BM25 would otherwise bury
under larger documents. Participants heartbeat and age through
active → idle → stale → gone; attribution survives that turnover because the
party, not the participant, is the durable identity. Everything is additive: an
ingest with an unknown participant still succeeds, just untagged. **There is no
authentication** — parties are self-asserted on registration, which is
acceptable for the single-user localhost case the layer was built for and is
not acceptable beyond it. Endpoints and schema:
[`docs/architecture/SESSION_REGISTRY.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/architecture/SESSION_REGISTRY.md);
the identity vocabulary is on [Lexicon](Lexicon).

## Launcher

`cymatix launcher` starts the server and keeps it running. It has a dashboard on
`:11438`: sessions, documents, sync, plugins, support, and the numbers of the
store. It talks to the server over HTTP only, so it keeps working while the server
is stopped, and it takes over a server that already runs on the port. It answers
only this computer. `cymatix launcher install-service` writes what starts it at
login, and leaves switching that on to you. The window and the tray icon are in
the desktop app.

Since 0.11.0 the launcher also supervises **lanes**: each `[[lanes]]` entry is
one more server on its own port and its own store directory, and
`genome_source = "snapshot:<lane>"` serves a consistent copy of another lane's
store so a newer version never writes to the live one.
Lane keys: [Configuration](Configuration); `cymatix compare` and
`cymatix mcp install --lane`: [CLI](CLI).

## Storage notes

- **One file, WAL mode.** Default path `genomes/main/genome.db`, relative to
  the run directory. WAL means readers do not block the writer, so `cp` while
  the server is running is a safe backup.
- **FTS5 for lexical retrieval**, over an index that carries its own copy of
  the content. The 2026-08-06 storage audit measured 8.67 GB of a 49.4 GB bed
  as that redundant shadow copy and called an external-content rebuild a
  signal-neutral trim — a dated finding on that bed, and the rebuild it
  recommends has not shipped.
- **Maintenance is explicit**, not magic: `POST /admin/vacuum` reclaims pages,
  `/admin/compact` runs a compaction pass, `/admin/checkpoint` forces a WAL
  checkpoint, and `/admin/swap-db` hot-swaps the file without a restart. Scope
  `/admin/swap-db` with `[server] swap_db_roots` and gate the mutating surface
  with `[server] admin_token` — see [Configuration](Configuration).
- **Per-store settings (0.11.2).** An optional sidecar
  `<store>.db.cymatix.json` beside each store holds its auto-sync folders and a
  **Freeze** flag. A frozen store opens read-only: documents, tiers, links and
  health records are not written (including by queries, compaction and
  tombstoning), its sync is off, and `/ingest` answers 409.
  Session, delivery-log and query-log tables still write, so the file is not
  byte-identical after use. With no sidecar nothing changes.
- **Ports.** `11437` server, `11438` launcher, `11439` the server for benchmarks
  ([#376](https://github.com/mbachaud/Cymatix-Context/issues/376)), `11441` MCP
  over HTTP. Extra lanes take the ports you name. Two lanes on one port and the
  reserved `11438`, `11440` and `8787` are refused.

## Go deeper

- [`docs/architecture/SESSION_REGISTRY.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/architecture/SESSION_REGISTRY.md) — party/participant schema, endpoints, TTL and sweep, the deferred trust model
- [`docs/architecture/FEDERATION_LOCAL.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/architecture/FEDERATION_LOCAL.md) — the four-layer attribution model every ingest writes through
- [`docs/archive/python/architecture/`](https://github.com/mbachaud/Cymatix-Context/tree/master/docs/archive/python/architecture) — the store as a graph, the lanes of the pipeline and the launcher, as written for the Python version
- Next: [Pipeline](Pipeline) · [Retrieval Dimensions](Retrieval-Dimensions) · [Configuration](Configuration) · [Lexicon](Lexicon)
