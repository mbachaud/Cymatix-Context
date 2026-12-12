# Run lex_batch.py with the v0.14 board's erb947k_lean environment (p2/sweep.py BASE_ENV).
param([Parameter(Mandatory)][string]$Queries, [Parameter(Mandatory)][string]$Out, [int]$K = 12)
$wt = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
foreach ($v in @("CYMATIX_ENCODER_URL", "CYMATIX_CONFIG", "CYMATIX_NATIVE", "CYMATIX_TIGHT_PACKET",
                 "CYMATIX_SEMANTIC_ARM", "CYMATIX_USE_SHARDS", "CYMATIX_TAGGER_IMPL")) {
    Remove-Item "Env:$v" -ErrorAction SilentlyContinue
}
$env:PYTHONHASHSEED = "0"
$env:PYTHONUTF8 = "1"
$env:CYMATIX_DISABLE_LEARN = "1"
$env:CYMATIX_DISABLE_HEADROOM = "1"
$env:CYMATIX_NATIVE_SCAN_WORKERS = "4"
$env:CYMATIX_COVER_INDEX_AUTOBUILD = "0"
$env:CYMATIX_TANTIVY = "1"
$env:CYMATIX_GENOME_PATH = "F:\tmp\v014-board-2026-12-09\beds\erb947k_lean\erb_947k_lean_spacy_oct.db"
$env:PYTHONPATH = "F:\tmp\witness-v0132-2026-12-07\native_site;$wt"
& "F:\tmp\venv-v0130-bench\Scripts\python.exe" "$PSScriptRoot\lex_batch.py" `
    --config "F:\tmp\v014-board-2026-12-09\p2\arms\baseline.toml" --queries $Queries --out $Out --k $K
exit $LASTEXITCODE
