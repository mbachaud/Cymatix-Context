# A company whose papers change: first numbers (2027-01-01)

All beds are frozen. `benchmarks/live/company.py` makes a store that lives: a seeded
software company hires, lets people go, changes salaries and teams, signs, amends and
closes contracts, releases products, changes prices, takes loans and writes a statement
every month. Each event writes a paper, rewrites one or removes one, and after every month
questions are asked whose answers follow from the events. No model is in it, and a seed
gives the same log everywhere.

The events have the form of BusinessBench (the mod for the game Software Inc.), so a file
of events from a played game can take the place of the generator (`--events`). That has a
test with hand-written events; no file from a real game has been read yet. The game tells
nothing about a changed salary, an amended contract, a changed price or a changed team;
only the generator has these.

## Run

Ten company years, seed 1, v0.16.0 (release build of 2026-12-29), Linux container, shipped settings with `learn_from_questions = false`,
`/context` with `ignore_delivered`. Store at the end: 369 papers.

```bash
python benchmarks/live/company.py run --rust rust/target/release/cymatix --months 120 --work WORK
python benchmarks/live/company.py run --rust rust/target/release/cymatix --months 120 --revise append --work WORK2
```

| | rewritten = old deleted, new stored (`replace`) | rewritten = new stored only (`append`) |
|---|---|---|
| Requests, failed | 1,719, 0 | 1,513, 0 |
| Writes, deletes | 587, 218 | 587, 12 |
| `new` paper: newest version delivered | 240 of 240 | 240 of 240 |
| `changed` paper: newest version delivered | 232 of 232 | 230 of 232 |
| `changed` paper: an old version delivered too | **0 of 232** | **232 of 232** |
| `changed` paper: newest ahead of every old version | — | **13 of 230** |
| `settled` paper (six months unchanged): delivered | 225 of 228 | 225 of 228 |
| `gone` paper: something of it delivered | 0 of 214 | 0 of 214 |
| `gone` paper: nothing delivered at all | 0 of 214 | 0 of 214 |
| Server time of a question, median, year 1 to year 10 | 2.5 to 4.1 ms | 2.9 to 4.8 ms |
| Same log on a second empty store: answers that differ | 0 of 914 | 0 of 914 |

## What it says

- **Deleting by `source_id` works.** With `replace` no old version and no removed paper
  ever came back, at once after the delete.
- **The store does not know that a text replaces another.** A second `/ingest` with the
  same `source_id` leaves both versions findable. Every question about a rewritten paper
  then got an old version as well, and the old one stood ahead of the newest in 217 of 230
  answers. Nothing in the answer says which is current. An agent that only sends what it
  has gets old salaries, prices and deadlines beside the new ones.
- **A question about a removed paper still gets twelve papers**, those of look-alikes (a
  colleague with the same family name). `/context/packet` said `miss` with reason `sparse`
  for the one looked at; this was not counted over all.
- **Every answer carried the hint "The source of the best match is gone"**, because the
  `source_id` of a paper sent through `/ingest` is taken for a file, and there is none.
- **Growth and repeats are fine at this size**: no failed request, the same answers twice,
  and the time of a question grows from 2.5 to 4.1 ms.

## With `"supersede": true` (PR 748)

The same ten years on a build with the `supersede` field of `/ingest`, where a rewritten
paper is sent with the field and a removed one is hidden with `/admin/genes/tombstone`
(`--revise supersede`): no old version came back (0 of 232), the newest came in 232 of 232,
no removed paper came back (0 of 214), no request failed, and the second replay gave the
same answers (0 of 914 differ). The store keeps the 218 old versions, hidden, and 206 papers
name the version they replace. `replace` and `append` give the same numbers on that build as
on v0.16.0.

## Limits

- The search itself is easy here: 697 of 700 questions with an answer got the right paper.
  The questions use the words of the papers, and 369 papers are few. The three misses are
  loans that differ only by their number. So this stream measures what happens to changed
  and removed texts, not how well the search finds.
- One seed, one machine, callers in turn. Nothing was run on Gandalf.
- Templates write the papers. A model could reword papers and questions once, saved with
  the log; that was not done.
- Parties: every paper has a department as caller, but all ask one shared store.
