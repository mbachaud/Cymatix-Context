# Table padding costs answers (2026-12-28)

**Result:** Docling lines up table columns with spaces. Without that padding, a model
answered 51 of 58 table questions right instead of 44 (+8 / -1, p = 0.039). Text from the
publisher gave 53. `[ingestion] squeeze_tables = true` takes the padding out. It ships off.

## Setup

- 100 random open-access papers from PubMed Central (AWS bucket `pmc-oa-opendata`), each
  with a PDF and the publisher's XML. Mostly biomedicine, no scans.
- 110 questions, 58 on a table and 52 on a passage, written by Claude Sonnet 5.6 from the
  XML. One more was dropped because its key was wrong.
- `/context` with `matching_parts = true` and three rephrasings per question. Sonnet 5.6
  answered, Claude Opus 5.6 graded without knowing the source.

| Papers read from | Right, all 110 | Right, tables (58) | Value in the packet, tables |
|---|---|---|---|
| Publisher's XML | 104 | 53 | 54 |
| PDF, `pdftotext` | 103 | 51 | 50 |
| PDF, Docling 2.159.2 | 94 | 44 | 45 |
| Docling, padding removed | 101 | 51 | 52 |

Docling's tables hold 1.23 million characters, 0.44 million without the padding. The
search was not the cause: the right paper came first for every question.

## What was and was not measured with this code

- The answers were made on beta `49da8d1` with the padding removed by a script before
  ingest. That script also turned `&lt;` and the like back into characters.
- `squeeze_tables = true` does not touch `&lt;`. Its packets hold the value asked for in
  the same 100 of 110 questions as the script's. No answers were made with it.
- The XML papers, whose tables have no padding, gave the same count with it on and off.
- The version without padding was added after the packets had been looked at and before
  any answer was read.

## Stores built before

They have to be built anew. Loading the 100 papers again into the store that held them
kept the padded pieces beside the new ones (2,136 documents became 2,753).

## Before it can be on by default

Other benchmarks with padded markdown, a run of the ingest parity checks with it off, and
answers made with this code.
