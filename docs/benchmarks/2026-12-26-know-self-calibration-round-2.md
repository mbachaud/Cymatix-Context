# Self-calibrated "know", second round (2026-12-26)

Written by Claude (Opus 5.6) from runs it launched. Receipt:
`benchmarks/native/receipts/know_self_calibration_round_2_2026-12-26.json`. Continues
[2026-12-26-know-self-calibration.md](2026-12-26-know-self-calibration.md). "Right" means that a document
the benchmark marks as right was delivered.

> **Correction, same day:** on twelve further unseen stores this did not keep 85%. What it called known was 83%
> right on `/context` and 81% on packets, and on CoIR apps 5%. Read [2026-12-26-know-self-calibration-marks.md](2026-12-26-know-self-calibration-marks.md)
> before turning it on.

## Result

- **The calibration of PR 724 holds on ten stores it had never seen:** 96% of what it calls known on
  `/context` is right, 95% on `/context/packet`. It says `know` rarely, for 5.5% and 1.8% of the
  questions. One store misses the target of 85%: SciDocs, 70% on 2% of its questions.
- **With rephrasings, `know` now goes by the question's own search.** 98% right on `/context`, 99% on
  packets, on the 21 stores that do not hold their own questions.
- **EnterpriseRAG stays at about 10%.** No way without marked answers raised it and kept the promise
  elsewhere. More past questions do not help either.
- **A floor that silences SWE-bench was tried and not taken.** It gained nothing on unseen stores.
- **A store now needs 200 past questions instead of 100.** Fewer promise too much.
- What would help is a few marked answers: with 30, EnterpriseRAG says `know` for 62% with 88% right. That
  is not ready: on unseen stores it promised too much on six of ten.

## How many past questions

Random sets of each size calibrated, all other questions scored, 60 sets per store. The 12 stores with at least 600
questions, `/context`; nine of them have a right document for less than 85% of the questions, so there the promise
is hard to keep:

| Past questions | Sets that say know | Of these under 85% right | Clearly under, beyond chance | Known | Right |
|---:|---:|---:|---:|---:|---:|
| 30 | 2 of 540 | 100% | 100% | 0.4% | 72% |
| 50 | 12 | 92% | 75% | 1.5% | 78% |
| 75 | 38 | 76% | 55% | 2.8% | 79% |
| 100 | 54 | 54% | 33% | 3.8% | 83% |
| 150 | 108 | 48% | 23% | 6.1% | 84% |
| **200** | 143 | 34% | 8% | 6.0% | 86% |
| 300 | 198 | 26% | 6% | 6.8% | 87% |

In the other three no set missed at any size. Packets are alike and need more: 73% clearly under at 100, 24% at 200,
9% at 300. FinanceBench, which has 150 questions and a right document for 16% of them, stays silent at 30, 50 and
75. All these stores had been looked at before, but the change only makes a store more careful.

## Rephrasings

A store calibrates itself with single searches, and that does not carry over to a list merged from several.
So the verdict judges what the question found by itself, its best match has to be in the answer, and when it
found nothing there is no `know`. A packet with rephrasings searches as an answer does, so the rule for
answers counts there.

2,557 questions with saved rephrasings, calibrated with other questions asked plainly:

| Request | Says know | Right | Right among all answers |
|---|---:|---:|---:|
| `/context`, plain | 9% | 96% | 57% |
| `/context`, 3 rephrasings | 9% | 98% | 78% |
| `/context/packet`, 3 rephrasings | 9% | 99% | 80% |

A plain packet says `know` for 3%. For 2,058 of the questions the signals are exactly those of the question
asked alone. For the others the merged search looks deeper and orders a few documents differently.

The delivery thread wrote its own version, which searches once more with the question alone. Its verdict is always
exactly that of the plain question, but every merged answer costs a second search, and packets keep the rule for
plain packets, which says less. This version searches no more than before. Two things come from theirs: a test, and that
a store learns without the search inside filings (`filing_search_enabled`), which is merged in as well.

## The ten unseen stores

Fixed before any analysis, looked at once: ten stores of BEIR, copies of the archived ones, at most 2,000
questions each. Calibrated on half of the questions (at most 500), scored on the other half, 20 splits.

| Store | Questions | Right document delivered | `/context`: know / right | `/context/packet`: know / right |
|---|---:|---:|---:|---:|
| scifact | 300 | 82% | 8% / 98% | 2% / 96% |
| nfcorpus | 307 | 73% | 0% | 0% |
| fiqa | 648 | 50% | 0% | 0% |
| scidocs | 1000 | 49% | 2% / **70%** | 1% / **67%** |
| quora | 1999 | 92% | 20% / 99% | 8% / 97% |
| cqadupstack_android | 699 | 55% | 11% / 92% | 3% / 94% |
| cqadupstack_english | 1549 | 46% | 1% / 94% | 0% |
| cqadupstack_gaming | 1595 | 63% | 1% / 97% | 3% / 91% |
| cqadupstack_physics | 1039 | 48% | 7% / 91% | 1% / 90% |
| cqadupstack_programmers | 876 | 42% | 4% / 95% | 0% |

ArguAna was left out beforehand, as its questions are documents of the store, and LongMemEval, as each of its
questions has a store of its own.

## Why EnterpriseRAG says so little

Its scores are good: the 40% of questions with the best ones are 96% right. The estimate says 73%. When the
best match is taken away, another right document is often left, so many of the "misses" it counts are none.

| Past questions | 100 | 200 | 400 | all 470 |
|---|---:|---:|---:|---:|
| Says know | 11% | 15% | 5% | 5% |
| Share of runs that say it at all | 33% | 58% | 42% | 100% |

So the wide range between splits was chance, not a lack of questions. Dropping the correction for the step
from second best to best raises it to 30% with 98% right, but LoCoMo falls to 79%, and stores that are mostly
asked about things they lack fall to 58% to 80%. Nothing the store can see by itself tells these apart.

## Why SWE-bench is wrong

Its questions have about 60 words, and the first document holds less than half of their weight for 90% of
them. The best match stands out from the next, but that has nothing to do with being right (AUROC 0.52). MULoc
and packets on CoSQA are the same: 0.53 and 0.52. The method measures whether the best match stands out and
cannot see this.

A floor was tried: `know` only when the first document holds at least 60% of the weight of the question. It
silences SWE-bench (10% with 67% right before) and changes the others that do not hold their own questions by
4 points at most. On the unseen
stores the right share was 96.0% against 95.9% on `/context`, and 94.0% against 94.6% on packets. By the rule
fixed beforehand, not lower on either, it is not taken. It does not help CoSQA packets: 1% known, half of them
right.

| Store | `/context`: PR 724 | with the floor | `/context/packet`: PR 724 | with the floor |
|---|---:|---:|---:|---:|
| cosqa | 0% | 0% | 1% / 57% | 1% / 50% |
| muloc | 0% | 0% | 1% / 50% | 0% |
| enronqa_v2 | 45% / 99% | 46% / 99% | 0% | 0% |
| musique | 11% / 100% | 7% / 100% | 3% / 99% | 3% / 98% |
| bright_pony | 2% / 38% | 0% | 0% | 0% |
| locomo | 12% / 83% | 14% / 83% | 3% / 83% | 3% / 84% |
| coderag_solutions | 99% / 100% | 99% / 100% | 86% / 100% | 83% / 100% |
| swebench | 10% / 67% | 0% | 0% | 0% |
| erb947k_lean | 10% / 99% | 7% / 98% | 0% | 0% / 100% |
| multihoprag | 0% / 100% | 1% / 100% | 0% / 100% | 0% |
| bright_aops, holds its questions | 92% / 20% | 92% / 20% | 29% / 22% | 40% / 25% |
| bright_leetcode, holds its questions | 99% / 38% | 99% / 38% | 98% / 37% | 91% / 37% |
| bright_theoremqa_questions, holds its questions | 1% / 40% | 0% | 0% | 0% |
| the other 11 | 0% | 0% | 0% | 0% |

SWE-bench is 10% with 67% right here and 6% with 72% in the first round, because the 1,000 questions set aside
for the next ranking round are left out.

## A few marked answers

The same score, with the threshold set from questions somebody marked as right or wrong. `/context`:

| Marks | erb947k_lean | musique | enronqa_v2 | locomo | swebench | cosqa | muloc, coderag_docs |
|---|---:|---:|---:|---:|---:|---:|---:|
| 30 | 62% / 88% | 66% / 92% | 96% / 96% | 0% | 2% / 65% | 2% / 63% | 0% |
| 50 | 61% / 90% | 79% / 92% | 99% / 95% | 12% / 80% | 3% / 72% | 3% / 73% | 0% |
| 100 | 66% / 89% | 95% / 91% | 99% / 95% | 10% / 82% | 0% | 1% / 74% | 0% |

On the ten unseen stores, with 30 marks and the floor: 17% known with 91% right, against 5.5% with 96%. But six
stores fell below 85%, SciDocs to 53% and CQADupStack programmers to 61%. Thirty marks are few, and a lucky
handful sets a threshold that is too low. It needs a stricter rule and stores nobody has looked at.

## Were judged questions used to calibrate?

No. The splits are made from saved signals, the question log of a store is not read, and no question is on both sides. In the
rephrasing table 46 of 2,557 judged questions share 90% of their words with one that calibrated; without them every
share stays the same. At the ten unseen stores it is 1% on scifact and next to none elsewhere, with no change either. One
column is different by design: "all 470" in the table on EnterpriseRAG calibrates on the questions it counts, so it says how often the store speaks,
not how often it is right. The live runs of the first round did have this fault, see the correction there.

## What counts as seen now

All 24 stores were used for choosing, and the ten of BEIR are spent. The 1,000 questions set aside for the
next ranking round were left out of every run of this round. Seven more CQADupStack
groups of BEIR and five CoIR stores were left; [the third round](2026-12-26-know-self-calibration-marks.md) used them.
