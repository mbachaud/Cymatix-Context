# One chunk per source in the delivered seats (`[budget] seat_per_source_cap`, 2026-12-13)

Written by Claude (Opus 5.5) from runs it launched. Summary receipt:
`benchmarks/native/receipts/seat_per_source_cap_2026-12-13.json`.

## Change

The 12 delivered seats often went to several chunks of the same file, so a
packet could hold three slices of one document and miss a second relevant one.
`seat_per_source_cap = 1` keeps at most one chunk per source from the final
order before the tier cut and the delivered-seat floor. On its own that only
empties seats: the candidate refiners truncate the pool to `max_genes`, so
there is nothing deeper to refill from. `seat_cap_pool = 64` therefore raises
`max_genes` to 32 for retrieval (pool 64), applies the cap, and cuts the list
back to the usual length. 0 restores the legacy seats.

Found in the `exp/small-chunks-packet-budget` study (Stage 1b): the cap alone
was +0/−0 everywhere; with the deeper pool it was +18/−0 held-out on v0.14.0.

## Witness

| item | value |
|---|---|
| code | `38c760bf` = `origin/beta` `5ef27f10` (0 behind) + this change. Every dump logged `cymatix_context` from that worktree |
| arms | `cap_off.toml` (seat_per_source_cap = 0) vs `flip_defaults.toml` (no key: shipped 1 / 64), both the v0.14 board baseline config; read back after load |
| beds | the 10 beds of the v0.14.0 release board (`F:/tmp/v014-board-2026-12-09/beds`), `bed_bytes` per run in the receipt |
| questions | the board's needle and gold files; 7,017 questions pair by query text (sha256 per bed in the receipt) |
| runner | `build_context(read_only=True, ignore_delivered=True, max_genes=12)` per question (exp `6a744a1d` `packet_budget/dump_ranked.py`), delivered ids from the packet |
| env | `PYTHONHASHSEED=0`, learn and headroom off, Tantivy on (ABI 10), cover-index autobuild off |
| split | `sha1(query) % 2 == 0` tune, rest held out |
| stats | delivered gold (any gold chunk delivered), paired by question, exact McNemar |

## Result

| bed | n (all) | cap off | cap 1 | all +/− (p) | held-out +/− | chars off → on | p50 ms off → on |
|---|---|---|---|---|---|---|---|
| swebench | 489 | 0.593 | 0.626 | +16/−0 (3e-5) | +7/−0 | 27,859 → 27,749 | 121 → 149 |
| muloc | 680 | 0.407 | 0.429 | +15/−0 (6e-5) | +7/−0 | 28,220 → 28,138 | 167 → 212 |
| coderag_docs | 700 | 0.309 | 0.319 | +7/−0 (0.016) | +3/−0 | 24,747 → 24,521 | 90 → 112 |
| erb947k_lean | 470 | 0.770 | 0.772 | +1/−0 | +1/−0 | 28,956 → 28,989 | 659 → 760 |
| locomo | 2,366 | 0.563 | 0.563 | +1/−0 | +0/−0 | 4,365 → 4,366 | 12 → 20 |
| coderag_solutions, cosqa, enronqa_v2, enronqa_padded, financebench | 2,312 | | | +0/−0 | +0/−0 | within 0.5 % | +5 to +32 |
| **total** | 7,017 | | | **+40/−0** | **+18/−0** | | |

- No question lost a delivered gold chunk on any bed.
- Packet size is unchanged (within 1 %); still 12 seats.
- **Cost: latency.** Retrieval runs 32 deep instead of 12, so p50 rises by
  7–101 ms (about 15–60 %). This host was shared with an ingest build, a GPU
  embed and another dump chain, so treat latency as within-run relative only.
- The gains are where one file splits into many chunks that crowd the top 12
  (code repos, MULoc). Beds with one chunk per file (locomo, cosqa, the
  coderag solutions) barely change.

## Not measured

- Answer quality with the more varied packet.
- Beds built with the rules tagger (every board bed is spaCy-built).

## Revert

`[budget] seat_per_source_cap = 0` skips both the cap and the pool widening, so
the code path is the one before this change (unit-tested in
`tests/test_seat_per_source_cap.py`; not re-measured on the board).
