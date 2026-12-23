# Accepted differences from the Python engine

The Rust engine has to give the same documents, order and text as the Python
engine (`docs/specs/2026-12-23-rust-rewrite-design.md`, section 6). This is the
complete list of exceptions.

- An entry needs an example question, what each engine returns, why matching is
  not worth it, and how many of the 7,039 board questions it affects.
- **Max approves every entry.** Until then it is a bug, not a difference.
- Scores that differ by a relative 1e-9 or less are not differences.

| # | What differs | Example | Board questions affected | Why | Approved |
|---|---|---|---|---|---|

None so far.
