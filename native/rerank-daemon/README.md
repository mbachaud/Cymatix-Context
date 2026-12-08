# `cymatix-rerank-daemon` (Rust ONNX Runtime CUDA/FP16 Reranker)

Drop-in Rust replacement for the `/encode/rerank` family in `cymatix_context/encoder_daemon.py`.
Speaks the exact same HTTP JSON contract (`/health`, `/ready`, `POST /encode/rerank`) so
`backends/rerank_backend.py` and `backends/encoder_client.py` work with zero Python changes.

## Why Rust + ONNX Runtime (`ort`)

- Python FP32 `encoder_daemon.py` measured `270–313 ms` for 50 pairs on RTX 3080 Ti.
- Batched Rust `ort` + CUDA/TensorRT FP16 eliminates Python GIL, HTTP serialization overhead,
  and sequential per-item loops, targeting **~6–15 ms** (MiniLM) or **~20–40 ms** (long-context
  `BAAI/bge-reranker-v2-m3`, 512–2048 tokens — recommended for ERB corporate emails).

## Build & Run (Windows RTX 3080 Ti)

Uses `ort`'s `load-dynamic` feature so it builds cleanly on **both** `x86_64-pc-windows-gnu` and `x86_64-pc-windows-msvc` without downloading static `ort-sys` binaries. Point `ORT_DYLIB_PATH` at `onnxruntime.dll` (CUDA GPU build from `onnxruntime-gpu` or Microsoft's ONNX Runtime GPU release zip).

```powershell
# 1. Build with CUDA Execution Provider (works on default gnu OR +stable-x86_64-pc-windows-msvc)
cd native\rerank-daemon
cargo build --release --features cuda

# 2. Point ORT_DYLIB_PATH at your onnxruntime.dll (CUDA build for 3080 Ti, or .venv CPU dll for smoke test)
$env:ORT_DYLIB_PATH = "F:\Projects\cymatix-context\.venv\Lib\site-packages\onnxruntime\capi\onnxruntime.dll"

# 3. Export a long-context reranker (recommended: bge-reranker-v2-m3 or ModernBERT) to ONNX
#    using optimum-cli:
#    optimum-cli export onnx --model BAAI/bge-reranker-v2-m3 --task text-classification --fp16 .\models\bge-reranker-v2-m3-onnx

# 4. Start the daemon
.\target\release\cymatix-rerank-daemon.exe `
  --model .\models\bge-reranker-v2-m3-onnx\model.onnx `
  --tokenizer .\models\bge-reranker-v2-m3-onnx\tokenizer.json `
  --max-length 1024 `
  --port 11440

# 5. Point cymatix-context at it (or set [encoder_daemon] url in cymatix.toml),
#    and turn the rerank stage on with [retrieval] rerank_enabled = true
$env:CYMATIX_ENCODER_URL = "http://127.0.0.1:11440"
```

`11440` is the port lanes reserve for the encoder daemon; `11438` is the
launcher UI. Only the cross-encoder rerank seam uses this daemon: it serves
`/encode/rerank` and nothing else. Keep dense, SPLADE and SEMA off while it is
the encoder URL (they are off by default and retired by issue #593): their
calls to it fail and open the breaker that all seams share, which sends rerank
back in-process for the cooldown (`CYMATIX_ENCODER_RETRY_COOLDOWN_S`, 30 s).
`[encoder_daemon] url` itself is not retired.
