# Self-calibrated "know", fourth round: a safer rule without marks (2026-12-26)

Written by Claude (Opus 5.6) from runs it launched. Receipt:
`benchmarks/native/receipts/know_self_calibration_no_marks_2026-12-26.json`. Continues
[2026-12-26-know-self-calibration-marks.md](2026-12-26-know-self-calibration-marks.md). "Right" means that a
document the benchmark marks as right was delivered.

## Result

- **A safer rule was found and tested once. It kept 85% but says too little, so it did not pass** and nothing of it is
  built. On `/context` it knows 5.2% with 96% right; it had to be known and right at least half as often as without the
  change, and reached 45%. On packets it knows 1.4% with 95% right, and reached 23%.
- **On these stores `self_calibrate` as it is did much better than on the twelve before:** 11.5% known with 95% right on
  `/context`, 6.2% with 93% on packets. One of 12 stores is under 85%: CoIR csnccr_go, 79% and 80%.
- **Over all 34 unseen stores of rounds 2 to 4** it is under 85% on 6 on `/context` and on 8 on packets, mostly by a little, once
  by far (CoIR apps, 5%). So it still stays off by default.
- **Long questions are not the trouble by themselves.** CodeFeedback asks with about 510 words (multi-turn) and is 95% right.
- Part of what counts as wrong on forums is not wrong: see below.

## The new stores

Fourteen CoIR stores nothing of this work had read, at most 2,000 questions each, 40 splits, calibrated on half (at most
500). The rule, the conditions and the stores were written down first. CodeTrans contest (221 questions) and dl (51) have
fewer than 200 past questions in every split and are silent by rule. Known / right, and how many of the splits that say
`know` are clearly under 85%:

| Store | Right document delivered, `/context` | `/context`: as it is | Safer rule | `/context/packet`: as it is | Safer rule |
|---|---:|---:|---:|---:|---:|
| CoIR codefeedback_mt | 70% | 27.7% / 95% / 0 of 39 | 13.2% / 95% / 0 of 37 | 17.0% / 94% / 0 of 30 | 5.3% / 91% / 0 of 27 |
| CoIR codefeedback_st | 82% | 32.3% / 97% / 0 of 39 | 19.2% / 98% / 0 of 37 | 10.4% / 96% / 0 of 22 | 4.0% / 98% / 0 of 16 |
| CoIR csn_go | 71% | 7.3% / 96% / 0 of 26 | 2.5% / 92% / 0 of 16 | 6.8% / 93% / 0 of 20 | 0% |
| CoIR csn_java | 47% | 1.9% / 92% / 0 of 11 | 0% | 1.3% / 90% / 0 of 9 | 0% |
| CoIR csn_javascript | 49% | 5.5% / 93% / 0 of 26 | 0% | 2.7% / 89% / 0 of 15 | 0% |
| CoIR csn_php | 53% | 2.1% / 93% / 0 of 12 | 0% | 0.4% / 91% / 0 of 2 | 0% |
| CoIR csn_python | 84% | 26.8% / 100% / 0 of 38 | 13.2% / 100% / 0 of 31 | 13.2% / 100% / 0 of 32 | 4.5% / 100% / 0 of 16 |
| CoIR csnccr_go | 52% | 5.0% / **79%** / 8 of 21 | 0.5% / **78%** / 1 of 3 | 3.1% / **80%** / 4 of 15 | 0% |
| CoIR csnccr_java | 67% | 8.0% / 89% / 0 of 22 | 3.0% / 89% / 0 of 13 | 2.2% / 90% / 0 of 10 | 0% |
| CoIR csnccr_javascript | 75% | 12.6% / 93% / 0 of 34 | 8.7% / 92% / 0 of 31 | 9.0% / 93% / 0 of 25 | 3.0% / 94% / 0 of 14 |
| CoIR csnccr_php | 60% | 4.5% / 86% / 1 of 14 | 0.9% / **81%** / 1 of 2 | 0.7% / 93% / 0 of 3 | 0.2% / 92% / 0 of 1 |
| CoIR csnccr_python | 74% | 4.7% / 95% / 0 of 21 | 0.9% / 97% / 0 of 7 | 7.0% / 86% / 1 of 26 | 0% |
| **mean known / right of all known** | | 11.5% / 95% | 5.2% / 96% | 6.2% / 93% | 1.4% / 95% |
| splits clearly under 85% | | 9 of 303 | 2 of 177 | 5 of 209 | 0 of 74 |

These are three kinds of question, not twelve: CodeFeedback, five languages of "find the code for this description", and the
same five of "find the rest of this code".

## The rule that was tested

1. The whole store is silent when it barely tells its answers from the same answers without their best match (AUROC under 0.70,
   or less than 0.08 above that of the next step down).
2. It aims at 90% instead of 85%.
3. The first document holds at least 40% of the weight of the question's words.

On the 31 stores used for choosing it knew 6.5% with 97% right, and none of the 240 splits that said `know` was clearly under 85%;
without it 64 of 644 were. What it gives up on the new stores are mostly good claims: the first condition silences CoIR
csn_java, csn_javascript and csn_php, which were 92% to 93% right.

## Tried and not taken

- **Searching again with parts of the question left out.** Computed from the words each found document has, so without
  another search: how often the best document stays first with a random half of the words. It tells right from wrong
  no better than what is there, and not at all where it was needed: AUROC 0.49 on SWE-bench, 0.53 on CoIR apps. A wrong document
  that leads does so with many words. Real searches with shorter questions were not run.
- **A model fitted on the labels of other stores,** as a second opinion. It does not carry over: by itself it said `know` for up to 100%
  of CoIR apps, and beside the calibration it changed little.
- **A coverage floor alone.** 60% leaves 6 of 145 splits clearly under on `/context` instead of 15 of 154, but not the forums.
- **A floor for long questions only.** No better than one for all.

## What the wrong claims on forums are

The three CQADupStack forums under 85% on `/context` (gis, mathematica, wordpress): 14 wrong ones of each were read, those called
known most often. By one reader's judgement, and nobody checked it:

- About 16 of the 42 ask the same thing as the best document, and the labels do not list it: "Bifurcation diagrams for multiple
  equation systems" finds "Bifurcation diagrams for system of equations". The labels hold only what users marked as a duplicate.
- About 9 found a post that names the title of the question as a link, and so has every word of it, while it asks something else.
- The others share the words and not the question.

So the forums are better than their numbers. CoIR apps and SWE-bench are not explained by this.

## Checked

No question is on both sides of a split. Repeats, with 90% of the same words, are at most 0.8% of the judged questions, and
leaving them out changes no number by more than 0.1 points. The question log of a store is not read in these runs. The 1,000
questions set aside for the next ranking round were left out.

These 14 stores are spent as well.
