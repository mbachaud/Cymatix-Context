# The answer key

What the Python engine answered and wrote, recorded on 2026-12-25 and 26 before it was deleted. The Rust program is compared
with this. Nothing here needs `cymatix_context`.

**The answers come from** `49b6ef7c` (`beta`, v0.15.0 with the fixes of phase 4). Its folders `cymatix_context/`
(git tree `4f1942cf`) and `native/` (`cf5554fa`) are the same as in `f042f601`, which gave the answers to the 13,095
questions.

**The tag `tombstone/python-engine`** is on `84668113`, two merges later: the last commit of `beta` that has both the
extension Python was measured with and the commands that recorded this. The engine is the same there. In
`cymatix_context/` only two lines differ: they find a running server also under the program's new name `cymatix`.

## In this repository

`python scripts/parity/NAME.py check --rust BINARY` compares a program with these files. The commands that recorded them went with
Python; they are at the tag `tombstone/python-engine`. `recorded/tests/` was added after the tag, by the tests
themselves and `scripts/parity/tape.py` as they are at `1fba3de4`.

| Check | Recorded in | What it holds |
|---|---|---|
| `goldens.py` | `goldens-*.jsonl.gz`, `recorded/start/tantivy-*` | 963 answers with all stages; the indexes Python built |
| `write_check.py` | `recorded/write.tar.xz` | Answers and stores after 137 requests, for two stores |
| `trace_check.py` | `recorded/trace.xz` | 94 trace records at two levels |
| `cli_check.py` | `recorded/commands-*` | Output, files and store of 264 command lines |
| `launcher_check.py` | `recorded/launcher-*` | 122 answers and files of the launcher |
| `ingest_check.py` | `recorded/ingest-*` | The store made from a folder of awkward files |

`recorded/start/` has the stores every engine begins with, as Python leaves them after opening them once.

Commands, launcher and ingest depend on the system and are recorded for each. The one for macOS was made on Linux
under the path a Mac uses; the commands and the launcher have one for everything that is not Windows.

A recording is only made if Python does the same twice, under two hash seeds, where the check allows that (writes and
ingest). It is refused if it holds a path or name of the computer it was made on.

**These files are not recorded again** since Python is gone. If an answer changes on purpose, the new answer comes
from the Rust program, and the commit says why.

## The 13,095 questions

The answers, questions and right documents are in the private receipts archive, `untracked/python-answer-key-2026-12-25/`.
`board/KEY.json` has the hashes of the answers, of each store, and of its log and indexes. Its own SHA-256 is
`867a132e68e0915e3a3e53907432a86331170c009ebdaee43f57a139b9d9b532`.

    python scripts/parity/board.py run --url URL --bed NAME --questions FILE --gold FILE --out DIR/NAME.jsonl
    python scripts/parity/board.py compare --recorded KEY_DIR --b DIR --out REPORT.json

The server has to run read-only on the recorded store with `cymatix.toml` of `49b6ef7c` and the environment in
`fixture.ENV`. A store that differs by one byte, a missing store and a missing question are errors. `--beds`
compares some of the stores.

`cymatix-rs` built from `1a25f442` gives all of these answers exactly.

| Store | Questions | Bytes | SHA-256 of the store | SHA-256 of the answers |
|---|---:|---:|---|---|
| `bright_aops` | 111 | 923,181,056 | `d453eb1dba54d67b` | `eed5bebce6a8ad94` |
| `bright_biology` | 103 | 248,434,688 | `132d352a7c17cc0b` | `4ff120e8959df28f` |
| `bright_earth_science` | 116 | 564,097,024 | `efb7e588ed7d5d34` | `3b019b75ed1f64ef` |
| `bright_economics` | 103 | 209,149,952 | `84b2b8e022bf08e5` | `22f5d17eb6ded1ef` |
| `bright_leetcode` | 142 | 3,019,427,840 | `0bf9474420e852c1` | `f04b3eeccd6e9cc4` |
| `bright_pony` | 112 | 30,629,888 | `4863bbaca6c3631d` | `645b8b36cad5f849` |
| `bright_psychology` | 101 | 222,621,696 | `37b7468dace0762a` | `305aee46657183ef` |
| `bright_robotics` | 101 | 210,362,368 | `9ef7f3f7b09a2889` | `51825ed2287f1e61` |
| `bright_stackoverflow` | 117 | 525,209,600 | `15686a40570f6a73` | `1534e398f2f26004` |
| `bright_sustainable_living` | 108 | 248,582,144 | `6c1585b050e22b88` | `2c2d7bda66def7b9` |
| `bright_theoremqa_questions` | 194 | 940,957,696 | `ec8db76d0f36d490` | `7391d292b8f4c13a` |
| `bright_theoremqa_theorems` | 76 | 145,358,848 | `430516884ca688fe` | `cde60ea9fb1933cb` |
| `coderag_docs` | 709 | 748,204,032 | `38379f12170d6e2e` | `b7390ad03ee146f5` |
| `coderag_solutions` | 663 | 27,033,600 | `115b155731e19e69` | `43e82c156ce667ce` |
| `cosqa` | 500 | 112,611,328 | `ee5bdd7acbe7bf96` | `adddc5a64bfba509` |
| `enronqa_padded` | 500 | 9,731,231,744 | `036931eda7253806` | `d502bb1e1916ef90` |
| `enronqa_v2` | 500 | 1,218,965,504 | `ebb5f5da277856c0` | `93ea2c52aeeb62c3` |
| `erb947k_lean` | 470 | 13,573,877,760 | `df6a7191f4844af5` | `bf04792cd91b4751` |
| `financebench` | 150 | 939,814,912 | `ef4ef1ba7b00d611` | `a291f7fd53539cf8` |
| `locomo` | 2,378 | 43,405,312 | `b18de3e3c394ce0d` | `4c618f0371b5ea13` |
| `muloc` | 680 | 1,842,950,144 | `ed326145cd47de22` | `c612e883c3b5d4cc` |
| `multihoprag` | 2,255 | 36,757,504 | `635ad1fa40a2553d` | `200460462bf80941` |
| `musique` | 2,417 | 142,958,592 | `d311832621acf60c` | `39fd8a4c1ebc9f55` |
| `swebench` | 489 | 1,089,056,768 | `1907a26a07f1b047` | `323398d0e54a944e` |
