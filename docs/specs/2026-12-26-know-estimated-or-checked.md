# Proposal: a "know" says whether it was estimated or checked (2026-12-26)

Written by Claude (Opus 5.6). **Not built and not decided.** What is built, marks and `[know] require_marks`, is in
[Configuration](../../wiki/Configuration.md). Numbers: `benchmarks/native/receipts/know_marks_2026-12-26.json`.

## The question

Max: marks are to be required for know/miss to count as accurate, and automatic know may be used where it is right more
than 80% of the time. A store without marks cannot tell whether that is so for itself. On 34 stores it had not seen,
automatic know was at 80% or above on 27 on `/context` and 22 on packets, and below on 5 and 7. The others never said
`know`. Nothing the store can see separates the two kinds: two rounds of looking for it failed.

## What I propose

1. **`know` gets a field `basis`:** `"estimated"` when only the store itself vouches for it, `"checked"` when enough marks do.
   `found` stays `true` for both.
2. **Without marks,** `self_calibrate` goes on as it does now, and every `know` it gives is `"estimated"`.
3. **A short check comes first.** The store offers up to 30 random answers *that it called known*. If they make it less than
   70% likely that 80% are right, estimated `know` stops.
4. **With 30 marks on random questions** the strict rule takes over, and its `know` is `"checked"`.
5. `require_marks = true` stays the setting for who wants checked ones only.

## Why the short check draws from known answers

A store calls few of its answers known, so marks on random questions say little about those. On the 34 stores, with the
benchmark's labels as marks and 40 splits each (share of the runs that said `know`):

| Marks | Runs silenced at stores under 80% | at the others | Known answers kept | Right, of those kept |
|---|---:|---:|---:|---:|
| None, `/context` | 0% | 0% | 100% | 91.1% |
| 30 on random questions | 96% | 57% | 64% | 96.9% |
| 30 on random known answers | 87% | 8% | 90% | 95.6% |
| None, packets | 0% | 0% | 100% | 90.1% |
| 30 on random questions | 97% | 54% | 52% | 95.2% |
| 30 on random known answers | 90% | 7% | 87% | 94.0% |

These stores were all used before and I looked at three levels (50%, 70%, 80%) before naming 70%, so this shows that
the idea can work and is no test of it. Real marks are also less exact than labels. Before it is built, the rule has to
be written down and tried on questions nobody has used.

Marks on known answers must not count for the strict rule: they are not random questions. A mark would have to record
which of the two draws it came from.

## What an existing caller sees

- **One that only reads `found`** sees no difference between the two, and trusts an estimated `know` like a checked one.
  That is today's behaviour with `self_calibrate = true`. For such a caller the short check is the only protection.
- **One that reads `confidence`** gets the store's own estimate for an estimated one (0.85 or more, also at a store where 5% are right)
  and what the marks say for a checked one. Two numbers with such different backing under one name mislead, which is
  why `basis` has to be there from the start.
- **A new field breaks nobody** who ignores unknown fields. The Python version has a fixed `KnowBlock` and would need the field too,
  or the difference written down in `rust/ACCEPTED_DIFFERENCES.md`.
- **The other way,** an estimated one as `miss` with a new reason such as `unchecked`, is safer for callers that only read `found`, but
  takes away the automatic `know` that is wanted above 80%, and older clients treat an unknown reason as an abstention.

Agents should be told in `wiki/Agent-Contract.md`: answer from a `"checked"` know; with an `"estimated"` one, answer and name the source.

## To decide

- Is an estimated `know` with `found: true` right for callers that read nothing else, or should those get a `miss` until the short check is done?
- Should a store be allowed to give estimated ones before anybody has marked anything?
