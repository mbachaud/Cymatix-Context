# cymatix-native (EXPERIMENTAL)

Optional Rust kernels for cymatix-context. The tracking issue is
[#552](https://github.com/mbachaud/Cymatix-Context/issues/552): a
receipt-gated, component-level port. A component moves to Rust only when a
measurement shows it pays for itself.

cymatix-context never depends on this package. Without it, every caller
runs the pure-Python code, which stays the reference implementation.

## Build and install

Needs a Rust toolchain (stable) and maturin:

```powershell
pip install "maturin>=1.8,<2"
pip install ./native            # build + install into the active env
# or: maturin build --release -m native/Cargo.toml -o dist
```

`cargo test --manifest-path native/Cargo.toml` runs the kernel unit tests
without linking Python (the binding sits behind the `python` feature, which
maturin turns on).

## Runtime

- The extension is used whenever it is importable. Set `CYMATIX_NATIVE=0` to
  turn it off.
- `cymatix_context/native.py` is the only import point. It checks
  `ABI_VERSION` and ignores a mismatched wheel with a warning.
- `GET /admin/config-dump` reports `engine.native`: whether the extension
  loaded, and why or why not. Cite that in receipts.

## Kernel contract

Each kernel decides an item only where it reproduces the Python reference
exactly, and returns `None` for that item otherwise. The Python reference
then decides those items. Results are therefore identical with or without
the extension. Parity tests compare the two on adversarial inputs: Unicode
case mapping, JSON escapes, odd JSON shapes, Unicode digits. A guard test
checks that real model-serialized rows are decided natively, so a kernel
that returned `None` for everything would fail.

| Kernel | Python reference | Decides natively | Hands back to Python |
|---|---|---|---|
| `authority_boosts` | `knowledge_store._authority_row_boost` | ASCII source paths, compact `{"domains":[...]` and `{"created_at":N` prefixes | non-ASCII text, escapes, other JSON shapes, selectivity weighting |
| `authority_scan` | the Python head fetch + `_authority_head_boost` in `_apply_authority_boosts` (and optional `access_rate` index prefilter) | same rows as `authority_boosts`, read by Rust from the store file through `idx_genes_authority` (same SQL and batches, sharded along batch boundaries across pooled read-only connections for large pools, so exact row order is preserved); returns `(hits, access_maybe)` | undecided rows (re-read by Python), stores without the index, `:memory:`/URI/replica stores, selectivity, any scan error |
| `tag_postings_scan` | `knowledge_store._tag_postings` (+ `lex_anchor` term DF) | runs `valid_sql` + `rows_sql`, filters live postings, sorts per-term lists ascending, and counts per-term distinct non-NULL `gene_id`s in Rust with the GIL released | `:memory:`/URI/replica stores, any SQL/type error (whole-call fallback to Python) |
| `tag_prefix_scan` | Tier-2 prefix-tag SQL + scoring in `query_docs` | runs `_tag_prefix_sql` and computes `match_count * tag_prefix_weight` in Rust with the GIL released | `:memory:`/URI/replica stores, any SQL/type error (whole-call fallback to Python) |
| `tag_exact_and_lex_scan` | Tier-1 `tag_exact` (including `tag_idf_enabled` and `tag_df_cap`) + `lex_anchor` in `query_docs` | streams `rows_sql` first, interns unique `gene_id`s to dense integers, validates them in parallel 500-id `IN (...)` batches across pooled read-only connections (`CYMATIX_NATIVE_SCAN_WORKERS`), and computes `tag_exact` (with optional IDF weighting and `tag_df_cap` filtering) + `lex_anchor` IDF boosts in one GIL-free Rust pass | `:memory:`/URI/replica stores, any error (fallback to `_tag_postings_with_df`) |
| `NativeRrfFuser` | `cymatix_context.retrieval.fusion.Fuser` | sorts tiers by `(-score, gene_id asc)`, accumulates `weight / (k + rank)` with `gate_top_m`/`gate_min_score` in Rust, and projects only `scores_for_ids(eligible_ids)` across PyO3 | `NaN` or non-string/float inputs (hydrates Python `_scores` and falls back seamlessly) |
| `bm25_search_shards` | Per-shard score merge (`ShardRouter`, `retrieval/cross_shard.py`) | `bm25_search` over several v1 or v2 indexes, scored with their summed statistics so scores compare across shards | any shard without a current `<db_path>.tantivy`, shards with different schemas |
| `bm25_build_from_sqlite` / `bm25_search` | SQLite FTS5 BM25 shortlist / prefilter (`_bm25_candidate_set`, Tier-3 `_run_fts_fetch`) | **Opt-in** Tantivy Block-Max WAND BM25 sidecar at `<db_path>.tantivy` (enabled only when the sidecar exists and `CYMATIX_TANTIVY != 0`); uses `Unicode61Tokenizer` + `LowerCaser`, indexes `(content, complement)` with positions for phrase queries, and caches mmap `IndexReader`s (`clear_bm25_pool`) | no `<db_path>.tantivy` directory, `CYMATIX_TANTIVY=0`, `:memory:`/URI/replica stores, any sidecar error (falls back to SQLite FTS5) |

`authority_scan` links its own SQLite (rusqlite `bundled`) and keeps a bounded
pool of warm read-only connections per normalized store path; `clear_scan_pool()`
closes them. It defaults to serial (`CYMATIX_NATIVE_SCAN_WORKERS=1`); set
`CYMATIX_NATIVE_SCAN_WORKERS=auto` (up to 4 workers for pools ≥ 4,000) or an
integer `1..8` to opt into parallel batch scanning (dividing negative-KiB
`cache_size` across active workers). It reads committed data through its own
connections, the same per-statement visibility the Python fetch has (each batch
is its own autocommit statement there too).

## Adding a kernel

1. Show its Python-CPU share in a profile receipt (issue #552, P0).
2. Factor the Python code into a pure reference function. Keep it.
3. Write parity tests first, including a guard that the kernel actually
   decides realistic inputs natively.
4. Bump `ABI_VERSION` in both `src/lib.rs` and `cymatix_context/native.py`
   whenever a signature or its meaning changes.
5. Attach an A/B receipt (commit SHA, bed identity, `native.status()`).
