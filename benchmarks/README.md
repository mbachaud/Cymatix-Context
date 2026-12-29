# Benchmarks

What measures whether Cymatix finds the right documents, how much text it gives
and how fast. Start with [`docs/benchmarks/INDEX.md`](../docs/benchmarks/INDEX.md):
it lists the corpora, how to build a bed and which script answers which question.
Everything here asks a running server (`cymatix serve`) over HTTP or reads
receipts; nothing needs a Python package of Cymatix.

## A retrieval run from start to end

```bash
cargo build --release --locked --manifest-path rust/Cargo.toml -p cymatix
python scripts/build_bed.py --program rust/target/release/cymatix --corpus CORPUS --out BED/NAME.db
CYMATIX_STAGE_DUMP=1 rust/target/release/cymatix serve --store BED/NAME.db --port 11500
python scripts/parity/board.py run --url http://127.0.0.1:11500 --bed NAME \
    --questions QUESTIONS.json --gold GOLD.json --out RUN/NAME.jsonl
```

`scripts/build_*_corpus.py` make the folders and questions of the public
benchmarks, and `scripts/resolve_*_needles.py` turn right files into right
document ids of a bed.

## Supporting pieces

- **`scripts/parity/`** — compares the Rust program in `rust/` with what
  the Python engine did, which is recorded (`tests/parity/ANSWER_KEY.md`).
  `goldens.py` and the `*_check.py` scripts use the small stores in
  `tests/parity/`; `board.py` asks a running server the release questions
  and compares two such runs, or one with the recorded answers, delivered
  text included.

## The "needle" concept

A **needle** is a single fact-lookup query plus two match lists:

- `gold_source` — case-insensitive path substrings. A needle is
  `gold_delivered` when **any** entry matches a delivered citation
  source. Retrieval is scored on whether a gold doc was delivered, not
  on the answer text.
- `accept` — answer substrings used to score the agent's answer
  independently of retrieval.

Needles carry multiple valid `gold_source` entries because a fact often
lives in several legitimately-correct files. The curation rationale, the
per-needle table, and the rules for adding a needle are in
[`docs/benchmarks/MULTI_VALID_GOLD.md`](../docs/benchmarks/MULTI_VALID_GOLD.md).

## Other benches

The directory also holds many single-purpose benches — compression
ratio, cache hit-rate, latency, RAG-vs-Cymatix token comparison,
multi-needle recall, and others. They are mostly self-documenting via
their module docstrings; read the top of any `bench_*.py` for its
purpose and usage. Background and methodology notes live in
[`docs/benchmarks/`](../docs/benchmarks/).
