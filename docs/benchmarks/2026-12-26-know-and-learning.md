# A store that learns from its questions, and what that does to "know" and to packets (2026-12-26)

Written by Claude (Opus 5.6) from runs it launched. Receipt: `benchmarks/native/receipts/know_and_learning_2026-12-26.json`. "Right" means that a
document the benchmark marks as right was delivered.

## Result

- **A server that learned from its questions said `know` about half as often on `/context` and hardly ever on packets.** All earlier numbers on
  `[know] self_calibrate` come from stores that learned nothing.
- **The cause was the calibration, not the answers.** The store asks its past questions again, and it has learned from exactly those which documents to
  bring. Without the best match such an answer still looks good, so the store concludes that it cannot tell.
- **Fixed:** the calibration now leaves out what was learned. Answers do not change, and no answer needs another search. `know` is back to what it is
  without learning.
- **Found on the way, not changed:** right after use, packets lose right documents, because recent use is added at full size
  there, as other boosts are. See the end.

## What a store learns

| Kind | Where | What it does |
|---|---|---|
| Recent use | `recent_accesses` of a document | A boost of 0.05 for each use in the last hour, at most 0.25 |
| Used together | `co_activated_with` of a document | The others are brought along, and lifted when they are found too |
| Pairs | `harmonic_links`, source `co_retrieved` | Lifts both when both are found |

Saved chats become documents as well, but only the chat proxy saves them, and none were in these runs.

## Which kind changes the verdict

Two stores, 500 questions learned from. Calibrated on 400 of these or on 400 that were never asked, 40 random draws, judged on questions never asked.
Share of questions called known on `/context`, with the older code:

| Learned | csnccr_ruby, asked | csnccr_ruby, never asked | stackoverflow_qa, asked | stackoverflow_qa, never asked |
|---|---:|---:|---:|---:|
| nothing | 22.4% | 12.9% | 40.6% | 33.4% |
| recent use | 20.8% | 12.2% | 26.0% | 34.2% |
| used together | 22.1% | 12.1% | 32.0% | 31.7% |
| pairs | 13.3% | 13.5% | 40.5% | 32.4% |
| used together and pairs | **1.9%** | 6.7% | 32.9% | 30.8% |
| all | **1.2%** | 3.2% | 32.8% | 28.8% |

- On `/context` it takes both kinds of links together. Asking the same questions again makes it worse but is not all of it.
- On packets recent use alone is enough: no draw said `know` any more on either store.
- **A single run says little.** Without any learning, one half of the questions of csnccr_ruby gave 152 known of 500 and another 23 of 251. The drop from 114
  to 0 that started this was a real effect, but of that size only by chance.
- **An old calibration is not the problem.** One made before the learning goes on working after it, which is what led to the fix.

## The fix on twelve stores

Stores used before, five of them weak ones. A server answered 500 questions the usual way. "Over an hour ago" leaves out recent use. Calibrated on
400 of the asked questions, 40 draws, judged on 12,117 questions never asked. Called known / right of these:

`/context`:

| Store | Learned nothing | Over an hour ago: before | now | Just now: before | now |
|---|---:|---:|---:|---:|---:|
| CoIR csnccr_ruby | 22.4% / 94% | 1.9% / 95% | 21.3% / 94% | 1.2% / 96% | 21.0% / 94% |
| CoIR stackoverflow_qa | 40.8% / 96% | 33.1% / 98% | 40.7% / 96% | 33.0% / 98% | 40.0% / 96% |
| CoIR apps | 9.9% / **4%** | 11.2% / **4%** | 9.8% / **4%** | 9.1% / **4%** | 10.0% / **4%** |
| CoIR csnccr_go | 6.9% / **79%** | 7.8% / **76%** | 6.5% / **77%** | 7.8% / **77%** | 6.5% / **77%** |
| cqadupstack_mathematica | 1.6% / **73%** | 1.8% / **80%** | 1.5% / **74%** | 1.2% / **82%** | 1.6% / **74%** |
| cqadupstack_gis | 2.0% / 87% | 4.5% / 92% | 2.0% / 87% | 7.7% / 91% | 2.0% / 87% |
| cqadupstack_stats | 11.3% / **84%** | 1.7% / **81%** | 10.9% / **84%** | 1.7% / **84%** | 10.6% / **83%** |
| cqadupstack_wordpress | 6.6% / **77%** | 0% | 6.3% / **79%** | 0.6% / 90% | 6.3% / **79%** |
| CoIR csnccr_javascript | 11.0% / 92% | 9.3% / 93% | 11.1% / 92% | 10.5% / 92% | 11.1% / 92% |
| CoIR csnccr_java | 2.7% / 92% | 8.2% / 91% | 2.6% / 92% | 3.9% / 93% | 2.7% / 92% |
| CoIR csn_go | 24.6% / 94% | 0% | 23.9% / 95% | 0% | 23.6% / 94% |
| CoIR synthetic_text2sql | 18.1% / 98% | 13.8% / 98% | 17.9% / 98% | 8.0% / 99% | 18.0% / 98% |
| **mean known / right of all known** | 13.1% / 87.1% | 7.8% / 82.3% | 12.9% / 87.1% | 7.1% / 83.1% | 12.8% / 86.8% |

`/context/packet`, means only: 3.4% / 92.4% without learning; over an hour ago 1.3% / 91.2% before and 3.3% / 92.5% now; just now 0.0% / 85.0% before and 2.5% /
90.2% now.

**The fix brings back what the store did before it learned, weak stores included.** It makes no weak store safer: CoIR apps is as wrong as it was. Five of the twelve stay under 85%.
The measurement leaves learning out by using a copy that never learned. The code does it with the reader of the store; its test compares both and
fails when any one of the three kinds is let in.

## What learning does to the answers

Right documents for the 12,117 questions never asked:

| Path | Learned from | Lost | Won | Right before |
|---|---|---:|---:|---:|
| `/context` | 50 questions just now | 15 | 7 | 7,174 |
| | 500, over an hour ago | 21 | 4 | |
| | 500 just now | 46 | 8 | |
| packets | 50 questions just now | 61 | 6 | 6,687 |
| | 500, over an hour ago | 16 | 5 | |
| | 500 just now | **229** | 23 | |

- **Packets lose 3% of their right answers right after heavy use,** most of all at the code stores. Benchmark questions have little to
  do with each other; somebody who stays on one topic may gain from recent use, which this cannot show.
- **Why use makes it worse:** packets add the boosts to the fused score, where `/context` lets them decide only between nearly equal scores. Leaving out recent
  use alone takes the losses from 229 to 16.
- **Recent use is not the main fault of packets (added 2026-12-27).** The same sum also takes 2 points for a question word in the file path and 1.5 for one
  among the first three tags (`boosts.rs`), while the best match scores about 0.6 according to a later test of the ranking. These act without any learning,
  so they are the likely reason for most of what the next setting wins on a store that learned nothing. That was not measured here.
- **With `[retrieval] rerank_combinator = "eps_band"` packets do the same as `/context`.** That is an existing setting. On these stores packets then
  hold a right document for 7,122 questions instead of 6,687 without learning, and for 7,107 instead of 6,481 after it. No store loses. The setting was tried once and on
  stores used before, eight of them about code, so it needs a test of its own before it becomes the default.
- **Tested since on all 24 beds (2026-12-27, separate work, not in this receipt):** right documents in packets from 54.4% to 57.7% on fresh stores and
  from 54.1% to 57.7% after 500 questions. SWE-bench, FinanceBench and BRIGHT Pony lost a few, possibly by chance. The default stays as it is for now.
