# Matching parts by default (`[budget] matching_parts`, 2026-12-27)

Written by Claude from runs it launched. Receipt:
`benchmarks/native/receipts/matching_parts_default_2026-12-27.json`. What the setting does
and how it was chosen: [2026-12-26-matching-parts.md](2026-12-26-matching-parts.md).

## Change

`matching_parts` is `true` without a word in `cymatix.toml`. Only `/context` and what
builds on it (the MCP tool `cymatix_context`, the chat proxy) send other text.

- **Way back:** `[budget] matching_parts = false`.
- Settings with `full_text_delivery = true` and no word on `matching_parts` keep sending
  whole documents. Without that rule such a server would no longer start, as both
  together are refused.

## Answers

60 EnterpriseRAG questions, none in an earlier answer test of the setting, chosen before
any answer. Both arms rank packets as PR 728 does, which does not touch `/context`. One
model answered from the text of `/context`; another graded both answers to a question in
one call without knowing which was which. One question was not graded.

| 59 questions | Off | On |
|---|---:|---:|
| Right | 25 | **33** |
| Partly right | 7 | 7 |
| Wrong | 4 | 3 |
| "Not found" | 23 | 16 |
| Right piece found | 41 | 41 |
| Mean tokens read | 13,649 | 13,499 |

+11 / -3, sign test p = 0.057, so by itself this may still be chance. It points the same
way as the test of the first version (20 against 30 of 40, +10 / -0, p = 0.002), on other
questions. In the three lost ones the right piece was found, and the packet or the answer
then left out something: once the whole answer, twice a detail.

**Not run:** 40 FinanceBench questions planned for the same test. The spending cap set
beforehand stopped it after the first. What is known there comes from the earlier tests:
with rephrasings the first version had 33 of 40 right with and without it, and on 40 other
questions the second had 34 where the first had 33.

## Packets on 24 stores

3,004 questions, one program, off against on:

- Every piece that was delivered before still is. A right piece is among them for 1,566
  questions in both.
- `/context/packet` gives the same answer to all 3,004.
- `/context` sends 7% more text on average. It is the same within 2% on EnterpriseRAG,
  SWE-bench, MultiHop-RAG, MuSiQue, LoCoMo, MuLoCo, CoSQA, CodeRAG solutions and BRIGHT
  pony. It grows where the found pieces left budget unused: BRIGHT earth science +60%,
  economics and psychology +22%, Stack Overflow +17%, the others at most +15%. The
  largest reply is estimated at 9,830 tokens, against 9,928 before.
- `know` as shipped says `miss` to every question in both arms, with
  `freshness_basis = "clock"` and `"source"`. With `self_calibrate` it looks only at the
  found pieces, not at the neighbours sent along; that is from the code, not measured here.
- `context_health.status` says `aligned` instead of `sparse` for 138 questions, as it
  counts how full the budget is, and the reverse for 3.
- Median time on EnterpriseRAG 191 ms off, 197 ms on; 95th percentile 504 and 494 ms, on
  a machine in use. On MultiHop-RAG 15 and 20 ms.

## Not measured

- Whether the extra text on the BRIGHT stores helps an answer. It costs tokens there.
- Answers on the 22 stores other than EnterpriseRAG and FinanceBench, apart from 15
  MultiHop-RAG questions (14 right either way).
- Linux and macOS, except by the checks of the pull request.
