# The first few files whole (`[budget] whole_top_files`, 2026-12-27)

Written by Claude from runs it launched. Receipt:
`benchmarks/native/receipts/whole_top_files_2026-12-27.json`.

**The check on new questions failed.** On 120 EnterpriseRAG questions, the first five
files whole gave 3 more right answers, not the 5 points the rule asked for, for 58% more
tokens. Answers did get more complete. It stays off.

## Change

`matching_parts` (PR 721) sends the parts of each found file that match the question.
With `whole_top_files = 5` as well, the first five files come with all their text.

- The other files keep exactly the parts they had. What whole files take comes on top of
  the token budget.
- An answer stays within `context_max_chars` (100,000). A file that does not fit keeps its
  parts, and the next one is tried.
- All pieces of a whole file count as delivered.
- Only `/context` has it, and only in the Rust version.

## Why five

On 96 EnterpriseRAG questions, all with three rephrasings (PR 722):

| Whole files | Right | Expected facts in the answer | Tokens per question |
|---|---:|---:|---:|
| None | 69 | 76% | 13,974 |
| First 1 | 72 | 77% | 14,971 |
| First 3 | 75 | 80% | 18,795 |
| First 5 | 79 | 81% | 23,901 |
| All | 81 | 85% | 37,573 |

Five against none: +10 / -0, p = 0.002. These packets were put together outside the program.

## Check on questions that did not pick the 5

The rule and the questions were fixed before any packet was made. It holds if EnterpriseRAG
gains at least 5 points with p below 0.05, no other store gets clearly worse, and no packet
is over the limit. One model answered, another graded without knowing the setting.

| | Questions | Right, off | Right, on | Gained / lost | Tokens, off | Tokens, on |
|---|---:|---:|---:|---:|---:|---:|
| EnterpriseRAG | 120 | 87 | 90 | 3 / 0, p = 0.25 | 14,118 | 22,268 |
| FinanceBench | 60 | 39 | 41 | 2 / 0, p = 0.50 | 12,412 | 13,898 |
| MultiHop-RAG | 38 | 37 | 35 | 0 / 2, p = 0.50 | 11,171 | 22,488 |
| EnronQA v2 | 60 | 56 | 57 | 1 / 0, p = 1 | 12,011 | 13,920 |

- **The first rule failed:** 2.5 points on EnterpriseRAG, 95% range 0 to 5.8. The other two
  held.
- Answers on EnterpriseRAG hold 77.8% of the expected facts instead of 73.2%, 95% range of
  the gain 1.7 to 8.1 points. The 96 questions had shown about the same, 5.1 points.
- Seen afterwards, so only a guess at the cause: of the 10 answers gained on the 96, 8 were
  to questions that need several documents, and that set had many of them (34 of 96). The
  new set has 22 of 120, and none of those gained.
- 18 of the 30 answers still wrong on EnterpriseRAG with the setting on have no needed file
  in the packet at all.

## Size on 24 stores

Up to 100 questions each, with rephrasings, five whole files against none. No packet passed
100,000 characters, no found piece was lost, and the other files had the same text for every
question.

| Mean characters | Off | On | Times | Largest, on |
|---|---:|---:|---:|---:|
| SWE-bench | 27,240 | 80,364 | 3.0 | 98,415 |
| MULoc | 28,093 | 68,582 | 2.4 | 98,199 |
| MultiHop-RAG | 27,035 | 60,009 | 2.2 | 96,357 |
| CodeRAG docs | 27,815 | 54,947 | 2.0 | 97,569 |
| EnterpriseRAG | 28,986 | 52,476 | 1.8 | 91,869 |
| BRIGHT earth science | 20,168 | 27,572 | 1.4 | 89,042 |
| EnronQA padded | 26,441 | 34,442 | 1.3 | 92,940 |
| EnronQA v2 | 26,587 | 31,329 | 1.2 | 87,858 |
| FinanceBench | 27,338 | 32,141 | 1.2 | 50,514 |

The other 15 stores grow by at most 12%, eight of them not at all, because nearly all
their files are no longer than one piece. It took no measurable time: on EnterpriseRAG the median was 154 ms
with it, and 161 and 158 ms without.

A first version let whole files count towards the token budget. On 6 of the 900 questions
it was run on, from SWE-bench, MULoc and EnronQA padded, other files then lost text. That is
fixed and has a test.

## Limits

- The search work had used all EnterpriseRAG and FinanceBench questions before. "New" means
  only that they did not pick the 5 and had no graded answers in the packet work.
- 120 questions can miss a small gain. Both sets together would give 13 gained and none lost,
  but the first one picked the setting, so that flatters it.
- SWE-bench and MULoc have no reference answers, so nothing says whether three times the text
  helps there.
- One answering model and one grader. Other values than 5 were not checked again.
