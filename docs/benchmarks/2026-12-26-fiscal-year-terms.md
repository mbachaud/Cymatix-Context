# Plain years for fiscal years (`[retrieval] fiscal_year_terms`, 2026-12-26)

Written by Claude (Opus 5.6) from runs it launched. Summary receipt:
`benchmarks/native/receipts/fiscal_year_terms_2026-12-26.json`.

## Change

People ask for `FY2018`, `FY'18` or `FY18`; filings print `2018`. With
`fiscal_year_terms = true` the Rust version searches for the plain year too. It is
off by default, and only Rust has it. It takes the place of PR 528, which changed
the Python version.

PR 528 cannot be ported word for word. It changed the keywords only, and full-text
search got its words from those then. Since then full-text search reads the question
itself, so the same change now reaches the tags alone and is worth +2 instead of +10.
This one changes what every search of a request sees. It also adds the year instead of
replacing what was asked, so documents that print `FY2018` are still found.

## Result

FinanceBench, all 150 questions, 118 of which contain `FY`. A question counts when
the answer holds a piece of a right page.

| Setting | Answered | Against off | Median, 95th percentile |
|---|---:|---|---|
| off | 25 | | 18.0 ms, 47.7 ms |
| on | 35 | +10 / -0 (sign test p = 0.002) | 19.4 ms, 46.8 ms |
| PR 528 word for word | 27 | +2 / -0 | |
| year in place of `FY2018` | 35 | +10 / -0 | |

By kind of question: metrics 2 to 7, domain 5 to 8, novel 18 to 20, of 50 each.

489 SWE-bench questions, none with a fiscal year: the same documents, on and off.
A question without one is passed on unchanged.

## How

- Store: 53,686 pages of the 366 readable PDFs of `patronus-ai/financebench`, one
  file per page (`pdftotext`), read in by `cymatix ingest` with the rules tagger.
  77,370 pieces. This is not the store of the release board, which was made with pypdf
  and spaCy, so compare only the rows above with each other.
- Questions and right pages: `benchmarks/dogfood/financebench/`.
- `cargo run --release -p cymatix-core --example delivered`, shipped `cymatix.toml`
  with and without the setting, three threads on four shared cores.

## Not measured

- The recorded stores of the release board, and the 947k store.
- `/context/packet`, which uses the same words. Only that the code path is shared.
- Whether a model answers better.

Before it becomes the default it needs those stores. `ANSWER_KEY.md` stays valid while
it is off; on, answers change for questions with a fiscal year.
