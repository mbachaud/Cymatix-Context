# Checking a store's own estimate of "know" with 30 marked answers (2026-12-26)

Written by Claude (Opus 5.6) from runs it launched. Receipt: `benchmarks/native/receipts/know_estimated_2026-12-26.json`. The design is in
[2026-12-26-know-estimated-or-checked.md](../specs/2026-12-26-know-estimated-or-checked.md). "Right" means that a document the benchmark marks as
right was delivered. The benchmark's labels stand in for people's marks; nobody marked anything.

## Result

- **The rule passed its test on questions nobody had read.** With 30 checked answers it silenced every speaking run at the stores under 80%, and 7%
  (`/context`) and 6% (packets) of the runs at the others.
- **Only two weak stores were in that test:** CoIR apps on both paths, and cqadupstack_tex on packets. On the 34 stores it was designed on, with 5 and 7
  weak ones, it silences 87% and 90%. So expect it to miss some.
- **They were new questions, not new stores.** No store unseen by this work is left.

## The rule

For `/context` and packets each on its own. The chance that at least 80% of what the store lets through by itself is right comes from the same model as in
[2026-12-26-know-self-calibration-marks.md](2026-12-26-know-self-calibration-marks.md).

- With 10 or more marks on answers the store called known, the estimate is silent when that chance is below 70%. 30 are asked for.
- Without these, with 30 or more marks on random questions, it is silent when the chance is below 10%.

The levels were chosen on the 34 stores of rounds 2 to 4. Stores under 80% / the others, share of the speaking runs that are silenced:

| Marks | Below | `/context` | Packets |
|---|---:|---:|---:|
| 10 checked answers | 70% | 79% / 15% | 79% / 20% |
| 20 | 70% | 85% / 12% | 84% / 9% |
| **30** | **70%** | **87% / 8%** | **90% / 7%** |
| 30 | 50% | 72% / 5% | 69% / 2% |
| **30 on random questions** | **10%** | **42% / 9%** | **43% / 6%** |
| 30 on random questions | 70% | 96% / 57% | 97% / 54% |

## The test

Rule, stores and conditions were written down before a new question was read. 15 stores had at least 700 questions my samples had left out; up to
1,200 of each, 17,567 in all. Quora was meant to be in it as well, but its copy was gone. Half of the questions as the past (at most 500), the other half judged, 40
splits, stores that learned nothing. All three conditions had to hold on both paths with 30 checked answers:

| Condition | `/context` | Packets |
|---|---:|---:|
| At least 70% of the speaking runs silenced at stores under 80% | 100% (1 store) | 100% (2 stores) |
| At most 15% at the others | 7% (14 stores) | 6% (13 stores) |
| At least 90% of what is still called known right | 95.4% | 95.0% |

Without marks 88.2% and 94.1% were right. 89% and 93% of the known answers are kept. After only 10 checked answers 22% and 11% of the runs at the good stores are
silent, so a check that is broken off can cost a good store its `know`.

| Store | `/context`: known / right | silenced after 30 | Packets: known / right | silenced after 30 |
|---|---:|---:|---:|---:|
| cqadupstack_tex | 0.2% / 86% | 0 of 2 | 1.2% / **71%** | 5 of 5 |
| CoIR apps | 11.6% / **6%** | 38 of 38 | 0.2% / **3%** | 2 of 2 |
| CoIR codefeedback_mt | 32.1% / 93% | 1 of 38 | 12.7% / 96% | 0 of 31 |
| CoIR codefeedback_st | 36.1% / 97% | 0 of 40 | 12.9% / 95% | 0 of 37 |
| CoIR csn_go | 8.3% / 97% | 0 of 32 | 1.1% / 92% | 0 of 5 |
| CoIR csn_java | 1.4% / 88% | 2 of 5 | 0.4% / 91% | 0 of 3 |
| CoIR csn_javascript | 7.7% / 95% | 0 of 34 | 2.9% / 90% | 1 of 11 |
| CoIR csn_php | 0.5% / 94% | 0 of 3 | 3.6% / 87% | 5 of 19 |
| CoIR csn_python | 12.2% / 100% | 0 of 30 | 9.5% / 99% | 0 of 20 |
| CoIR csnccr_go | 6.6% / 86% | 7 of 25 | 1.1% / 87% | 2 of 7 |
| CoIR csnccr_java | 2.8% / 93% | 1 of 14 | 0.8% / 97% | 0 of 6 |
| CoIR csnccr_javascript | 9.9% / 95% | 0 of 29 | 10.4% / 95% | 1 of 27 |
| CoIR csnccr_php | 4.7% / 92% | 2 of 21 | 3.4% / 96% | 0 of 20 |
| CoIR csnccr_python | 3.8% / 90% | 2 of 19 | 2.2% / 87% | 1 of 7 |
| CoIR synthetic_text2sql | 12.9% / 98% | 0 of 40 | 4.1% / 93% | 0 of 15 |

## Five live servers

The five stores of [2026-12-26-know-marks.md](2026-12-26-know-marks.md), new copies, servers that learn. Called known / right, on up to 500 questions each:

| Store | Path | Not checked | 10 checked | 20 checked | 30 checked | Right of the checked |
|---|---|---:|---:|---:|---:|---:|
| CoIR apps | `/context` | 113 / 2 | 0 | 0 | 0 | 3 of 30, silent |
|  | packet | 0 | 0 | 0 | 0 | 0 of 0 |
| CoIR csnccr_go | `/context` | 58 / 47 | 58 / 47 | 58 / 47 | 58 / 47 | 28 of 30 |
|  | packet | 0 | 0 | 0 | 0 | 0 of 0 |
| cqadupstack_mathematica | `/context` | 0 | 0 | 0 | 0 | 0 of 0 |
|  | packet | 0 | 0 | 0 | 0 | 0 of 0 |
| CoIR stackoverflow_qa | `/context` | 164 / 161 | 164 / 161 | 164 / 161 | 164 / 161 | 30 of 30 |
|  | packet | 0 | 0 | 0 | 0 | 0 of 0 |
| CoIR csnccr_ruby | `/context` | 105 / 101 | 0 | 105 / 101 | 105 / 101 | 26 of 29 |
|  | packet | 19 / 15 | 19 / 15 | 19 / 15 | 19 / 15 | 10 of 11 |

- **CoIR apps goes silent after the first 10,** where 113 answers were called known and 2 were right.
- **CoIR csnccr_ruby went silent after an unlucky start** (8 of its first 10 right) and came back with the next 10.
- csnccr_go keeps its `know`, which is right 81% of the time. cqadupstack_mathematica calls nothing known, so there was nothing to check.
- Packets of csnccr_ruby are right only 15 times of 19 and stay: of its checked answers 11 were known in packets, and 10 of these were right.
- Every `know` said `"estimated"`, and with none did the advice say `trust`. A draw took at most 5 s.

## What this does not show

- How well people mark. Wrong marks make the estimate go silent sooner.
- What happens at stores of another kind: 14 of the 15 stores are about code or programming.
