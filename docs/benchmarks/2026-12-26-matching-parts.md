# The matching parts of each file (`[budget] matching_parts`, 2026-12-26)

Written by Claude from runs it launched. Receipt:
`benchmarks/native/receipts/matching_parts_2026-12-26.json`.

## Change

`/context` fits 12 pieces into its budget by cutting each at the same length. On the
947k EnterpriseRAG store that drops 46% of the text of the pieces it found, wherever
the answer stands. With `matching_parts = true` the Rust version

1. puts each file it found together again from its stored pieces. A piece that ingest
   cut at the full 4,000 characters is joined without a seam, so table rows and
   sentences are whole again. A shorter one gets its blank line back;
2. sends the start of each file, the best part of every piece the search found, and
   then the parts of about 600 characters that match the question best, until the
   same budget is full. Gaps are marked `[...]`;
3. keeps things together that say little apart. A table of up to 1,500 characters is one
   part, rows of a longer one bring its head along, and a heading stays with its text.
   A file of at most 4,000 characters, one piece, comes whole when it fits.

Step 3 came later. "First version" below is without it (`530b2f79`), "second version"
with it (`8d7e289b`).

Each file is one block, the best file first. No model is involved. It is off by
default, and only Rust has it.

## Cause

60 EnterpriseRAG questions, the same 12 pieces in the same order each time, one
answering model, one grader that saw all variants of a question together:

| What the model read | Right | Mean tokens |
|---|---:|---:|
| The whole reply of `/context` | 26 | 16,775 |
| Only its text, without the fields around it | 26 | 13,436 |
| The trimmed pieces without any markup | 26 | 11,977 |
| The same pieces untrimmed, without markup | 33 | 20,378 |
| The reply with `expression_tokens = 25000` | 33 | 25,674 |

Trimming costs the answers (+7 / -0 without it, sign test p = 0.016). The fields and
markup cost tokens, not answers.

## Result

A prototype of three ways to fill the packet, on the same 60 questions, graded in one
sitting with the trimmed and the untrimmed pieces:

| What the model read | Right | Mean tokens |
|---|---:|---:|
| Trimmed pieces | 25 | 11,977 |
| Untrimmed pieces | 32 | 20,378 |
| Matching parts, 25,000 characters | **35** | **11,480** |
| Found files completed in order, 32,000 characters | 34 | 13,634 |
| 8 whole pieces, then their files completed, 48,000 characters | 35 | 19,702 |

Matching parts against trimmed pieces: +10 / -0, p = 0.002. Against untrimmed pieces
+5 / -2, which may be chance.

Then the Rust program itself, on 27 EnterpriseRAG questions not used before (first
version): 15 right with the setting off, 22 with it on, +7 / -0, p = 0.016.

### Three stores, alone and with rephrasings

95 questions, first version. "Rephrasings" is the `rephrasings` field of
[PR 722](https://github.com/mbachaud/Cymatix-Context/pull/722) with three rephrasings by
a small model. All four answers to a question were graded in one call. The 40
EnterpriseRAG questions include the 27 above, answered again.

| Right answers | Neither | Matching parts | Rephrasings | Both |
|---|---:|---:|---:|---:|
| EnterpriseRAG, 40 | 20 | **30** | 21 | 27 |
| FinanceBench, 40 | 9 | 6 | **33** | **33** |
| MultiHop-RAG, 15 | 14 | 14 | 14 | 14 |
| All, 95 | 43 | 50 | 68 | **74** |
| Mean tokens | 12,014 | 12,053 | 12,265 | 12,279 |

- EnterpriseRAG: matching parts +10 / -0 against neither, p = 0.002. The search had the
  right piece for 31 of the 40 in every column, so only the packet made the difference.
- FinanceBench: a right page was found for 6 questions without rephrasings and for 33
  with them. Matching parts alone lost 3 and gained none, p = 0.25. In two of the three
  no right page was found either way. In the third, Foot Locker's votes per director,
  the row with the answer was left out. The second version sends it.
- Both together against rephrasings alone: +8 / -2, p = 0.11. Both against matching parts
  alone on EnterpriseRAG: +1 / -4, p = 0.38. Either may be chance.

### Second version

Where the right file was found, how much of what answers the question is in the packet?
No model, three rephrasings, only questions outside the test above:

| | First | Second | Questions better / worse |
|---|---:|---:|---:|
| FinanceBench, figures of the benchmark's evidence | 82.4% | 86.6% | 20 / 6, p = 0.009 |
| FinanceBench, words of the answer | 90.3% | 90.9% | 11 / 5, p = 0.21 |
| EnterpriseRAG, words of the answer | 89.0% | 89.1% | 12 / 6, p = 0.24 |

It was the third variant tried on these questions, so 0.009 flatters it. Keeping tables
together did nothing here by itself; whole short files made the difference.

Answers on 40 other FinanceBench questions, both versions with rephrasings: 33 right with
the first, 34 with the second (+1 / -0), for the same tokens. That is no measurable gain.

### Packets on 24 stores

3,004 questions on the stores of the benchmark board and its extension, second version:

- Off, the text equals that of beta `3af2f9c7` for every question.
- On, every piece that was delivered before still is, so the delivery rate of every
  store is the same.
- Text per answer is within 1% on EnterpriseRAG, SWE-bench, MultiHop-RAG and LoCoMo. It
  grows where the trimmed packet left budget unused: by 60% on BRIGHT earth science, by
  at most 23% on every other store.
- Median time on EnterpriseRAG 154 ms off, 146 ms on; 95th percentile 395 and 349 ms.
  Each ran once, so the setting costs no time that could be told from noise.

## Not measured

- Answers of the second version on EnterpriseRAG, and on the other 21 stores of either.
  EnterpriseRAG is synthetic, so the answering model cannot know it. FinanceBench is
  public, and some questions there were answered without a right page.
- `/context/packet`, which has its own way to shorten text and does not use the setting.
- Another answering model or grader for the runs above.

## Limits

- Delivered ids now include the neighbours whose text went along, so there can be more
  than 12. Compare delivery rates by the found pieces only.
- A source whose pieces do not all say where they stand is not put together. Its
  pieces come one by one, as parts.
- Of a long file, only the pieces within 20 of a found one are looked at.
- Words are compared by their first seven letters. Text without spaces between words,
  such as Chinese, matches poorly and mostly gets the start of each file.
- In a session, a file is only left out when the same text was sent before. Another
  question may need another part of it.

- Tables are told by their lines: figures or bars, with short lines between. Text that
  looks like that without being a table is kept together too.

Before it becomes the default it needs answers of the second version on EnterpriseRAG and
more stores, and a decision on the extra text where budget was left.

**Later:** those EnterpriseRAG answers are in
[2026-12-27-matching-parts-default.md](2026-12-27-matching-parts-default.md), which makes it
the default. Answers on more stores are still missing.
