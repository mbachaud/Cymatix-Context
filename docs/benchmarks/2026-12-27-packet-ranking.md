# How packets rank (`[retrieval] packet_combinator`, 2026-12-27)

Written by Claude from runs it launched. Receipt:
`benchmarks/native/receipts/packet_ranking_2026-12-27.json`. Rust version only.

**Packets now let boosts decide only between nearly equal matches (`eps_band`), as
`/context` has done since 0.9.1. They hold a right piece for about 3 more questions in 100.
The change missed one of the three rules set before the first run, "no bed clearly worse".
Max accepted that on 2026-12-27.**

To rank packets as before:

```toml
[retrieval]
packet_combinator = "additive"
```

**"After use" below needs `[retrieval] learn_from_questions = true`.** These runs were made when every store learned from
questions. Since 2026-12-28 it does not by default (`2026-12-28-learning-opt-in.md`), so for a store with the shipped
settings the figures marked "fresh" count. Nothing was measured again for this note.

## What was wrong

A packet added boosts to the match score: 2.0 points for a word of the question in the file
path, 1.5 for one among the first three tags, up to 0.25 for use in the last hour. The best
match scores about 0.6, so a boost outweighed every match. `/context` picks its rule by the
kind of question, which is `eps_band` for all kinds. Packets never asked for the kind and
took the rule for everything else, `additive`.

## Result

4,004 questions on 24 stores. **All of them had been used before,** 1,000 in the check of the
rephrasings. A question counts when the packet holds a piece the benchmark marks as right.
"After use" means after a server that learns from questions answered 500 others, all within the last hour.

| Packets | Before | `eps_band` | Won / lost | p |
|---|---:|---:|---:|---:|
| **16 pieces (`max_genes` 8), fresh** | 54.4% | **57.7%** | 174 / 41 | 1e-20 |
| 16 pieces, after use | 54.1% | 57.7% | 214 / 68 | 9e-19 |
| 24 pieces (`max_genes` 12), fresh | 59.8% | 61.4% | 106 / 41 | 8e-8 |
| 24 pieces, after use | 59.4% | 61.5% | 144 / 60 | 4e-9 |

16 pieces, by group:

| Group | Questions | Fresh | After use |
|---|---:|---:|---:|
| 10 release stores | 2,220 | 60.3 → 65.9% (+157/−31) | 59.5 → 66.0% (+184/−39) |
| 14 others | 1,784 | 47.1 → 47.5% (+17/−10) | 47.4 → 47.5% (+30/−29) |
| code | 1,371 | 52.0 → 55.6% (+72/−23) | 51.0 → 55.4% (+97/−36) |
| prose | 2,633 | 55.7 → 58.9% (+102/−18) | 55.7 → 58.9% (+117/−32) |
| BRIGHT | 1,384 | 32.7 → 33.2% (+17/−10) | 33.4 → 33.2% (+25/−28) |
| BRIGHT by its own rule, without the documents it excludes | 1,384 | 34.5 → 35.1% (+16/−8) | 35.1 → 35.0% (+26/−28) |

`eps_band` was chosen for `/context` on release stores, so the 14 others are the cleaner
check. They show no loss and no clear gain.

**The gain comes from four stores.** Right answers of all questions:

| Store | Questions | 16, fresh | 16, after use | 24, fresh |
|---|---:|---:|---:|---:|
| EnterpriseRAG | 470 | 297 → 352 | 297 → 352 | 331 → 361 |
| CoSQA | 200 | 74 → 124 | 63 → 124 | 110 → 131 |
| EnronQA v2 | 200 | 171 → 189 | 172 → 189 | 182 → 192 |
| EnronQA padded | 200 | 169 → 181 | 170 → 181 | 174 → 184 |
| *SWE-bench* | 200 | 128 → 124 | 127 → 124 | 142 → 136 |
| *CodeRAG docs* | 200 | 70 → 67 | 68 → 66 | 83 → 77 |
| *FinanceBench* | 150 | 27 → 25 | 28 → 24 | 30 → 26 |
| *BRIGHT pony* | 112 | 47 → 47 | 53 → 45 | 66 → 66 |
| the 16 others | 2,272 | 1,196 → 1,203 | 1,188 → 1,207 | 1,277 → 1,287 |

## The rule it missed

The bar was written before the first run: (1) more won than lost, p < 0.01; (2) no store loses
three or more questions net and at least 2%, or loses at p < 0.05; (3) the 14 others do not lose
net. **1 and 3 hold, 2 does not.** The stores that broke it:

| | 16 pieces | 24 pieces |
|---|---|---|
| Fresh | SWE-bench −4 of 200 (p 0.39) | CodeRAG docs −6 of 200 (p 0.03), SWE-bench −6 of 200 (p 0.18), FinanceBench −4 of 150 (p 0.12) |
| After use | BRIGHT pony −8 of 112 (p 0.06), FinanceBench −4 of 150 (p 0.12) | SWE-bench −4 of 200 (p 0.39), FinanceBench −3 of 150 (p 0.25) |

A second round halved every store's questions. On its second half pony lost **8 of 56** after
use, and MULoc 4 of 100 on a fresh store, which it had won on the first half.

**Part of the loss is real.** Compared at about the same place by match, a right piece has a
word of the question in its path or tags more often than a wrong one on SWE-bench (53
questions for, 1 against), MULoc (46 to 6), FinanceBench (15 to 0, the company's name), CodeRAG
solutions (23 to 0) and docs (7 to 0). On CoSQA it is the other way round (12 to 68). In pony
every path contains `pony`; what helped there was recent use, as a few pages of the manual
answer many of its questions.

## A smaller boost instead: tried, no better

Boosts scaled to the best match, with a path match worth 5, 10, 20 or 40% of it. All four passed on
the first half of the questions. The one chosen there by the rule, 5%, missed the same rule on
the second half (MULoc −4 of 100, pony −8 of 56 after use) and equals `eps_band` there: 56.5% and 56.5%
fresh, 56.4% and 56.5% after use. It is not in the program.

## What else changes

- **Nothing outside packets.** `/context`, `/fingerprint` and `/debug/preview` answer as before. The
  global `rerank_combinator` would have changed the last two, and the size of their scores.
- **Packets with `rephrasings`** are the same as before: they already ranked by the kind of question, as `/context` does.
- **Recent use hardly matters any more:** 500 questions of use lost packets 49 answers and won 36
  before, now 11 and 11.
- **Order inside a packet:** no difference. It is sorted by trust. The first right piece stands at 8.5 on
  average before and 8.4 now.
- **`relevance_score` of an item is smaller,** as it holds no boost: the best of a packet has about 0.6 instead of about 4.
- **Marks:** with `[context] freshness_basis = "source"`, 24.4% of the pieces are `verified` instead of 26.6%.
- **`know` / `miss`:** the shipped rule says `miss` for all of these packets, before and now.
- **Speed:** no difference with 1 and 8 callers on CoSQA, SWE-bench and EnterpriseRAG.
- `/context/refresh-plan` builds a packet too, so it can name other sources.

## Compared with Python

Packets now differ from Python's recorded answers on purpose. The comparison runs with
`packet_combinator = ""`, which is Python's ranking, and still finds no difference. As shipped, only answers
to `/context/packet` and `response_mode: "packet"` differ, and Python gives the same ones
when its `rerank_combinator` is `eps_band`.

## How

- Two local programs that also held PR 721 and PR 722 (`03d19c11`, `52edf7b3`), shipped `cymatix.toml` with and
  without the one line, settings read back from each server, a fixed clock.
- A copy of each store. Fresh: read-only. After use: a server that may write answered 500 questions by `/context`;
  both arms then read that same copy.
- None of the 500 was judged. FinanceBench, EnterpriseRAG and the BRIGHT stores have few spare questions,
  so theirs were mostly made up from the store, and each half was judged after use by the other.
- First, the numbers of `2026-12-26-know-and-learning.md` (PR 726) were reproduced on one of its stores,
  document by document.

## Not measured

- Whether a model answers better. A right piece in the packet is not a right answer.
- Other values of `packet_combinator`.
