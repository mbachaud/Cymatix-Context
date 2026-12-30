# `cymatix-graph-service`

Asks several separate RDF graphs one SPARQL question, and shows each caller only the
triples they may see. An experiment: a library and a small program over sample data.
Cymatix does not use it, it has no server yet, and it is not in any release.

```bash
cd rust/graph-service
cargo run --release -- report          # firms that several programs depend on alone
cargo run --release -- grade 1 2 3     # matching and report against what is true
cargo run --release -- bench 60000     # speed, about 1.9 million triples
cargo test --release
```

## How it works

- **Each graph has a store of its own.** A question names them:
  `SELECT … { SERVICE <urn:graph:bom> { … } SERVICE <urn:graph:awards> { … } }`. Every
  block runs in its own store, and only its rows are joined outside.
- **The graph name of a triple is its marking.** A policy (`src/sample_policy.json`) says
  which attributes a caller needs for a marking and for a whole graph. The markings
  are fixed before a store reads anything, so counts, matches and `NOT EXISTS` only know
  what the caller may see. Whatever no rule allows is hidden, and a triple without a
  marking stops the start.
- **`<urn:graph:links>` says which firms are the same,** by name, town and street, with a
  reason for each pair. It is worked out for each set of markings, from what they show.
- **The report** lists firms that critical parts of two or more programs depend on alone,
  directly or one step further down. Every sentence names its triples.
- **The check** reads an answer before it goes out, whoever wrote it: each sentence has to
  name triples the caller may see, and its names and numbers have to stand in them.

## Results

2026-12-30, 4 cores of a cloud machine, Linux. The data is made up by `src/sample.rs`,
which was written by the same hand as the matching, so real data will be harder.

| What | Result |
|---|---|
| Hidden triples taken out, or exchanged for others | Same answer for 5,760 questions by 96 callers, about half of them with rows; same reports |
| Against one merged store that never held a hidden triple | Same rows in all 2,764 questions that could be compared |
| Network off | All tests pass, and the report is the same, byte for byte |
| Firms matched (20 samples) | 5,104 of 5,105 matches right; 5,104 of 6,352 found (80%) |
| Bottlenecks (20 samples) | 762 of 824 found (92%), none wrong |
| Slowest question at 1.87 million triples | 2.2 s for a join over three graphs |
| Matching at that size, once for each set of markings | 1.9 s for 15,249 records |

If the limit to the markings is taken out of the code, 11 of the 12 tests in
`tests/leaks.rs` fail.

## What it does not do

- `SELECT` and `ASK` only. `FROM`, `SAMPLE`, `GROUP_CONCAT`, `RAND`, `UUID`, `NOW` and
  `BNODE` are refused, since their results have no fixed order or value.
- All rows of a block are fetched before the join, so a wide block is slow. An `OPTIONAL`
  inside an `OPTIONAL` took 10 s for 2,000 firms; written side by side it took 0.03 s.
- How long an answer takes can depend on hidden triples. That is not hidden.
- "Only" in the report means: as far as this caller may see.
- The check finds names and numbers without a source. It does not know if a sentence
  draws the right conclusion from its triples.
- No language model, no server, no link to Cymatix's sign-in, no parts matched across graphs.
