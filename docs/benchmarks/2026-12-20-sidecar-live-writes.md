# Sidecars after writes: receipt (2026-12-20)

**Problem.** One document write marked both native sidecars stale, and only
`cymatix ingest` (or an explicit `rebuild_sidecars()`) rebuilt them. Every
query after a server `/ingest`, MCP ingest, folder sync or saved chat turn read
SQLite tags and FTS5 BM25. Benchmarks run with learning off, so none saw it.

**Change.** Queries keep reading the existing `.tantivy`, with documents
changed since its build masked and scored from an in-memory overlay using the
main index's BM25 statistics. The server rebuilds stale sidecars in the
background after `[ingestion] sidecar_refresh_quiet_s` (30 s) without writes.

## Setup

- Base: beta `52100dbe`, 0 commits behind `origin/beta`. Change: this branch's
  working tree on top of it. Both built from source, native ABI 10.
- Beds: copies of the v0.14 board beds, sidecars built with schema v2. Full
  needle sets: ERB 947k lean (470), SWE-bench (489), EnronQA v2 (500).
- Shipped `cymatix.toml`, model-free rerank, one client, 12 documents,
  `PYTHONHASHSEED=0`, `CYMATIX_DISABLE_LEARN=1`, Windows 11.

## After writes (this branch, against its own clean run)

"Delivered" is the share of questions with a gold document delivered.

| Bed | State | Delivered | Gained / lost | p50 ms | p95 ms |
|---|---|---|---|---|---|
| ERB 947k | clean | .770 | | 70.5 | 183 |
| | 1 new document | .770 | 0 / 0 | 387 | 1,123 |
| | 502 new documents | .770 | 0 / 0 | 476 | 1,329 |
| | after the background refresh | .770 | 0 / 0 | 69.9 | 175 |
| SWE-bench | clean | .593 | | 39.2 | 75 |
| | 1 new document | .593 | 0 / 0 | 76.5 | 107 |
| | 502 new documents | .593 | 0 / 0 | 79.7 | 109 |
| | after the background refresh | .593 | 0 / 0 | 39.4 | 74 |
| EnronQA v2 | clean | .948 | | 19.1 | 40 |
| | 1 new document | .948 | 0 / 0 | 28.2 | 73 |
| | 502 new documents | .948 | 0 / 0 | 27.4 | 70 |
| | after the background refresh | .948 | 0 / 0 | 19.4 | 40 |

The same test on unmodified beta, earlier the same day (its clean p50s were
about 15% lower, host state): one new document took ERB to p50 1,814 ms and
.732 delivered (+9 / -27, p = .004), SWE-bench to 161 ms, EnronQA to 82 ms.

- What is still slow until the refresh is the tag tiers, which read SQL.
- The refresh rebuilt only the tag index (9.9 s on ERB, 0.2 s and 0.6 s on the
  others); the overlay stayed in use for BM25. A BM25 build took 68 to 97 s on
  ERB and is due only after 1,000 changed documents or 10% of the store.
- First query after 501 writes: 19 to 31 ms to build the overlay. After one
  more write: 4 to 7 ms. A warm BM25 search stays at 0.4 to 1.8 ms.

## Clean stores are unchanged

Base and branch alternated twice on the same index files: 0 context and 0
delivered differences on all 1,459 questions. p50 base / branch: ERB 68.1 /
69.2 and 67.3 / 68.9 ms; SWE-bench 38.6 / 39.9 and 39.5 / 38.8; EnronQA 19.0 /
19.3 and 18.7 / 19.0. The check for new writes costs at most about 1.6 ms.

## Limits

- The added documents are short synthetic memos unrelated to the questions.
  They show that existing results are kept; that new, edited and deleted
  documents are found or dropped correctly is covered by
  `tests/test_sidecar_live_writes.py`, not by a benchmark.
- New documents do not change the main index's term statistics until the next
  BM25 build, so scores can differ slightly from a full rebuild.
- The refresh in the table was driven by a script with a fake clock. A real
  server on the SWE-bench bed was checked separately: it returned a document
  posted to `/ingest` on the next `/context` call and refreshed the tag index
  by itself 35 s later. The call had to name the document's `party_id`:
  without one, `/context` does not return documents the server ingested
  without one, on base and branch alike (separate issue). Queries with a
  party filter do not use the tag index, and the table's runs had no party,
  so it does not describe `/context` over HTTP. Queries running during an ERB-size build were not
  timed.
- Windows only. A second process that holds the `.tantivy` open blocks its
  replacement there; the old index plus overlay stays in use.
