# Rephrasings merged by rank, and looking inside a named filing (2026-12-26)

Written by Claude from runs it launched. Summary receipt:
`benchmarks/native/receipts/rephrasings_2026-12-26.json`.

## Change

Two things, Rust version only. Without them every answer stays as it was.

- **`rephrasings` in a request.** The caller sends other wordings of its question
  along. Each is searched for, and the results are merged by rank. No model runs in
  Cymatix.
- **`[retrieval] filing_search_enabled`** (off). When a question gives the owner and the
  year of a folder, such as `BESTBUY_2024Q2_10Q`, the pieces of that folder are ranked
  among themselves and join the merge.

## Result

A question counts when a piece of a right file is among the first 12 pieces of the
answer to `/context`. **Any piece of the file counts, also one without the answer.**
"Every file" asks for a piece of each right file.

| Questions | Today | 3 rephrasings | and filing search |
|---|---:|---:|---:|
| 10 release benchmarks, 1,420 | 65.1% | 83.5% (+272/−12) | 84.5% (+287/−12) |
| the held-out half of them, 710 | 63.4% | 83.5% (+147/−4) | 84.4% (+153/−4) |
| the same without CoSQA and CodeRAG docs, 1,220 | 69.4% | 86.5% | 87.7% |
| all 24 benchmarks, 3,004 | 52.1% | 71.7% (+656/−69) | 72.2% (+671/−69) |
| the held-out half of them, 1,505 | 52.0% | 72.2% (+337/−33) | 72.6% (+343/−33) |
| 24, with BRIGHT's own rule | 52.8% | 73.4% | |
| Every file, 10 release benchmarks | 58.4% | 74.5% | 75.9% |
| Every file, 24 | 35.0% | 50.0% | 50.7% |

`/context/packet` with `max_genes = 12`, all of its up to 24 pieces: 64.2% to 87.9% on
the ten (+345/−8), 54.6% to 77.7% on the 24 (+759/−64). Filing search was not measured
there.

| Benchmark | n | Today | Rephrased | and filing |
|---|---:|---:|---:|---:|
| EnterpriseRAG 947k | 470 | 77.0% | 84.7% | 84.7% |
| FinanceBench | 150 | 16.0% | 79.3% | 89.3% |
| SWE-bench | 100 | 70.0% | 96.0% | 96.0% |
| MULoc | 100 | 53.0% | 81.0% | 81.0% |
| LoCoMo | 100 | 56.0% | 77.0% | 77.0% |
| EnronQA v2 | 100 | 95.0% | 95.0% | 95.0% |
| EnronQA padded | 100 | 87.0% | 89.0% | 89.0% |
| CodeRAG solutions | 100 | 100.0% | 100.0% | 100.0% |
| CoSQA | 100 | 55.0% | 69.0% | 69.0% |
| CodeRAG docs | 100 | 23.0% | 61.0% | 61.0% |

**Worse:** BRIGHT AoPS 20.7% to 14.4% and LeetCode 38.0% to 35.2%. Their questions ask
for problems solved the same way, and a rephrasing finds the question itself. BRIGHT's
scorer takes such documents out; we do not. With its rule, computed from the saved
lists, AoPS goes from 27.9% to 28.8% and LeetCode from 43.7% to 40.1%.

## Checked on questions that did not shape it

1,000 other questions, 100 from each of ten benchmarks, run once with the shipped
settings. The plan and what counts as a pass were written first: at least 8 points more
with p < 0.01, and no benchmark clearly worse. **It passed.** Receipt:
`benchmarks/native/receipts/rephrasings_fresh_2026-12-26.json`.

| 1,000 questions | Question only | 3 rephrasings | Won / lost |
|---|---:|---:|---:|
| A right file in the first 12 | 74.1% | 88.3% | +149/−7 |
| Every right file | 58.0% | 74.9% | +179/−10 |
| Packets, all of their 24 pieces | 75.5% | 91.2% | +169/−12 |
| Without the 45 whose rephrasings name a right file | 75.7% | 88.2% | +126/−7 |

| Benchmark, 100 each | Question only | 3 rephrasings |
|---|---:|---:|
| CodeRAG docs | 29% | 72% |
| MULoc | 49% | 84% |
| LoCoMo | 51% | 78% |
| SWE-bench | 75% | 94% |
| CoSQA | 55% | 67% |
| MuSiQue | 95% | 99% |
| EnronQA v2 | 95% | 96% |
| EnronQA padded | 92% | 93% |
| CodeRAG solutions, MultiHop-RAG | 100% | 100% |

The used questions of the same ten gained about as much, 73.3% to 86.5%. These ten are
not the ten release benchmarks above, and the check says nothing about EnterpriseRAG,
FinanceBench or BRIGHT. The know/miss work had run these questions before, reading
totals only.

## How far these numbers carry

- **The recipe was tuned.** That question plus three rephrasings works was found on
  these same questions, so the held-out half is not unseen. Half of each benchmark
  (seed `delivery-rd-2026-12-26`) chose the weight of a rank (5), the weight of the
  filing list (2) and the rule for folders. The other half was looked at once for each.
- **The held-out half is now partly spent.** After these numbers were final, the misses
  of both halves were read to see what each benchmark still needs. The held-out figures
  here stand, but a later change must not call that half unseen. The 1,000 questions of
  the check above were **not used for ranking or rephrasing**; their misses are still
  unread. EnterpriseRAG, FinanceBench and BRIGHT have no such questions left.
- **The know/miss verdict does not hold on a merged list.** Neither today's verdict nor
  the one that calibrates itself (draft #724) was made for scores merged from several
  searches. Whichever of the two changes merges second must judge by the question's own
  search.
- The folder rule was written after reading FinanceBench questions. It changed 118
  of its 150 answers, and 2 answers of all other benchmarks.
- **A model may remember public benchmarks.** Of 83 SWE-bench rephrasings 26 name a right
  file the question does not. EnterpriseRAG is synthetic, with none in 470: quote it first.
- 100 questions per benchmark is a sample. One question is one point.
- CoSQA and CodeRAG docs are limited by their labels: in 16 of 18 misses read by eye,
  what came first was as good as what is marked right.
- Whether a model answers better was not measured here.

## Time

Over HTTP, rephrasings already written, fat LTO, on a quiet machine: other programs
took 10% of the processor at most, and the GPU, which Cymatix does not use here, was
at 42% at most, from the desktop. "Four requests" is what a caller had to do before: four
at once, merged by itself, without the text of an answer.

| Store | Callers | One search | Four requests | `rephrasings` |
|---|---:|---:|---:|---:|
| EnterpriseRAG 947k | 1 | 159 / 435 ms | 304 / 623 ms | 216 / 414 ms |
| | 8 | 260 / 654 ms | 1,103 / 1,555 ms | 358 / 761 ms |
| FinanceBench | 1 | 32 / 64 ms | 55 / 79 ms | 36 / 62 ms |
| | 8 | 35 / 74 ms | 182 / 237 ms | 59 / 104 ms |

Median / 95th percentile, each the middle one of three runs; 60 questions with one
caller, 160 with eight. The same 60 questions warmed the store. A run only counted when
other programs stayed under 12%; none was left out for its times. Filing search was
timed earlier, on a busier machine: it added 2 to 5 ms on FinanceBench.

Two things are shared. Rephrasings are searched for in the text alone, as tag lookups
took about two thirds of a search on the large store: the tags of the rephrasings changed
no result (+11/−11 on the tuning half, +10/−5 held out). And the text index is searched
for all wordings at once, beside the tags of the question.

## How

- The 24 stores and question sets of the bench24 run of 2026-12-24, opened read-only. FinanceBench and EnterpriseRAG with every question, BRIGHT too, the others
  with the 100 drawn for `bge24`.
- Three rephrasings per question by Claude Sonnet, which saw the question and one line
  about the store: the question in the document's words, keywords, and a sentence as it
  could stand there. Written once and saved; their hashes are in the receipt.
- Shipped `cymatix.toml`; `filing_search_enabled` read back from the running server.
- The first version of the merge gave the same first 100 documents as the script it
  replaces on all 3,004 questions.

## Tried and dropped

- Ranking the merged pieces again by how well text and path match all wordings: +20/−5
  on the tuning half of the ten, +13/−8 held out.
- A linear model over the same scores: +11/−9 on the tuning half, judged on a benchmark it
  had not seen.
- A list from EmbeddingGemma 2 for EnterpriseRAG: +6 of 470. The rephrasings already find
  20 of the 31 questions that only semantic search had found.
- Semantic lists for the question and its rephrasings, EnterpriseRAG: +9/−1 on the tuning
  half, +4/−0 held out, about 87% instead of 85%. Not built: it needs an embedding model
  for every question and hours on a GPU for a store of this size.
- The question alone when its first hit nearly repeats it, for AoPS and LeetCode: +11/−3 on
  the tuning half, +7/−5 held out.
- Lifting the next page or turn, keeping places for the question's own hits, and one piece
  per file: at most +2/−0 on the tuning half.
