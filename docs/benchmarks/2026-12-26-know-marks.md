# "Know" from marked answers, as built, and where automatic "know" is above 80% (2026-12-26)

Written by Claude (Opus 5.6) from runs it launched. Receipt: `benchmarks/native/receipts/know_marks_2026-12-26.json`.
Continues [2026-12-26-know-self-calibration-marks.md](2026-12-26-know-self-calibration-marks.md), which has the rule and its test on
unseen stores. "Right" means that a document the benchmark marks as right was delivered.

## Result

- **`[know] require_marks` is built, off by default.** In five real servers the two stores whose automatic `know` is weakest
  (2% and 83% right there) stayed silent, and 90% to 93% of all that was called known because of marks was right.
- **Thirty marks are the least, not enough for most.** Of 10 cases (five stores, two paths) 1 said `know` after 30 marks and 4 after
  100. Where the stores had learned from their questions it was 3 and 4.
- **Servers that learn from their questions do the same since the calibration leaves out what was learned.** Before, one store of five stopped
  saying `know` altogether. See [2026-12-26-know-and-learning.md](2026-12-26-know-and-learning.md).
- **Automatic `know` is at 80% or above on 27 of 34 unseen stores on `/context` and on 22 of 34 on packets.** Of all it
  calls known there, 91% and 90% is right. It is below on 5 and 7, and the others never say `know`.

The rule was not changed for the 80%: it aims at 85%, as tested. That it had failed one of its four conditions (it was to speak
more often than automatic `know` from 50 marks on) still holds.

## Five live servers

Copies of five stores that were unseen in round 3 and are spent now, each behind its own server, all five at once. Each got 500
random questions, calibrated itself, and was judged on up to 500 others: with `self_calibrate` alone, then with
`require_marks` after 0, 30 and 100 marks. The server drew the questions to mark, and the benchmark's labels said which documents
are right. Cells: called known / right of these.

The 500 questions asked read-only, so that the store learns nothing from them:

| Store | Path | Judged | Automatic | 0 marks | 30 marks | 100 marks |
|---|---|---:|---:|---:|---:|---:|
| CoIR apps | `/context` | 500 | 108 / 2 | 0 | 0 | 0 |
| | packet | 500 | 0 | 0 | 0 | 0 |
| CoIR csnccr_go | `/context` | 500 | 63 / 52 | 0 | 0 | 0 |
| | packet | 500 | 0 | 0 | 0 | 0 |
| cqadupstack_mathematica | `/context` | 304 | 0 | 0 | 0 | 0 |
| | packet | 304 | 0 | 0 | 0 | 0 |
| CoIR stackoverflow_qa | `/context` | 500 | 167 / 164 | 0 | 0 | 183 / 180 |
| | packet | 500 | 0 | 0 | 0 | 82 / 81 |
| CoIR csnccr_ruby | `/context` | 500 | 114 / 109 | 0 | 114 / 109 | 253 / 222 |
| | packet | 500 | 32 / 30 | 0 | 0 | 32 / 30 |

The same questions asked the usual way, so that the store learns which documents were used, and which together. With the calibration that
leaves this out:

| Store | Path | Judged | Automatic | 0 marks | 30 marks | 100 marks |
|---|---|---:|---:|---:|---:|---:|
| CoIR apps | `/context` | 500 | 113 / 2 | 0 | 0 | 0 |
|  | packet | 500 | 0 | 0 | 0 | 0 |
| CoIR csnccr_go | `/context` | 500 | 58 / 47 | 0 | 0 | 0 |
|  | packet | 500 | 0 | 0 | 0 | 0 |
| cqadupstack_mathematica | `/context` | 304 | 0 | 0 | 0 | 0 |
|  | packet | 304 | 0 | 0 | 0 | 0 |
| CoIR stackoverflow_qa | `/context` | 500 | 164 / 161 | 0 | 164 / 161 | 164 / 161 |
|  | packet | 500 | 0 | 0 | 0 | 12 / 12 |
| CoIR csnccr_ruby | `/context` | 500 | 105 / 101 | 0 | 105 / 101 | 301 / 260 |
|  | packet | 500 | 19 / 15 | 0 | 19 / 15 | 121 / 107 |

After 100 marks 598 answers are called known and 540 (90%) are right; without required marks it is 459 and 326 (71%). After 30 marks it is
288 and 277, though packets of csnccr_ruby are right only 15 times of 19. No mark was opened
again. With the older calibration the same runs had given:

| Store | Path | Judged | Automatic | 0 marks | 30 marks | 100 marks |
|---|---|---:|---:|---:|---:|---:|
| CoIR apps | `/context` | 500 | 104 / 2 | 0 | 0 | 0 |
| CoIR csnccr_go | `/context` | 500 | 63 / 53 | 0 | 0 | 0 |
| CoIR stackoverflow_qa | `/context` | 500 | 176 / 173 | 0 | 0 | 181 / 177 |
| CoIR csnccr_ruby | `/context` | 500 | **0** | 0 | 0 | **0** |
| every other case | | | 0 | 0 | 0 | 0 |

- **Learning silenced csnccr_ruby.** The signals collected before give 152 known and 143 right for the same questions. The
  answers hardly change (392 instead of 393 right on `/context`), but the store calibrates on questions it has already
  learned from. The cause is measured in [2026-12-26-know-and-learning.md](2026-12-26-know-and-learning.md). The clock of these runs stands
  still, so every use counts as just now.
- Marks are drawn anew in each run, so the same store can come out differently at 30 marks.
- After the last question a store took 75 to 111 s to calibrate, and at most 57 s to take new marks into account. It looks once a
  minute.
- **A first run does not count** and is not shown. The question log also keeps read-only questions, so questions of the judged half could be
  drawn. In the runs above the judged ones are deleted from the log of the copy after every step.

## Where automatic "know" is at 80%

The 34 stores of rounds 2 to 4, saved signals, 40 random splits each, calibrated on half of the questions (at most 500; 150 and 153 at
scifact and nfcorpus, fewer than a server would accept). The interval is at 95% and counts every question once, however many splits it is in. These
are the stores below 80%, or not surely above it:

`/context`; never `know`: nfcorpus, fiqa:

| Store | Called known | Right | 95% interval | |
|---|---:|---:|---:|---|
| CoIR apps | 10.6% | **5%** | 3% to 7% | surely below |
| cqadupstack_mathematica | 2.8% | **72%** | 62% to 80% | not settled |
| scidocs | 1.8% | **74%** | 62% to 83% | not settled |
| cqadupstack_wordpress | 5.0% | **77%** | 67% to 85% | not settled |
| CoIR csnccr_go | 5.0% | **79%** | 74% to 84% | not settled |
| cqadupstack_gis | 7.1% | 82% | 75% to 88% | not settled |
| cqadupstack_stats | 10.4% | 85% | 76% to 91% | not settled |
| CoIR csn_ruby | 0.8% | 88% | 78% to 94% | not settled |
| cqadupstack_webmasters | 4.2% | 91% | 80% to 96% | not settled |

`/context/packet`; never `know`: nfcorpus, fiqa, cqadupstack_english, cqadupstack_unix, cqadupstack_wordpress:

| Store | Called known | Right | 95% interval | |
|---|---:|---:|---:|---|
| CoIR apps | 3.4% | **5%** | 3% to 9% | surely below |
| cqadupstack_stats | 1.5% | **61%** | 49% to 71% | surely below |
| scidocs | 0.1% | **64%** | 38% to 84% | not settled |
| cqadupstack_mathematica | 0.2% | **71%** | 52% to 85% | not settled |
| cqadupstack_gis | 7.3% | **75%** | 66% to 82% | not settled |
| cqadupstack_tex | 0.6% | **78%** | 69% to 85% | not settled |
| CoIR csnccr_go | 3.1% | **80%** (79.6%) | 74% to 84% | not settled |
| cqadupstack_webmasters | 6.7% | 82% | 72% to 89% | not settled |
| cqadupstack_programmers | 0.3% | 90% | 77% to 96% | not settled |

The other 23 on `/context` and 20 on packets are above 80% with the whole interval. Two stores with too few questions
are left out.

A store cannot see for itself on which side it is. What marks could do about that is in the proposal
[2026-12-26-know-estimated-or-checked.md](../specs/2026-12-26-know-estimated-or-checked.md).

## What differs from the tested rule

- A marked question is rated by the finished fit, not by one of the three partial ones, which the engine does not keep. On the 12
  stores and on 21 others that changes no mean by more than 0.2 points.
- `unsure`, marks taken back and answers that changed count as wrong. In the test 10% of wrong marks made the rule quieter and not less
  right.
- Only the log of questions is drawn from. It has questions to `/context` only, those to `/context/packet` are not logged.
