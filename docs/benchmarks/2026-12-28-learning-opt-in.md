# Asking again gives the same answer (`[retrieval] learn_from_questions`, 2026-12-28)

Written by Claude (Opus 5.6) from runs it launched. Receipt:
`benchmarks/native/receipts/learning_opt_in_2026-12-28.json`, made by
`benchmarks/native/repeat_answers.py`.

## Change

The README promises "same query, same answer". That held only for requests with
`read_only: true`. By default every question marked its documents as used and linked
them with each other, and both count when the next question is ranked. The Rust version
now does this only with `learn_from_questions = true`. The Python version is unchanged.

## Result

Five rounds of the same questions, each on a fresh copy of the store. Questions whose
answer in round 5 differed from round 1:

| Store | Path | What differs | Learning on | Learning off |
|---|---|---|---:|---:|
| Wiki and docs, 40 questions | `/context` | Documents | 10 | 0 |
| | | Order | 24 | 0 |
| | | First document | 3 | 0 |
| | `/context/packet` | Documents | 25 | 0 |
| | | First document | 8 | 0 |
| Test fixture, 92 questions | `/context` | Documents | 28 | 0 |
| | | Order | 43 | 0 |
| | | First document | 4 | 0 |
| | `/context/packet` | Documents | 38 | 0 |
| | | First document | 6 | 0 |

With learning off the text of every `/context` answer was the same, character for
character. For packets only the documents and their order were compared. Learning on with
`read_only: true` in every request gave the same as off.

## Does that cost right answers?

Not measured here: neither store has labels. A larger run did measure what learning does
to answers, for the calibration of `know` (pull requests 724 to 727,
`docs/benchmarks/2026-12-26-know-and-learning.md` there). On twelve stores and 12,117
questions never asked before, right after 500 other questions `/context` lost 46 right
answers and won 8, and packets lost 229 and won 23. Benchmark questions have little to do
with each other, so that run cannot show a gain for somebody who stays on one topic.

## What still changes an answer

- A document that is added, changed or removed.
- A session: it leaves out what it was sent, and follows its topic.
- Time: documents of the last two days rank a little higher, and labels say how old a
  document is.
- What a store learned before stays and still counts. The boost for recent use ends after
  an hour.
- `cymatix query --learn`, and chats the proxy saves as documents.

## What gets worse

`GET /context/expand` follows the links that questions make. Ingest makes none (0 links
in the wiki and docs store), so on a store that never learned it finds nothing.
