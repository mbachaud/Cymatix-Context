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

```powershell
# 1. Build with CUDA Execution Provider
cd native\rerank-daemon
cargo build --release --features cuda

# 2. Export a long-context reranker (recommended: bge-reranker-v2-m3 or ModernBERT) to ONNX
#    using optimum-cli:
#    optimum-cli export onnx --model BAAI/bge-reranker-v2-m3 --task text-classification --fp16 .\models\bge-reranker-v2-m3-onnx

# 3. Start the daemon
.\target\release\cymatix-rerank-daemon.exe `
  --model .\models\bge-reranker-v2-m3-onnx\model.onnx `
  --tokenizer .\models\bge-reranker-v2-m3-onnx\tokenizer.json `
  --max-length 1024 `
  --port 11438

# 4. Point cymatix-context at it
$env:CYMATIX_ENCODER_DAEMON_URL = "http://127.0.0.1:11438"
```
