# Self-calibrated "know", third round: marked answers, and twelve more stores (2026-12-26)

Written by Claude (Opus 5.6) from runs it launched. Receipt:
`benchmarks/native/receipts/know_self_calibration_marks_2026-12-26.json`. Continues
[2026-12-26-know-self-calibration-round-2.md](2026-12-26-know-self-calibration-round-2.md). "Right" means that a
document the benchmark marks as right was delivered.

## Result

- **`self_calibrate` does not keep 85% on every store.** On twelve stores it had never seen, what it calls
  known is 83% right on `/context` and 81% on `/context/packet`. It is under 85% on 4 of the 12 on
  `/context` and on 6 of the 12 on packets. The ten stores of round 2 had given 96% and 95%, which was too
  favourable a picture.
- **The worst is CoIR apps:** `know` for 11% of the questions, and 5% of those right.
- **It stays off by default, and should not be turned on for a store nobody has checked.**
- **A threshold learned from marked answers was safe but did not pass** the test fixed beforehand, so nothing
  of it was built then. With 50 or 100 marks it says `know` less often than without marks. Max later chose to require
  marks all the same: [2026-12-26-know-marks.md](2026-12-26-know-marks.md).

## The twelve stores

Seven CQADupStack groups of BEIR and five CoIR stores, copies brought up to date and indexed again, 14,965
questions, at most 2,000 per store. Rule, numbers of marks and criterion were written down before the look, and
the stores were looked at once. Calibrated on half of the questions (at most 500), scored on the other half, 40
splits. The marks are the benchmark's labels for questions drawn at random from the first half; nobody
marked anything. Each cell: share of questions called known / share of these that is right; bold is under 85%.
The column with 0 marks is what this branch does.

`/context`:

| Store | Right document delivered | 0 marks | 30 | 50 | 100 | 200 |
|---|---:|---:|---:|---:|---:|---:|
| cqadupstack_gis | 41% | 7% / **82%** | 0% | 0% | 0% | 0% |
| cqadupstack_mathematica | 37% | 3% / **72%** | 0% | 0% | 0% | 0% |
| cqadupstack_stats | 40% | 10% / 85% | 0% | 0% | 0% / 92% | 0% / 89% |
| cqadupstack_tex | 36% | 1% / 90% | 0% | 0% | 0% | 0% |
| cqadupstack_unix | 39% | 3% / 93% | 0% / 100% | 0% / 95% | 0% / 100% | 0% / 96% |
| cqadupstack_webmasters | 44% | 4% / 91% | 0% | 1% / 90% | 0% / 93% | 0% / **81%** |
| cqadupstack_wordpress | 38% | 5% / **77%** | 0% | 0% | 0% | 0% |
| CoIR apps | 3% | 11% / **5%** | 0% | 0% | 0% | 0% |
| CoIR stackoverflow_qa | 75% | 33% / 97% | 25% / 97% | 32% / 96% | 45% / 93% | 54% / 91% |
| CoIR synthetic_text2sql | 74% | 14% / 98% | 15% / 97% | 19% / 96% | 33% / 92% | 43% / 91% |
| CoIR csn_ruby | 49% | 1% / 88% | 0% | 0% | 0% | 0% |
| CoIR csnccr_ruby | 78% | 20% / 93% | 13% / 94% | 18% / 91% | 23% / 91% | 35% / 89% |
| **mean known / right of all known** | | 9.3% / **83%** | 4.4% / 97% | 5.9% / 95% | 8.5% / 92% | 11.2% / 91% |
| splits clearly under 85%, of those that say `know` | | 45 of 284 | 0 of 94 | 1 of 114 | 3 of 121 | 3 of 126 |

`/context/packet`:

| Store | Right document delivered | 0 marks | 30 | 50 | 100 | 200 |
|---|---:|---:|---:|---:|---:|---:|
| cqadupstack_gis | 43% | 7% / **75%** | 0% | 0% | 0% | 0% |
| cqadupstack_mathematica | 39% | 0% / **71%** | 0% | 0% | 0% | 0% |
| cqadupstack_stats | 38% | 1% / **61%** | 0% | 0% | 0% | 0% |
| cqadupstack_tex | 36% | 1% / **78%** | 0% | 0% | 0% | 0% |
| cqadupstack_unix | 40% | 0% | 0% | 0% | 0% | 0% |
| cqadupstack_webmasters | 46% | 7% / **82%** | 0% / **83%** | 0% | 0% | 0% |
| cqadupstack_wordpress | 37% | 0% | 0% | 0% | 0% | 0% |
| CoIR apps | 3% | 3% / **5%** | 0% | 0% | 0% | 0% |
| CoIR stackoverflow_qa | 62% | 13% / 95% | 5% / 96% | 6% / 96% | 15% / 97% | 19% / 97% |
| CoIR synthetic_text2sql | 70% | 1% / 96% | 2% / 94% | 2% / 90% | 7% / 93% | 11% / 91% |
| CoIR csn_ruby | 52% | 1% / 93% | 0% / 96% | 0% / 93% | 0% / 92% | 0% / 93% |
| CoIR csnccr_ruby | 72% | 10% / 92% | 7% / 92% | 13% / 89% | 19% / 90% | 23% / 90% |
| **mean known / right of all known** | | 3.8% / **81%** | 1.2% / 94% | 1.7% / 92% | 3.4% / 94% | 4.4% / 93% |
| splits clearly under 85%, of those that say `know` | | 42 of 153 | 0 of 49 | 0 of 51 | 0 of 101 | 0 of 113 |

"Says `know`" here means for at least 5 questions and 1%; "clearly under" is a one-sided binomial test at 5%.

## Why CoIR apps goes wrong

Its questions are programming tasks of about 300 words, and search delivers a right document for 3% of them. The best
match still stands out from the next one, only it is the wrong one. This is what round 2 found on SWE-bench: the
method measures whether the best match stands out and cannot see whether that means anything.

The floor that round 2 tried and did not take (`know` only when the first document holds 60% of the weight of the
question) silences CoIR apps. It was tried here only after the look, so it proves nothing, and with it gis,
mathematica and wordpress stay under 85% on `/context`.

## The rule with marks

The score of a question becomes its place among the store's past questions. The chance to be right is modelled as a
logistic function of that place, with a prior, and the marks give the posterior. The threshold lets through the largest
share of questions for which 85% right has a probability of at least 0.90. The store's own threshold stays when it is
wider, unless the marks make it less than even that it holds. Under 30 marks nothing changes.

It had to meet four conditions on both paths, with 0%, 5% and 10% of the marks wrong. Three held throughout: at most
5% of the speaking splits clearly under 85%, no store clearly under in more than 4 of 40 splits, and 85% right over all.
**The fourth failed:** with correct marks it had to say `know` more often than without from 50 marks on, and it does so
only at 200. Part of what it gives up are the wrong claims above, but the condition was fixed and it was missed.

Wrong marks make it quieter, not less right. `/context`, mean known / right of all known:

| Marks wrong | 30 | 50 | 100 | 200 |
|---|---:|---:|---:|---:|
| 0% | 4.4% / 97% | 5.9% / 95% | 8.5% / 92% | 11.2% / 91% |
| 5% | 3.0% / 97% | 4.0% / 96% | 5.5% / 95% | 6.7% / 95% |
| 10% | 1.8% / 97% | 2.3% / 97% | 3.0% / 97% | 3.3% / 97% |

On stores used for developing it, 100 marks took EnterpriseRAG from 14% to 45% known with 93% right, and MuSiQue from
12% to 95% with 90%, and silenced SWE-bench. These are not a test. Marks on questions people pick themselves
were not tried; the numbers hold for questions drawn at random.

## Were judged questions used to calibrate?

No. No question is on both sides of a split, marked ones are all on the calibrating side, and the question log of a store is
not read. Judged questions that share 90% of their words with a calibrating one are at most 0.2% of a store; without
them no number in the table of means changes.

## What counts as seen now

These twelve stores are spent as well, together with the ten of round 2 and the 24. The 1,000 questions set aside for the
next ranking round were left out. Fourteen other CoIR stores followed in [2026-12-26-know-self-calibration-no-marks.md](2026-12-26-know-self-calibration-no-marks.md).
