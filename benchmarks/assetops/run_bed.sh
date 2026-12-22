#!/usr/bin/env bash
# Build the AssetOpsBench bed as one store and as three shards, serve each,
# and score /fingerprint recall with benchmarks/bench_shard_recall.py.
#
#   benchmarks/assetops/run_bed.sh <scenarios_data dir> <work dir>
#
# Pins: rules tagger, sequential ingest, shipped cymatix.toml. Writes the
# commit, native state and both result files under <work dir>/receipts.
set -euo pipefail
SRC=$(realpath "$1"); WORK=$(realpath -m "$2")
REPO=$(cd "$(dirname "$0")/../.." && pwd)
PY=${PYTHON:-python3}
export CYMATIX_TAGGER_IMPL=rules
mkdir -p "$WORK/receipts"
cd "$REPO"

"$PY" benchmarks/assetops/build_bed.py --src "$SRC" --out "$WORK/bed"
CORPUS="$WORK/bed/corpus"

# One store.
"$PY" scripts/ingest_all.py --db "$WORK/single/genome.db" \
  --sources "$CORPUS=assetops"
# Three shards, one per source kind.
"$PY" scripts/ingest_all.py --sharded --genomes-root "$WORK/sharded" \
  --sources "$CORPUS/telemetry=telemetry" "$CORPUS/maintenance=maintenance" \
            "$CORPUS/catalog=catalog"

{
  echo "commit=$(git rev-parse HEAD)"
  echo "branch=$(git rev-parse --abbrev-ref HEAD)"
  echo "native=$("$PY" -c 'from cymatix_context import native; print(getattr(native, "available", lambda: "?")())' 2>/dev/null || echo unknown)"
  echo "python=$("$PY" -V 2>&1)"
  echo "host=$(uname -srm) cpus=$(nproc)"
  echo "started=$(date -u +%FT%TZ)"
} > "$WORK/receipts/run_env.txt"

serve() {  # name port store [shards]
  local name=$1 port=$2 store=$3 shards=${4:-0}
  CYMATIX_GENOME_PATH="$store" CYMATIX_USE_SHARDS=$shards \
    "$PY" -m uvicorn cymatix_context._asgi:app --host 127.0.0.1 --port "$port" \
    > "$WORK/receipts/server_$name.log" 2>&1 &
  echo $! > "$WORK/server_$name.pid"
  for _ in $(seq 120); do
    curl -sf "http://127.0.0.1:$port/health" > "$WORK/receipts/health_$name.json" && return 0
    sleep 1
  done
  echo "server $name did not come up" >&2; return 1
}
stop() { kill "$(cat "$WORK/server_$1.pid")" 2>/dev/null || true; }

run() {  # name port store shards
  serve "$1" "$2" "$3" "$4"
  curl -sf "http://127.0.0.1:$2/admin/config-dump" > "$WORK/receipts/config_$1.json" || true
  "$PY" benchmarks/bench_shard_recall.py --needles "$WORK/bed/needles.jsonl" \
    --cymatix-url "http://127.0.0.1:$2" --label "assetops_$1" \
    --out "$WORK/receipts/recall_$1.json" | tee "$WORK/receipts/table_$1.txt"
  "$PY" benchmarks/assetops/score_recall_at.py --needles "$WORK/bed/needles.jsonl" \
    --url "http://127.0.0.1:$2" --label "$1" --out "$WORK/receipts/recall_at_$1.json"
  stop "$1"
}

run single 11451 "$WORK/single/genome.db" 0
run sharded 11452 "$WORK/sharded/main.genome.db" 1
cp "$WORK/bed/bed_manifest.json" "$WORK/receipts/"
echo "finished=$(date -u +%FT%TZ)" >> "$WORK/receipts/run_env.txt"
