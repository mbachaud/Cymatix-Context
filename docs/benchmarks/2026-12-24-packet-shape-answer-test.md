# Which response should a model answer from? (2026-12-24)

A light test before v0.15.0: 40 questions, two reader models, three response
shapes, one judge. It is **small and single-run**: good for spotting large
differences, not small ones.

## Result

Right answers on the 32 questions whose right document was in the `/context`
response:

| Reader | `/context`, `legacy` wording (default) | `/context`, `canonical` wording | `/context/packet` |
|---|---:|---:|---:|
| Claude Haiku 5.5 | **12** | 10 | 4 |
| Claude Sonnet 5.6 | **20** | 18 | 6 |

- **Answer from `/context`, not from a packet.** Question by question, Sonnet
  was right only with `/context` 15 times and only with the packet once; Haiku
  10 and 2. A packet item is a 280-character excerpt, 16 of them here. The
  `/context` text is about 27,000 characters. Packets are made for choosing
  which files to open, and readers with nothing to open mostly said "not found".
- **The two wordings are not measurably different.** `legacy` was right alone 6
  times and `canonical` 2 times over both readers (exact test, p = 0.29). They
  cost the same number of tokens.
- **Nobody made up an answer when the document was missing.** On the 8 questions
  whose right document `/context` did not deliver, all 48 replies were "not
  found".

Every response also said `miss` and "do not answer", because `know` was not
calibrated for these stores. That may have lowered all the numbers, and it
changed nothing about the comparison.

## Method

- **Questions:** 10 each from ERB (947k), FinanceBench, MuSiQue and MultiHop-RAG,
  drawn with a fixed seed: 8 with the right document delivered and 2 without.
- **Responses:** from `cymatix-rs` at `747dc7f1` with the shipped `cymatix.toml`,
  given to the reader as the MCP tools return them. Python gives the same
  documents and text.
- **Readers:** `claude-haiku-5-5` and `claude-sonnet-5-6`, one call per response,
  no tools, told to answer only from the response or to say `NOT_FOUND`.
- **Judge:** `claude-opus-5-6` saw the six answers to a question together,
  shuffled and unlabelled, with the reference answer. No person checked its
  verdicts.

| Bed | Reader | `legacy` | `canonical` | packet |
|---|---|---:|---:|---:|
| ERB 947k | Haiku / Sonnet | 2 / 2 | 2 / 1 | 0 / 0 |
| FinanceBench | Haiku / Sonnet | 4 / 8 | 3 / 7 | 1 / 1 |
| MuSiQue | Haiku / Sonnet | 1 / 3 | 0 / 3 | 0 / 2 |
| MultiHop-RAG | Haiku / Sonnet | 5 / 7 | 5 / 7 | 3 / 3 |

Right answers of 10. The counts, including partial and wrong ones, are in the
`answer_test` part of the
[receipt](../../benchmarks/native/receipts/board_v0150_release_2026-12-24.json).
