# A "know" says whether it was estimated or checked (2026-12-26)

Written by Claude (Opus 5.6). **Decided and built.** Max chose "Yes, labelled 'estimated'" to the question whether automatic `know` may be
given before a store has any marks. How to use it: [Configuration](../../wiki/Configuration.md), `[know] self_calibrate`. Its test:
[2026-12-26-know-estimated.md](../benchmarks/2026-12-26-know-estimated.md).

## The question

Max: marks are to be required for know/miss to count as accurate, and automatic know may be used where it is right more
than 80% of the time. A store without marks cannot tell whether that is so for itself. On 34 stores it had not seen,
automatic know was at 80% or above on 27 on `/context` and 22 on packets, and below on 5 and 7. The others never said
`know`. Nothing the store can see separates the two kinds: two rounds of looking for it failed.

## What it does

1. **`know` gets a field `basis`:** `"estimated"` when only the store itself vouches for it, `"checked"` when enough marks do.
   `found` stays `true` for both.
2. **Without marks,** `self_calibrate` goes on as it does now, and every `know` it gives is `"estimated"`.
3. **A short check comes first.** The store offers up to 30 random answers *that it called known*. If they make it less than
   70% likely that 80% are right, estimated `know` stops. It is looked at from 10 answers on, after each finished draw.
4. **With 30 marks on random questions** the strict rule is asked as well, and what it lets through is `"checked"`. The rest that the store lets
   through stays `"estimated"`: the strict rule often says nothing at first, and marking must not take away what worked.
   If these marks make it less than 10% likely that 80% are right, the estimate stops, too.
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

These stores were all used before, and the levels were chosen on them. The rule was then fixed and tried once on questions nobody had read, see
the write-up.

Marks on known answers do not count for the strict rule: they are not random questions. Each mark records which of the two draws it came from. A
question can be in both.

## What happens later

- **The check went well, and there are fewer than 30 random marks:** everything stays `"estimated"`. The check shows that the estimate is good
  enough to go on, not where the line should be, and it says nothing about answers the store did not call known.
- **The store changes a lot** (10% more or fewer documents, twice as many questions, other settings): it calibrates itself again and looks at all
  marks again. Those that the new estimate no longer calls known drop out of the check. An answer that now holds documents nobody judged
  counts as wrong and is offered first. With fewer than 10 left, the store counts as not checked and speaks again as an estimate.
- **An estimate that was silenced** can come back with more marks. The check goes on offering what the store would call known.

## What an existing caller sees

- **One that only reads `found`** sees no difference between the two, and trusts an estimated `know` like a checked one.
  That is today's behaviour with `self_calibrate = true`. For such a caller the short check is the only protection.
- **One that reads `confidence`** gets the store's own estimate for an estimated one (0.85 or more, also at a store where 5% are right)
  and what the marks say for a checked one. Two numbers with such different backing under one name mislead, which is
  why `basis` has to be there from the start.
- **A new field breaks nobody** who ignores unknown fields. The Python version does not have it
  (`rust/ACCEPTED_DIFFERENCES.md`).
- **Not taken:** an estimated one as `miss` with a new reason such as `unchecked`, is safer for callers that only read `found`, but
  takes away the automatic `know` that is wanted above 80%, and older clients treat an unknown reason as an abstention.

Agents are told to answer from a `"checked"` one, and with an `"estimated"` one to name the source and verify what matters: in the advice of
`/context` whatever the health of the answer is, in the notes of a packet, which MCP hands on, and in `cymatix packet`.
