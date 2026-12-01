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
| `authority_scan` | the Python head fetch + `_authority_head_boost` in `_apply_authority_boosts` | same rows as `authority_boosts`, read by Rust from the store file through `idx_genes_authority` (same SQL and batches, so the same row order); returns only positive boosts and undecided rows | undecided rows (re-read by Python), stores without the index, `:memory:`/URI/replica stores, selectivity, any scan error |

`authority_scan` links its own SQLite (rusqlite `bundled`) and keeps a small
pool of warm read-only connections per store path; `clear_scan_pool()`
closes them. It reads committed data through its own connection, the same
per-statement visibility the Python fetch has (each batch is its own
autocommit statement there too).

## Adding a kernel

1. Show its Python-CPU share in a profile receipt (issue #552, P0).
2. Factor the Python code into a pure reference function. Keep it.
3. Write parity tests first, including a guard that the kernel actually
   decides realistic inputs natively.
4. Bump `ABI_VERSION` in both `src/lib.rs` and `cymatix_context/native.py`
   whenever a signature or its meaning changes.
5. Attach an A/B receipt (commit SHA, bed identity, `native.status()`).
