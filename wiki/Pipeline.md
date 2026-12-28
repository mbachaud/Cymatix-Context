# Pipeline

- Seven stages run per turn. All of them are algorithmic: deterministic CPU math,
  no model call.
- So the way to an answer makes **zero model calls**. The one LLM in the system
  is the downstream model that consumes the assembled window, reached through
  `POST /v1/chat/completions`, or through whatever agent called `/context` in
  the first place.
- Every turn ends at the same fork: `know { found, confidence, gene_id_match }`
  or `miss { reason, escalate_to }`. See [Agent Contract](Agent-Contract).
- The Rust program gives the same documents, order and text as the Python
  version did, on all 13,095 questions of 24 stores.

![The seven-stage pipeline](assets/pipeline-flow.svg)

## Stage 0 — Classify

- A rule-based classifier assigns the query one of five classes: `arithmetic`,
  `factual`, `procedural`, `multi_hop`, `default`. **Algorithmic** — pattern
  scans over the query string, no model call.
- The class selects the decoder mode for the turn and the per-rule assembly cap
  that bounds how many documents reach the window.
- **Decoder mode is resolved from the class *and* the caller**, not the class
  alone. For the default `generic` caller the modes are `minimal`
  (`arithmetic`), `condensed` (`factual`), `full` (`procedural`, `multi_hop`),
  and none at all for `default`. A `small_moe` caller gets its own slate-shaped
  modes for the same classes. Callers select their branch with
  `caller_model_class` — see [HTTP API](HTTP-API).
- `[classifier] enabled` is the only toggle that ships. Per-class caps and
  decoder hints are code constants, not config, pending
  [#205](https://github.com/mbachaud/Cymatix-Context/issues/205). With the
  classifier disabled, every query takes the global path.
- The 2026-08-06 retrieval-layer ledger graded this stage KEEP-CHEAP:
  recall-identical, and its cap shrinks the splice input for free.

## Stage 1 — Extract

- Heuristic keyword, domain, and entity extraction from the query, by the same
  rules tagger that runs at ingest (regular expressions and word lists).
  **Algorithmic.**
- A caller-supplied `session_context` contributes path tokens, which are
  injected into the entity set. Those tokens are what later give
  `/context/packet` its coordinate-confidence signal, so supplying them
  materially changes retrieval — an HTTP A/B that varies `session_context` is
  not a clean ablation of anything else.

## Stage 2 — Retrieve

- The whole ranking surface, and **entirely algorithmic**. Candidate signals
  that fire at shipped defaults: FTS5 BM25 over document content, exact and
  prefix tag lookup, `[synonyms]` query expansion, an IDF lexical anchor, a
  filename anchor, harmonic co-activation edges, the cymatics 256-bin term
  spectrum, TCM session drift, ray-trace evidence, and an access-rate
  tiebreaker — plus a `party_id` scoping gate. Detail per signal:
  [Retrieval Dimensions](Retrieval-Dimensions).
- **Removed in 0.14.0:** BGE-M3 dense recall (`[retrieval]
  dense_embedding_enabled`, off since 2026-08-15) and SPLADE sparse
  expansion (`[ingestion] splade_enabled`, off since 2026-08-16), both
  removed in [#593](https://github.com/mbachaud/Cymatix-Context/issues/593).
- The Tier-0 path-key index (`[retrieval] pki_enabled`, off since
  2026-08-17) was removed in 0.14.0 in [#593](https://github.com/mbachaud/Cymatix-Context/issues/593). Each flip
  was receipt-gated; the receipts are on
  [Benchmarks and Receipts](Benchmarks-and-Receipts).
- **Harmonic tier on large pools.** When a candidate pool would bind more
  parameters than SQLite allows, the harmonic co-activation tier is skipped
  (one warning per store) rather than failing the query.
- **0.11.2 fix:** the prefix tag tier no longer fails on queries with more
  than 500 terms (SQLite's compound-SELECT limit,
  [#483](https://github.com/mbachaud/Cymatix-Context/pull/483)). At 500 terms
  or fewer the SQL is byte-identical, so ordinary queries cannot change rank.
- **Fusion.** Candidates are ranked by Reciprocal Rank Fusion, the default
  since 2026-07-06 — measured **+12pp gold-document delivery** over the legacy
  additive accumulator on the hardest internal bed (**0.74 vs 0.62**).
  The additive accumulator was removed in 0.14.0 ([#593](https://github.com/mbachaud/Cymatix-Context/issues/593)):
  `fusion_mode = "additive"` still parses, warns once and runs RRF.
- **Wave-1 ranking default (0.9.1,
  [#407](https://github.com/mbachaud/Cymatix-Context/pull/407)):** `[retrieval]
  rrf_k` moves **60 → 20**, tightening the rank-position discount so
  high-ranked candidates from any one signal survive fusion.

## Stage 3 — Re-rank

- **Model-free by default.** Two different things are called "rerank" here:
  1. **Pre-cap rerank** ([#341](https://github.com/mbachaud/Cymatix-Context/issues/341))
     — rescores the head of the fused list before the cap. From 0.13.2 it
     ships on (`[retrieval] rerank_enabled = true`) with the model-free,
     experimental `rerank_model = "coverage"` scorer: IDF-weighted query
     coverage over each candidate's full text plus its fused position. On
     0.13.1 and earlier the stage was off. Up to 0.15.0 a cross-encoder could
     take its place.
  2. **Post-fusion rerank classes** — algorithmic signals (authority, party
     attribution, access rate; the SEMA `sema_boost` class was removed in
     0.14.0, #593) that combine with the fused
     score through a per-class combinator. `eps_band` lets them break ties only
     inside a relative band of the leader's fused score, so they cannot
     overturn a decisive fusion result. Packets (`/context/packet`) follow the same rule from
     0.16.0 (`packet_combinator`); before, their boosts were added to the score.
- **Wave-1 combinator default (0.9.1,
  [#407](https://github.com/mbachaud/Cymatix-Context/pull/407)):**
  `rerank_combinator_by_class` extends from `{multi_hop, default}` to **all
  five classifier classes**, all mapped to `eps_band`.
- **What wave-1 measured**, on the 829k bed at full needle power (n=470):
  gold-document delivery **0.555 → 0.630**, recall@12 **0.651 → 0.681**, median
  gold rank **3 → 2**, and **zero question-type regressions**. Both halves of
  the flip ship as a single commit, so the whole thing reverts with one
  `git revert`.

## Stage 4 — Splice

- **The matching parts of each file.** For `/context` the stored pieces of a found file
  are joined, and the parts that match the question fill the token budget
  ([Configuration](Configuration#matching-parts-from-0160)).
- **With `matching_parts = false`,** each surviving candidate is cut to the splice target by
  a query-aware trim: a prefix cut that rescues lines holding query terms
  instead of losing them past the cut. Every published board up to 0.15.0 ran it.
- No model is used. Up to 0.15.0 a language model could do this instead; that is gone.

## Stage 5 — Assemble (and the Stage 7 freshness gate)

- Joins the surviving parts, enforces the token budget (`[budget]
  retrieval_tokens`, legacy `expression_tokens`, default **7000**) and the
  per-turn document cap (`max_docs_per_turn`, legacy `max_genes_per_turn`,
  default **12**). **Algorithmic.**
- **Legibility headers** (`legibility_enabled = true`) attach one metadata line
  per document: which tiers fired, a confidence marker, the short document id,
  and the raw-to-compressed character counts. Flip to `false` to restore plain
  dividers for a bench A/B.
- **Freshness gate (Stage 7)** runs during assembly and demotes stale, cold, or
  superseded documents — downgrading the response to
  `miss(reason="stale" | "cold" | "superseded")`. It is the reason a document
  can be retrieved and still not be answerable from.
- **Freshness basis (0.11.2, opt-in).** The default `[context] freshness_basis
  = "clock"` is age-since-verification decay, so a static store turns
  all-stale about 15 days after ingest, and a source this machine cannot find
  reads as stale. `"source"` checks the source instead: unchanged on disk since
  verification = verified, changed = needs refresh, not on this disk =
  unknown (`stale_risk` for ordinary tasks) rather than stale. On the ERB 947k
  bed the clock basis forced 470/470 queries to `miss(stale)` before know
  confidence was read.
- **Session delivery register** (`session_delivery_enabled = true`) tracks what
  each session has already received and elides repeats behind a pointer stub.
  The multi-turn savings figure (~40%) is an **unverified design estimate**
  pending the `cymatix_session_tokens_saved_total` counter. Pass
  `ignore_delivered: true` in the `/context` body for benchmarks.
- **Abstain tier.** When post-refinement retrieval is weak on both the absolute
  score and the score ratio, assembly returns a marker-only window rather than
  a broad fallback — the store says "I can't help" instead of spending tokens
  proving it. Under RRF these gates run ratio-only; the absolute floors were
  calibrated against additive fusion.
- **Control-tag neutralization** (`neutralize_control_tags = true`, default on
  since 2026-08-19) escapes a literal `<cymatix:` in retrieved content so an
  ingested document cannot forge the genuine no-match control tags.
- **0.9.1 seat floor (`[budget] min_delivered_docs`,
  [#409](https://github.com/mbachaud/Cymatix-Context/pull/409), default
  **12** since 2026-08-30; `0` = legacy eviction-only trim).** The floor lifts
  the classifier's per-rule assembly cap to at least N and truncates the
  largest parts instead of evicting whole documents. Measured at floor 12:
  delivered **0.630 → 0.668** (**+18/−0** needles), per-type completeness
  **0.65 → 0.85**, the constrained slice **0.80 → 0.97**; graduated on three
  corpora with zero paired delivered losses and the ranking bases untouched.
  The receipts grade delivery, not answer quality under a widened seat count —
  that lane is still owed.
- **The floor also reaches the TIGHT and FOCUSED budget-tier cuts**
  (`[budget] tier_seat_floor_enabled`, added opt-in in 0.10.0, **default
  `true` since 2026-12-02**, [#430](https://github.com/mbachaud/Cymatix-Context/issues/430) /
  [#469](https://github.com/mbachaud/Cymatix-Context/issues/469)). Before the
  flip about a third of ERB queries delivered only 6 seats. Tier labels and
  the final token budget are kept. Paired ERB 947k receipts: delivered
  gained on four beds with zero losses (+6/−0 to +11/−0), recall@12
  unchanged, about 5% more characters per packet. Set `false` for the legacy
  6-seat FOCUSED cut.
- **Matching parts (`[budget] matching_parts`, default `true` from
  0.16.0).** `/context` puts each found file together again and fills the budget with
  the parts that match the question, instead of cutting every piece at the same length.
  See [Configuration](Configuration#matching-parts-from-0160).
- **Other 0.10.0 opt-ins at this stage**, all default off and all gated on
  [#469](https://github.com/mbachaud/Cymatix-Context/issues/469):
  - `[budget] full_text_delivery` delivers complete stored bodies plus up to
    `companion_chunks` (default 4) question-ranked chunks from sources already
    selected. Primary ranking is untouched; packets expose the supplements in
    `companions`. It uses more downstream tokens: on the 947k bed a 12 + 4
    packet averaged 15,917 tokens against 8,345 compressed.
  - `[budget] wire_format = "canonical"` writes `<DOCUMENT>` blocks,
    `[document=…]` headers and canonical JSON keys instead of the legacy
    `<GENE>` vocabulary. See [Lexicon](Lexicon).

## Stage 6 — Persist

- The query-and-response exchange is packed back into the knowledge store in
  the background, off the response path. **Algorithmic** (the CPU tagger path).
- It belongs to the party the chat acted as, so other parties' searches do not
  find it. Exchanges saved up to 0.14.2 have no owner and stay visible to every
  party.
- This is what makes the store grow with use, and why co-activation edges
  strengthen between documents that keep getting retrieved together. The links
  come from every question, not only from chats. From 0.16.0 they are made only
  with `[retrieval] learn_from_questions = true`.
- **Not on the per-turn path:** `[sync]` (0.11.0, default off) runs its own
  in-process pass over tracked folders, re-ingesting changed files and
  tombstoning the stale chunks of changed or deleted ones. A store marked
  Freeze (0.11.2) opens read-only: its knowledge content is not written,
  including by queries. See [Architecture Map](Architecture-Map).

## After the pipeline: the packet trace

- Every `/context` and `/context/packet` response carries a ULID `packet_id`
  (body field and `X-Cymatix-Packet-Id` header) since 0.11.2, whether tracing
  is on or not.
- With `[trace] enabled = true` (default **true** from 0.13.2, opt-in before;
  [#493](https://github.com/mbachaud/Cymatix-Context/issues/493)), the HTTP
  route writes one record per request **after** assembly and the know/miss
  decision: delivered chunk ids, keyed hashes, ranks, scores, the verdict,
  and a replay fingerprint. It reads what the pipeline already produced and
  changes nothing it delivers; the 0.11.3 witness with tracing on reproduced
  exactly. Cost at 947k is under 1 ms per request since 0.11.3. Details:
  [Observability](Observability).

## Where the model boundary sits

| Stage | What it does | Ships on? |
|---|---|---|
| 0 Classify | rules | on |
| 1 Extract | rules | on |
| 2 Retrieve | text search, tags, links, fusion | on |
| 3 Re-rank | query coverage, tie-breaks | on |
| 4 Splice | the parts of each file that match the query | on |
| 5 Assemble + 7 Freshness | budget, headers, checks | on |
| 6 Persist | rules tagger | on (background) |

- The honest one-line version: *ingest → tag → encode → store → query →
  retrieve → weigh → label → emit* is all CPU; the pipeline crosses the model
  boundary exactly once, at answer generation, and that call is the caller's.

## The four entry flows share these stages

| Endpoint | What it runs | What it returns |
|---|---|---|
| `POST /context` | Stages 0–7, full path | Assembled context + citations + know/miss |
| `POST /context/packet` | Stages 1–2 + the weighing layer; skips splice | Pointers labelled `verified` / `stale_risk` / `needs_refresh`, plus `refresh_targets` — no assembled content |
| `POST /context/refresh-plan` | Packet internals, filtered | `refresh_targets` only — the reread plan |
| `POST /fingerprint` | Stages 1–2 + refiner pass | Scored document pointers, tier contributions, and honest floor accounting — no content, no packet labels |

- The packet path is the **agent-safe** surface: model-free end to end, and it
  returns what to reread rather than a bundle to trust. Full request and
  response shapes: [HTTP API](HTTP-API).

## Go deeper

- [`rust/cymatix-core/src`](https://github.com/mbachaud/Cymatix-Context/tree/master/rust/cymatix-core/src) — the engine: `retrieve.rs`, `rank.rs`, `assemble.rs`, `window.rs`
- [`docs/specs/packet-trace-v0.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/specs/packet-trace-v0.md) — the packet trace record, levels, and read endpoints
- [`docs/benchmarks/2026-08-06-retrieval-layer-ledger.md`](https://github.com/mbachaud/Cymatix-Context/blob/master/docs/benchmarks/2026-08-06-retrieval-layer-ledger.md) — the dated cost/impact ledger this page cites for splice and classifier
- Next: [Retrieval Dimensions](Retrieval-Dimensions) · [Agent Contract](Agent-Contract) · [Configuration](Configuration) · [Benchmarks and Receipts](Benchmarks-and-Receipts)
