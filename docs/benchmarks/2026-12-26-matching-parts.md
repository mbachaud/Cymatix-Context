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
   same budget is full. Gaps are marked `[...]`.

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

Then the Rust program itself, on 27 EnterpriseRAG questions not used before:

| Setting | Right | Mean tokens |
|---|---:|---:|
| off | 15 | 13,484 |
| on | 22 | 13,266 |

+7 / -0, p = 0.016. 40 were planned; a spending ceiling ended the run.

3,004 questions on the 24 stores of the benchmark board and its extension:

- Off, the text equals that of beta `3af2f9c7` for every question.
- On, every piece that was delivered before still is, so the delivery rate of every
  store is the same.
- Text per answer is within 1% on EnterpriseRAG, SWE-bench and LoCoMo. It grows where
  the trimmed packet left budget unused: by 60% on BRIGHT earth science, by at most
  23% on every other store.
- Median time on EnterpriseRAG 294 ms off, 364 ms on; 95th percentile 772 and
  1,089 ms. Other work ran on the machine, so take these as rough.

## Not measured

- Answers on stores other than EnterpriseRAG. Its questions and files are synthetic,
  so the answering model cannot know them.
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

Before it becomes the default it needs answers on more stores, and a decision on the
extra text where budget was left.
