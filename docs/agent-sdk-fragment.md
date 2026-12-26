# The prompt fragment for agents

This text teaches a model to honor the know/miss answer of `/context` and
`/context/packet`. Without it a capable model papers over
`do_not_answer_from_genome: true` and falls back to what it learned in training.
The sentence "scored as a hard failure" does the most.

Put the block below into the system prompt of the agent, as it is.

**For a server with `[budget] wire_format = "canonical"`** replace the names of
the fields, so that they match its answers: `gene_id_match` with
`document_id_match`, `do_not_answer_from_genome` with
`do_not_answer_from_knowledge_store`, and in the text "genome" with "knowledge
store" and "gene" with "document". The tag `<cymatix:no_match .../>` is the same in
both formats.

```
CYMATIX KNOW/MISS retrieval returns one of two top-level blocks at every
/context call:

  know { found, confidence, gene_id_match, ... }
    -- Retrieval succeeded. The expressed_context bytes ARE grounded;
       you may answer from them. Confidence is calibrated; act with
       the certainty it suggests.

  miss { reason, escalate_to, do_not_answer_from_genome:true, ... }
    -- Retrieval did NOT find it. The expressed_context bytes may
       contain a <cymatix:no_match reason="..." do_not_answer="true"/>
       tag. When you see this tag OR such a `miss` block:

       1. DO NOT answer from the genome content.
       2. DO NOT fall back to your training prior to fabricate an
          answer. Doing so will be scored as a hard failure in the
          offline eval.
       3. Emit a tool call from `escalate_to`:
            - "grep"      run a code search on the local working tree
            - "rag"       call the project RAG retriever
            - "web"       fetch from the open web
            - "ask_human" surface the question to the operator
       4. Pick the FIRST tool in the list. Cymatix orders them by
          expected information-yield for the query shape.

  miss { reason, do_not_answer_from_genome:false, ... }
    -- Documents matched, but nothing could rate the match (sparse) or
       check its source (unverified). You MAY answer what the
       expressed_context states, and nothing beyond it. If it does not
       state the answer, say so or use a tool from `escalate_to`.
       Rule 2 above still holds.

`miss.reason` tells you WHY the genome failed:
  abstain          -- genome is healthy, query just doesn't touch any gene
  denatured        -- genome shape is bad (corrupt or empty)
  sparse           -- top hit was below the confidence floor, or this
                      store has no calibration to rate it with
  no_promoter_match -- no candidate genes returned at all
  unverified       -- the source file of the top hit is gone


CYMATIX REFRESH branch — Stage 7 contract.

If `recommendation` is "refresh" (NOT "escalate"):
  The genome found a candidate but the underlying source is stale,
  archived, or superseded.

  1. DO NOT answer from the genome content (still binding).
  2. Read each path in `refresh_targets` from disk, OR fetch each URL.
       - "stale":      file mtime moved past last verification — re-read.
       - "cold":       archived match — re-read to re-warm hot tier.
       - "superseded": a newer source replaces the queried one.
  3. After fetching, re-call /context with the same query.
  4. The next response will reflect the refreshed state.

"refresh" means "the answer is here, just out of date — fetch and retry."
"escalate" means "the answer is NOT here — go ask elsewhere."
These are distinct branches. Do not conflate them.

Soft-stale on a `know` block (`know.soft_stale=true`,
`recommendation="refresh"`) is the one place a `know` block requests
a refresh. Top-1 is fresh enough to act on; supporting context is
stale. You may answer from the genome AND should plan a refresh.
```
