# A store that finds out by itself when it can say "know" (`[know] self_calibrate`, 2026-12-26)

Written by Claude (Opus 5.6) from runs it launched. Receipt:
`benchmarks/native/receipts/know_self_calibration_2026-12-26.json`. Rust version only, off by
default.

> **Correction, same day:** on twelve further unseen stores this did not keep 85%. What it called known was 83%
> right on `/context` and 81% on packets, and on CoIR apps 5%. Read [2026-12-26-know-self-calibration-marks.md](2026-12-26-know-self-calibration-marks.md)
> before turning it on.

## Result

Each store can now set its own threshold from the questions it was asked, without right
answers and without a language model. It keeps its promise on most stores, mostly by staying
silent.

- With the shipped values no store ever says `know`. With `self_calibrate = true`, 5 of 24 do so
  for 10% or more of their `/context` questions. In those 5, 84% to 100% of the known ones had a
  right document.
- Most of the others never say it. For most that is right: even a threshold set with gold reaches
  85% on only 6 of the 24. Two of those 6 stay silent, or nearly so, though they could speak:
  EnronQA padded, which is full of near copies, and MultiHop-RAG.
- **It misses the target of 85% on SWE-bench:** 72%, on the 6% of questions it calls known.
- `/context/packet` says `know` far less: 84% of the questions of CodeRAG solutions, 4% on LoCoMo,
  2% on MuSiQue, nearly nothing elsewhere.
- It is cautious. Gold would allow 79% on ERB where it says 10%.

"Right" means that the answer held a document the benchmark marks as right, not that a model
answered correctly.

**Added the same day:** none of these stores had learned from its questions, as a server's store does by default. With learning a
store said `know` about half as often. The calibration leaves out what was learned since then, which brings these numbers back:
[2026-12-26-know-and-learning.md](2026-12-26-know-and-learning.md).

## `/context` per store

Calibrated without labels on a random half of the questions (at most 500), scored with gold on
the other half; mean of 20 splits, with the range of the middle 90% of splits. The interval for
"right" is for one split. "Without the right document": how often it says `know` when the right
documents and their copies are taken out of what was found.

| Store | Used for | Questions | Right document delivered | Says know | Of these right (90%) | Know without the right document | AUROC | With gold: know / right |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| locomo | test | 2378 | 56% | 15% (0-28) | 84% (79-88) | 6% | 0.72 | 23% / 83% |
| coderag_solutions | test | 663 | 100% | 99% (98-100) | 100% (99-100) | 13% | - | 100% / 100% |
| cosqa | choosing | 500 | 50% | 0% | - | 0% | 0.66 | 7% / 72% |
| coderag_docs | test | 709 | 31% | 0% | - | 0% | 0.55 | 0% / - |
| financebench | choosing | 150 | 16% | 0% | - | 0% | 0.67 | 0% / - |
| enronqa_v2 | choosing | 500 | 95% | 49% (36-59) | 99% (97-100) | 14% | 0.87 | 100% / 95% |
| swebench | test | 489 | 71% | 6% (0-17) | **72%** (51-86) | 5% | 0.53 | 14% / 80% |
| muloc | choosing | 677 | 50% | 0% | - | 0% | 0.53 | 2% / 70% |
| enronqa_padded | choosing | 500 | 89% | 0% | - | 0% | 0.77 | 100% / 89% |
| erb947k_lean | test | 470 | 77% | 10% (0-36) | 99% (88-100) | 2% | 0.82 | 79% / 87% |
| musique | choosing | 2417 | 90% | 15% (3-26) | 99% (97-100) | 2% | 0.74 | 100% / 91% |
| multihoprag | test | 2255 | 100% | 1% (0-9) | 100% (85-100) | 0% | 0.85 | 100% / 100% |
| bright_pony | choosing | 112 | 36% | 2% (0-2) | 38% (5-87) | 2% | 0.55 | 1% / 13% |
| bright_aops, as BRIGHT scores | choosing | 110 | 24% | 2% (0-2) | 44% (5-92) | 1% | 0.62 | 0% / - |
| bright_leetcode, as BRIGHT scores | choosing | 142 | 43% | 0% | - | 0% | 0.69 | 4% / 62% |
| bright_theoremqa_questions, as BRIGHT scores | test | 189 | 16% | 0% | - | 0% | 0.75 | 0% / - |
| the other 8 of BRIGHT | 3 choosing, 5 test | 76-117 each | 12-52% | 0% | - | 0% | 0.44-0.68 | at most 21% / 75% |

"With gold" sets fit and threshold with gold on the first half, so no store can get there alone.

**Three BRIGHT stores hold the questions themselves**, often with a worked answer. BRIGHT leaves
these documents out when it scores; our gold file does not. By our file the store says `know` for
99% of the LeetCode questions with 38% right, 92% with 20% on AoPS, and 1% with 40% on TheoremQA.
Finding the very question with its solution is a match, so this is a difference in counting. The
receipt has both.

The 12 stores for choosing were fixed before any signal was looked at. **The numbers for the test
stores are from a second look.** The first version was tested once and promised too much: LoCoMo
79%, SWE-bench 72%, ERB 98% on 30% of the questions. The correction for that (step 3 below) was
decided on the choosing stores and parts of them. The packet numbers were also seen once before a
bug was fixed that compared 16 documents with 8.

## How it works

1. Take the newest 500 questions the store was asked. It needs 100.
2. Look at each as answered, and again without the best match and its copies, as if the store did
   not have them. If answers without the best match look as good, looking good means nothing here.
   A small logistic regression learns to tell the two kinds apart from nine numbers that mean the
   same in every store, such as the share of the question's rare words in the first document and
   how fast the full-text score falls. Each question is rated by a fit that has not seen it.
3. The share of wrong ones above a threshold follows from how many answers without their best match
   get there (target-decoy estimation, as in mass spectrometry). The best of many wrong documents
   beats the second best, so a third look without the next best one measures that step too.
4. The threshold is the lowest at which about 85% should be right and at most 15% of the answers
   without their best match pass. Without one the store never says `know`.

Changed, replaced and missing sources are checked first, as before. Documents, order and text do
not change: 6,662 questions at all 24 stores found the same documents in the same order before and
after this change, and with the setting on or off five servers sent the same text (below). With it
off the recorded Python answers still match, verdicts included.

### Tried and dropped

Questions made from the store's own documents, whose right document is known. They are much easier
than real ones. Thresholds from them said `know` for 79% of the CosQA questions with 55% right, and
97% with 36% right on BRIGHT biology. Weighting them to look like real questions did not help
enough.

## Lanes

Five real servers, each on its own store, first all at once and then each alone. The first half of
the questions was asked, each server calibrated itself while questions went on, then the second half
was asked on both paths.

- **The numbers in this table are not a clean test: see the correction below it.**
- **All 1,566 questions got the same verdicts alone and together**, and the calibrations were equal.
- Documents, their order and the text were the same as with the setting off, for all 1,566.

| Store | `/context`: known, right | `/context/packet`: known, right | Ready after | Median, 95th percentile while calibrating | Afterwards |
|---|---:|---:|---:|---|---|
| enronqa_v2 | 114 of 250, 112 | 0 | 133 s | 24, 49 ms | 27, 51 ms |
| musique | 68 of 500, 68 | 0 | 83 s | 7, 26 ms | 9, 27 ms |
| coderag_solutions | 329 of 331, 329 | 286, 286 | 80 s | 6, 24 ms | 7, 26 ms |
| cosqa | 0 of 250 | **11, 4** | 82 s | 6, 25 ms | 7, 28 ms |
| erb947k_lean | 10 of 235, 10 | 0 | 862 s | 225, 660 ms | 216, 522 ms |

Times are from the run with all five, on a machine other work was using. The first 60 seconds are the
wait before a server first looks. On the 947k store it takes about 14 minutes, and searches may be a
little slower meanwhile; elsewhere there is no difference to see. CoSQA is a miss for packets: 4 of
11.

A first run gave different verdicts alone and together. The lanes did not disturb each other: the
calibration depended on the order of the questions. It now depends only on which there were.

**Correction, same day: in these runs the stores had seen the judged questions.** The copied stores came with a
question log of earlier benchmark runs, which held the second half too. Four of the five calibrated on 500 questions
with all or half of the judged ones among them (MuSiQue on one). No right answers are used, but it was not the test described
above. Repeated with an empty log, so that only the first half calibrates, and without the questions set aside for the
ranking round. The same questions before and after, known and right:

| Store | Calibrated with | Judged | `/context`: before | Empty log | `/context/packet`: before | Empty log |
|---|---:|---:|---:|---:|---:|---:|
| enronqa_v2 | 206 | 194 | 81, 79 | 82, 80 | 0 | 0 |
| musique | 470 | 468 | 62, 62 | 65, 65 | 0 | 0 |
| coderag_solutions | 283 | 279 | 277, 277 | 276, 276 | 242, 242 | 255, 255 |
| cosqa | 195 | 205 | 0 | 0 | 8, 4 | 0 |
| erb947k_lean | 235 | 235 | 10, 10 | 34, 34 | 0 | 0 |

All 1,381 got the same verdicts alone and together again. ERB says more and CoSQA packets nothing now: near the
threshold it is chance which questions a store learned from. Documents changed places in a few answers, since the search index
was built again and orders equal scores differently; what was delivered right did not change.

The tables from splits, above and below, do not have this fault: they never read the log, and no question was on both sides
of a split. The same question under two ids, or one with 90% of the same words, is on both sides for 18% of the judged ones
in CodeRAG docs, 6% in MultiHop-RAG and at most 2% elsewhere. Without those the share of known questions moves by less than half a point at every store.

## Shards

The Rust version has no sharded stores, so there is nothing to calibrate yet. Three stores were cut
into separate ones by source, asked one by one and merged: word counts added up, documents ordered
by full-text score.

| Store | Whole: know / right | Merged, one calibration | Each part with its own |
|---|---|---|---|
| musique, 4 parts | 43% / 98% | 51% / 96% | 16-21% / 65-73% |
| enronqa_v2, 3 parts | 51% / 99% | 52% / 100% | 8-48% / 58-82% |
| cosqa, 3 parts | 2% / 81% | 16% / 76% | 0-1% / 42-55% |

These are from the first version, before the correction. With it the parts alone reach 68% to 84%
(musique 77-82%, enronqa_v2 68-84%). So **shards need one calibration for the merged answer**, not
one each: a part is asked mostly about what other parts hold, and promises too much then. The file
format can name several shards. A sharded lane would need the word counts of all shards added up,
full-text scores with the statistics of all of them (`bm25::search_shards` does that), and the
search without the best match done after merging.

The same holds for any store that is mostly asked about things it does not have: expect 70% to 80%
right there, not 85%.

## With rephrasings (PR 722) and matching parts (PR 721)

Tried in a throwaway build of both, on the 2,557 questions with saved rephrasings at the 21 stores
that do not hold their own questions. The calibration comes from other questions, asked plainly.
`/context`:

| Answer | Judged by | Says know | Right | Right among all answers |
|---|---|---:|---:|---:|
| plain | | 9% | 96% | 57% |
| 3 rephrasings | the merged list | 18% | 92% | 78% |
| 3 rephrasings | **the question's own search** | 9% | 99% | 78% |
| 3 rephrasings | a calibration made with rephrasings | 9% | 100% | 78% |
| matching parts | everything delivered | 17% | 87% | 57% |
| matching parts | **the pieces that were found** | 9% | 96% | 57% |

- **A calibration does not carry over to a merged list.** On ERB it said `know` for 38% with 84%
  right, which is what all answers there reach, so it told nothing. A document that only a
  rephrasing found has no score for the question, and that looks like a steep fall.
- It holds when the question's own search is judged, and the answer is more often right.
- For matching parts this is built in: only pieces the search chose are judged, whatever else is
  delivered. For rephrasings, whoever merges second has to hand `Matched` the question's own list,
  or leave it empty, which means no `know`.
- A second calibration made with rephrasings says more on ERB (25% with 99% right, instead of 7%).
  It needs the rephrasings of past questions, which nothing stores today.
- `/context/packet`: 3% plain and 4% with rephrasings, all right.
- Both new settings change the settings hash, so a store calibrates again when one is switched.
  Rephrasings come with each request and change nothing there.

## How it was run

- Branch `feat/know-self-calibration` on `beta` `0b2dbb70`, 0 commits behind. The 24 stores of
  `2026-12-25-rust-machine`, copied; 13,095 questions; shipped `cymatix.toml`; fixed clock.
- `cargo run --release -p cymatix-core --example know_signals` collects what a verdict can go by.
  Fits and tables were made in Python with scikit-learn. The Rust module gives the same nine
  numbers for the answer and for the search without the best match on 6,662 questions at all 24 stores, both kinds of answer
  (largest difference 2e-15), and the same fit (test `the_fit_is_that_of_the_study`).

- The runs cover whole stores, so they include the 1,000 questions that were set aside for the next
  ranking round on the same day, after these runs. 500 are at stores used for choosing here, 500 at
  stores used for testing. Only totals were read, and no ranking was changed.

## Not measured

- Whether a model answers better with it.
- Real use. Benchmark questions have an answer in the store; people also ask about things it lacks.
- Fewer than 100 questions, and how long a calibration stays good while a store grows.
- Questions that only `/context/packet` was asked are kept in memory, so a server that serves
  nothing else starts over after a restart until it has 100 again. A calibration already made is kept.
