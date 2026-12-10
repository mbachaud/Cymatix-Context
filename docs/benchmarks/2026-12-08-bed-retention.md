# Bed retention list (2026-12-08)

Point-in-time inventory of benchmark bed databases on this host and what to do with each.
Each removal waits for the owner's go-ahead.

**Done 2026-12-08 (owner approved the copy tier).** Deleted the database, `-wal`/`-shm`, Tantivy sidecar and sidecar build json of:
- the two extra blob-bed copies (`F:\tmp\erb_blob_v09x.db` and the `grain_erb_ref_c4000` copy);
- `enronqa_padded_bed`;
- the four old `enronqa_bed*` builds;
- `muloc_bed`, `swebench_bed`, `coderag_docs_bed` and `financebench_bed`.

The `ap1-erb-agentic-20260911-02` bed was also deleted after a full SHA-256 matched the `-01` copy (`8f174dcb…f29443a`).
Together these freed 91.0 GB on F:. Manifests, logs and receipt json in those folders were kept.
The board10 blob bed (`F:\tmp\board10-v0130-2026-12-02\erb947k\erb_blob_v09x.db`) is the remaining copy.
The experiment folders below are not removed yet: the private receipts archive holds only `v0133-board-2026-12-08` and `witness-v0132-2026-12-07`, so their receipts must be archived first.

**Method.** A scan of `F:\tmp`, `F:\Projects`, `E:\`, `H:\` and `D:\` for `*.db` files over 200 MB found 354 files totalling 917 GB.
About 211 GB of that is redundant copies with the same file name and size.
Copies were compared with a sampled hash (size plus SHA-256 of 16 evenly spaced 4 MiB slices; `sample_hash.py` in the sweep folder).
Opening a bed writes to it (WAL checkpoints, cover indexes, sidecar bookkeeping), so copies of one corpus rarely stay byte-identical.
"Copy" below means the same corpus lineage, superseded by the kept bed. It does not mean byte-equal, except where noted.
Run a full hash before deleting a file on the strength of a byte-identity claim.

**Rule going forward.** The default confirmation bed for ERB 947k is the **lean** bed (12.6 GB, owner rule 2026-12-05).
The 24 GB v0.9.x blob bed is served only on request, so one archived copy is enough.

## Keep on F: (live beds)

| Bed | GB | Why |
|---|---:|---|
| `F:\tmp\tagger-rules-erb-2026-12-02\lean\spacy\erb_947k_lean_spacy_oct.db` | 12.6 | Default ERB 947k witness (lean, spaCy, Oct build) |
| `F:\tmp\board10-v0130-2026-12-02\{locomo,coderag_solutions,cosqa,coderag_docs,financebench,enronqa_v2,swebench,muloc,enronqa_padded}` | 14.3 | The 10-bed release board and the 2026-12-08 baseline sweep beds |
| `F:\tmp\extbench-2026-12-04\beds\*` | 12.5 | External BRIGHT/CoIR beds from 12-04, still in use |

## Archive to H: once, then remove from F:

| Bed | GB | Why |
|---|---:|---|
| `F:\tmp\board10-v0130-2026-12-02\erb947k\erb_blob_v09x.db` | 23.4 | The v0.9.x 24 GB blob bed, cited by 16 docs. Keep this one archived copy (the newest, with sidecars); the lean bed replaces it for routine runs |
| `F:\tmp\grain_erb_full_c580_2026-10-16\erb_full_c580_lean.db` | 34.6 | Grain study bed (c580 chunking), last opened 12-03, cited by no docs |
| `F:\tmp\grain_erb_full_c4000_2026-10-18\erb_full_c4000_lean.db` | 12.3 | Grain study bed (c4000), cited by 2 docs |
| `F:\tmp\tagger-rules-erb-2026-12-02\rules\erb_947k.db` and `...\lean\rules\erb_947k_lean_rules.db` | 36.0 | Rules-tagger ERB beds. These are the only 947k beds built with the 0.13.2 default tagger; keep them archived for the rules-default receipt still owed |
| `F:\tmp\erb_scale\erb_250k_v09x.db`, `erb_100k_v09x.db` | 21.8 | Scale-curve beds from v0.9.x |
| `F:\tmp\beir_*_bed` (touche2020 10.8, quora 5.3, trec_covid 3.8, cqadupstack x9, fiqa, scidocs) | ~29 | BEIR beds from 10-08, not on the current board. Rebuildable from public data, but slowly |

## Remove from F: (superseded copies and finished scratch)

| Path | GB | Superseded by or reason |
|---|---:|---|
| `F:\tmp\erb_blob_v09x.db` (10-05) | 23.0 | **Deleted 12-08.** Older copy of the blob bed archived above |
| `F:\tmp\grain_erb_ref_c4000_2026-10-16\erb_blob_v09x.db` | 23.0 | **Deleted 12-08.** Another copy of the same blob bed |
| `benchmarks\dogfood\known_evidence\receipts\ap1-erb-agentic-20260911-02\bed\genome.db` (main checkout) | 22.9 | **Deleted 12-08** after a full SHA-256 match. Byte-identical by sample hash to the `-01` copy |
| `benchmarks\dogfood\known_evidence\receipts\ap1-erb-agentic-20260911-01\bed\genome.db` (main checkout) | 22.9 | Blob-bed copy inside the repo tree (gitignored). Remove once the AP1 receipts are confirmed in the receipts archive |
| `F:\tmp\ingest-workers-v0130-2026-12-02\` (deep lean copy 11.8 + w6/w8/w12 slices) | 15.2 | Ingest-concurrency experiment, finished 12-02 |
| `F:\tmp\grain_erb_slice_lean_2026-10-16\`, `F:\tmp\grain_erb_slice_ref_2026-10-15\` | 14.7 | Grain slice beds; the full-size grain beds are archived above |
| `F:\tmp\split-writer-2026-12-02\` | 10.3 | Split-writer experiment scratch |
| `F:\tmp\enronqa_padded_bed\` | 8.9 | **Deleted 12-08.** Older build of the board10 `enronqa_padded` |
| `F:\tmp\grain_multicorpus_2026-10-20\`, `F:\tmp\harmonic_ab_2026-10-21\` | 9.3 | Grain and harmonic A/B scratch |
| `F:\tmp\enronqa_bed`, `enronqa_bed_v2`, `enronqa_bed_v2c`, `enronqa_bed_v3` | 4.4 | **Deleted 12-08.** Older enronqa builds; board10 `enronqa_v2` is current |
| `F:\tmp\muloc_bed`, `swebench_bed`, `coderag_docs_bed`, `financebench_bed` | 4.1 | **Deleted 12-08.** Older builds of board10 beds |
| `F:\tmp\tagger-rules-2026-12-02\*` (small rules/spaCy pairs) | 4.1 | Tagger A/B pairs, receipted 12-02 |
| `F:\tmp\xenc-cascade-pipeline-erb-lean-2026-12-06\decomp\src_text.db` | 4.8 | Decomposition scratch text |
| `F:\tmp\lean_sweep_2026-10-17\` | ~0.5 | Lean sweep scratch |

**Freed on F: if all of this goes:** about 325 GB, of which 91 GB was freed on 12-08. The archive moves account for about 157 GB, which lands on H:, and the removals for about 168 GB.
Before removing any experiment folder, confirm that its receipts are in the private receipts archive (`untracked/tmp-runs/<run>/`).

## H: archive duplicates

`H:\archives\space-pass-2026-09-24\...\migration-gates-20260909-data` holds five 22.9 GB ERB `genome.db` copies (baseline, tier, wire, wire-interrupted, erb-answers).
It also holds three 8.9 GB enronqa_padded copies, four 6.0 GB ERB-100k copies and six 1.1 GB enronqa_v2 copies.
These are migration-gate arms built from one source. Keeping one per corpus frees about 140 GB on H:.
`H:\archives\bench\matrix\xl.db` and `H:\archives\bench\sike_beds\xl.db` are another pair.
Do not touch `.ollama\models`: it is a junction to F:.
