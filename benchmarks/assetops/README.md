# AssetOpsBench as a multi-shard retrieval bed

A small, reproducible bed for sharded Context: the same documents built as
one store and as three shards (`telemetry`, `maintenance`, `catalog`), scored
with `benchmarks/bench_shard_recall.py` over `/fingerprint`.

## What this is and is not

IBM AssetOpsBench scores whole agent runs with an LLM judge (141 scenarios),
and has no gold document per question. Those scores are not retrieval
receipts. This bed reuses only the **data**: sensor series, work orders,
failure modes, failure codes and the asset catalog. `build_bed.py` writes one
document per entity and its own questions with the gold document's path.

- Raw readings never become one document each. Each asset-day is one
  summary document (min / max / mean / last per sensor).
- Telemetry questions are capped per asset (`--telemetry-questions`,
  default 25), so a long series doesn't swamp the set.
- Questions that need computation over a series (trends, anomalies,
  forecasts) are out of scope for retrieval and are not generated.

## Data

`--src` is the AssetOpsBench `src/couchdb/scenarios_data` folder, read
through `<scenario>/manifest.json`. The GitHub repository ships a small
sample there (2 work orders, about 13K readings across 4 assets). The full
dataset (about 2.3M readings, about 4.2K work orders) is on Hugging Face as
`ibm-research/AssetOpsBench` and must be laid out the same way.

Sample bed at AssetOpsBench `46daee8` (fork `mbachaud/AssetOpsBench`):
2,450 telemetry documents, 14 maintenance, 9 catalog; 82 questions;
corpus sha256 `dc14aedb…97d3`. `bed_manifest.json` records every input hash.

## Run

```bash
benchmarks/assetops/run_bed.sh /path/to/AssetOpsBench/src/couchdb/scenarios_data /tmp/aob
```

Pins the rules tagger and sequential ingest, serves each store on its own
port (11451 single, 11452 sharded), and leaves the receipts in
`/tmp/aob/receipts`: `run_env.txt` (commit, native state, host),
`config_*.json`, `health_*.json`, `recall_*.json`, `table_*.txt` and the bed
manifest.

On `beta` before PR 649 the sharded path abstains on most queries; run the
script on that branch too to compare.
