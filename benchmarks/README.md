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

## Stores in use: many callers, writes

The beds above are built once and asked by one caller. `benchmarks/live/` asks what
happens while a store is used:

```bash
python benchmarks/live/swarm.py --rust rust/target/release/cymatix --store BED/NAME.db \
    --questions QUESTIONS.json --callers 1,8,32,64 --write-every 10 --out receipt.json
```

- **`swarm.py`** sends the same questions with 1, 8, 32 and 64 callers, first asking only,
  then with a memo written and looked for after every tenth question. It reports the time
  of a request as the caller saw it and as the server counted it, failed requests, how
  soon a written memo was found, and the answers that differ from one caller's. It makes
  its own copies of the bed and starts its own servers.
- **`replay.py`** sends any log of requests (one JSON object per line: `id`, `caller`,
  `path`, `body`) to a running server, in order or with every caller at once, and
  `compare` counts the answers that differ between two runs. Tests of changing documents
  and of several parties are to be written as such logs.
- **`company.py`** is such a log with changing documents: a seeded company that writes,
  rewrites and removes its papers for years, with questions after every month whose
  answers follow from the events (`new`, `changed`, `settled`, `gone`). It counts how often
  the newest version came, how often an old or removed one, and replays the log a second
  time. No model. `--events` reads events of BusinessBench (Software Inc.) in place of its
  own. `python benchmarks/live/company.py run --rust PROGRAM --months 120 --work WORK`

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
