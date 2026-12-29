# Beds built with `cymatix ingest`

Beds used to be built by `scripts/build_fixture_matrix.py`, which called the
Python engine. It is in `archive/` now. `scripts/build_bed.py` builds them with
`cymatix ingest`, as any user would.

Python's and Rust's `cymatix ingest` write the same rows (nine folders, 292,882
documents, `BASELINES.md` row `2026-12-24-rust-ingest`). The old builder did
something else than either of them. To see what, one small corpus was built both
ways on 2026-12-26: 61 files of this repository (Markdown and Python, 0.5 MB),
the builder at `beta` with the rules tagger, one after the other, against `cymatix
ingest --recursive` with the shipped settings.

| | Old builder | `cymatix ingest` | Why |
|---|---:|---:|---|
| Files | 60 | 61 | One is empty; ingest counts it. Neither stores anything of it |
| Documents | 171 | 213 | |
| of these, one for each file as a whole | 0 | 44 | The builder stored only the parts of a file, ingest also a document for every file with several parts |
| Same id and text in both | 109 | 109 | |
| Links from a part to its file | 0 | 153 | Same reason |

Among the 109 documents that both have:

- **Text and names are the same;** no row of `entity_graph` differs.
- **48 have other topics.** The builder did not give the tagger the words of
  `[synonyms]`; ingest does.
- **Code is cut otherwise.** All 62 documents that only the builder has are parts
  of Python files. It did not tell the chunker the language, so code was cut by
  size and not by functions and classes.
- **Ingest notes more:** kind of source, authority, how fast it ages, which part of
  the file it is, and the path. The builder left these empty.
- 17 links by shared names are only in the old one, 15 only in the new one, as a
  consequence of the other parts.

So **a bed from the old builder and one from `build_bed.py` do not compare**, also
where the corpus is the same. Compare runs on one bed. The published beds are
still read as they are and stay the ones the release board uses.

On ERB (500,000 files) both ways were asked the same 470 questions before: 362
right documents on the builder's bed with spaCy tags, 359 on the ingested one
(+4/-7, p = 0.55; same row of `BASELINES.md`).
