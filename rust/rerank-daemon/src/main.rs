//! Rust ONNX Runtime cross-encoder reranker daemon for cymatix-context.
//!
//! Speaks the exact HTTP JSON contract of ``cymatix_context/encoder_daemon.py``:
//! - ``GET  /health``        -> ``{"status": "ok", "family": "rerank", ...}``
//! - ``GET  /ready``         -> ``{"ready": true, "families": ["rerank"], ...}``
//! - ``POST /encode/rerank`` -> accepts ``{"query": str, "texts": [str, ...]}``
//!                              returns ``{"scores": [f32, ...], "elapsed_ms": f64}``
//!
//! Point ``CYMATIX_ENCODER_URL=http://127.0.0.1:11440`` (or
//! ``[encoder_daemon] url``) at this process; ``backends/rerank_backend.py``
//! and ``backends/encoder_client.py`` use it with zero Python changes.

use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Instant;

use anyhow::{Context, Result};
use axum::extract::State;
use axum::http::StatusCode;
use axum::routing::{get, post};
use axum::{Json, Router};
use clap::Parser;
use ndarray::Array2;
use ort::session::builder::GraphOptimizationLevel;
use ort::session::Session;
use serde::{Deserialize, Serialize};
use tokenizers::{PaddingParams, PaddingStrategy, Tokenizer, TruncationParams};
use tokio::sync::Mutex;

#[derive(Parser, Debug)]
#[command(name = "cymatix-rerank-daemon", about = "Fast Rust ONNX Runtime cross-encoder daemon")]
struct Args {
    /// Path to exported ONNX cross-encoder model (e.g. bge-reranker-v2-m3.onnx or minilm-l6.onnx).
    #[arg(long, env = "CYMATIX_RERANK_ONNX")]
    model: PathBuf,

    /// Path to HuggingFace tokenizer.json matching the ONNX model.
    #[arg(long, env = "CYMATIX_RERANK_TOKENIZER")]
    tokenizer: PathBuf,

    /// Bind host.
    #[arg(long, default_value = "127.0.0.1", env = "CYMATIX_RERANK_HOST")]
    host: String,

    /// Bind port (defaults to the encoder-daemon port 11440, which lanes
    /// reserve for it; 11438 is the launcher UI).
    #[arg(long, default_value_t = 11440, env = "CYMATIX_RERANK_PORT")]
    port: u16,

    /// Max token length per (query, doc) pair. Use 512..2048 for long-context rerankers
    /// (e.g. bge-reranker-v2-m3 / ModernBERT) so long corporate emails aren't truncated.
    #[arg(long, default_value_t = 512, env = "CYMATIX_RERANK_MAX_LENGTH")]
    max_length: usize,

    /// Max batch size per ONNX Runtime forward pass.
    #[arg(long, default_value_t = 32, env = "CYMATIX_RERANK_BATCH_SIZE")]
    batch_size: usize,

    /// CPU intra-op threads (used when CUDA/TensorRT EP is not active).
    #[arg(long, default_value_t = 8, env = "CYMATIX_RERANK_THREADS")]
    intra_threads: usize,

    /// Score each request's pairs in ascending length order so each forward
    /// batch pads less (scores are returned in request order either way).
    #[arg(long, default_value_t = false, env = "CYMATIX_RERANK_LENGTH_SORT")]
    length_sort: bool,
}

struct AppState {
    session: Mutex<Session>,
    tokenizer: Tokenizer,
    model_name: String,
    provider: String,
    max_length: usize,
    batch_size: usize,
    has_token_type_ids: bool,
    length_sort: bool,
}

#[derive(Deserialize)]
struct RerankRequest {
    query: String,
    texts: Vec<String>,
}

#[derive(Serialize)]
struct RerankResponse {
    scores: Vec<f32>,
    elapsed_ms: f64,
    provider: String,
}

#[derive(Serialize)]
struct HealthResponse {
    status: &'static str,
    ready: bool,
    model: String,
    provider: String,
    max_length: usize,
    families: Vec<&'static str>,
}

/// Order in which to score `texts`: by ascending char length (stable) when
/// `sort` is on, else request order. Batches are padded to their longest pair,
/// so grouping similar lengths cuts padded tokens without changing any pair.
fn length_order(texts: &[String], sort: bool) -> Vec<usize> {
    let mut order: Vec<usize> = (0..texts.len()).collect();
    if sort {
        order.sort_by_key(|&i| texts[i].chars().count());
    }
    order
}

/// Write `scores` (one per index in `idx`, same sequence) back to their
/// request positions in `out`.
fn scatter_scores(idx: &[usize], scores: &[f32], out: &mut [f32]) -> std::result::Result<(), String> {
    if idx.len() != scores.len() {
        return Err(format!("scorer returned {} scores for {} pairs", scores.len(), idx.len()));
    }
    for (&i, &s) in idx.iter().zip(scores) {
        out[i] = s;
    }
    Ok(())
}

/// ort's builder errors carry the builder back (`ort::Error<SessionBuilder>`),
/// which is not `Send + Sync`, so they cannot go through `anyhow`'s `?`.
fn ort_err<E: std::fmt::Display>(e: E) -> anyhow::Error {
    anyhow::anyhow!("{e}")
}

fn build_session(args: &Args) -> Result<(Session, String, bool)> {
    // ort 2.0.0-rc.15: sessions are built from an explicit Environment (the
    // session keeps its own handle to it). With `load-dynamic`, `init()` loads
    // onnxruntime from ORT_DYLIB_PATH.
    let env = ort::init().build().map_err(ort_err)?;
    let mut builder = Session::builder(&env)
        .map_err(ort_err)?
        .with_optimization_level(GraphOptimizationLevel::Level3)
        .map_err(ort_err)?
        .with_intra_threads(args.intra_threads)
        .map_err(ort_err)?;

    #[allow(unused_mut)]
    let mut provider = "CPUExecutionProvider".to_string();

    #[cfg(feature = "tensorrt")]
    {
        // On failure ort hands the builder back via `recover()`: stay on CPU.
        builder = match builder.with_execution_providers([
            ort::ep::TensorRT::default().with_fp16(true).build(),
            ort::ep::CUDA::default().build(),
        ]) {
            Ok(b) => {
                provider = "TensorRT-FP16".to_string();
                b
            }
            Err(e) => {
                tracing::warn!("TensorRT/CUDA provider unavailable, using CPU: {e}");
                e.recover()
            }
        };
    }

    #[cfg(all(feature = "cuda", not(feature = "tensorrt")))]
    {
        builder = match builder.with_execution_providers([ort::ep::CUDA::default().build()]) {
            Ok(b) => {
                provider = "CUDAExecutionProvider".to_string();
                b
            }
            Err(e) => {
                tracing::warn!("CUDA provider unavailable, using CPU: {e}");
                e.recover()
            }
        };
    }

    let session = builder
        .commit_from_file(&args.model)
        .with_context(|| format!("failed to load ONNX model: {}", args.model.display()))?;

    let has_token_type_ids = session.inputs().iter().any(|i| i.name() == "token_type_ids");
    Ok((session, provider, has_token_type_ids))
}

fn build_tokenizer(path: &PathBuf, max_length: usize) -> Result<Tokenizer> {
    let mut tok = Tokenizer::from_file(path)
        .map_err(|e| anyhow::anyhow!("failed to load tokenizer {}: {e}", path.display()))?;
    tok.with_truncation(Some(TruncationParams {
        max_length,
        ..Default::default()
    }))
    .map_err(|e| anyhow::anyhow!("truncation config failed: {e}"))?;
    tok.with_padding(Some(PaddingParams {
        strategy: PaddingStrategy::BatchLongest,
        ..Default::default()
    }));
    Ok(tok)
}

async fn health(State(st): State<Arc<AppState>>) -> Json<HealthResponse> {
    Json(HealthResponse {
        status: "ok",
        ready: true,
        model: st.model_name.clone(),
        provider: st.provider.clone(),
        max_length: st.max_length,
        families: vec!["rerank"],
    })
}

async fn encode_rerank(
    State(st): State<Arc<AppState>>,
    Json(req): Json<RerankRequest>,
) -> Result<Json<RerankResponse>, (StatusCode, String)> {
    let t0 = Instant::now();
    if req.texts.is_empty() {
        return Ok(Json(RerankResponse {
            scores: Vec::new(),
            elapsed_ms: 0.0,
            provider: st.provider.clone(),
        }));
    }

    let order = length_order(&req.texts, st.length_sort);
    let mut all_scores: Vec<f32> = vec![0.0; req.texts.len()];
    for idx_chunk in order.chunks(st.batch_size) {
        let pairs: Vec<(String, String)> = idx_chunk
            .iter()
            .map(|&i| (req.query.clone(), req.texts[i].clone()))
            .collect();
        let mut chunk_scores: Vec<f32> = Vec::with_capacity(idx_chunk.len());

        let encodings = st
            .tokenizer
            .encode_batch(pairs, true)
            .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, format!("tokenize error: {e}")))?;

        let batch = encodings.len();
        let seq_len = encodings.iter().map(|e| e.get_ids().len()).max().unwrap_or(1);

        let mut input_ids = vec![0i64; batch * seq_len];
        let mut attn_mask = vec![0i64; batch * seq_len];
        let mut type_ids = vec![0i64; batch * seq_len];

        for (b, enc) in encodings.iter().enumerate() {
            let row = b * seq_len;
            for (s, &id) in enc.get_ids().iter().enumerate() {
                input_ids[row + s] = id as i64;
            }
            for (s, &m) in enc.get_attention_mask().iter().enumerate() {
                attn_mask[row + s] = m as i64;
            }
            for (s, &t) in enc.get_type_ids().iter().enumerate() {
                type_ids[row + s] = t as i64;
            }
        }

        let ids_arr = Array2::from_shape_vec((batch, seq_len), input_ids)
            .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;
        let mask_arr = Array2::from_shape_vec((batch, seq_len), attn_mask)
            .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;

        let mut sess = st.session.lock().await;
        let ids_val = ort::value::TensorRef::from_array_view(&ids_arr)
            .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;
        let mask_val = ort::value::TensorRef::from_array_view(&mask_arr)
            .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;
        let outputs = if st.has_token_type_ids {
            let type_arr = Array2::from_shape_vec((batch, seq_len), type_ids)
                .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;
            let type_val = ort::value::TensorRef::from_array_view(&type_arr)
                .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;
            sess.run(ort::inputs![
                "input_ids" => ids_val,
                "attention_mask" => mask_val,
                "token_type_ids" => type_val
            ])
        } else {
            sess.run(ort::inputs![
                "input_ids" => ids_val,
                "attention_mask" => mask_val
            ])
        }
        .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, format!("ort run error: {e}")))?;

        // FP16-exported models (e.g. optimum O4) emit f16 logits; widen them.
        if let Ok((shape, data)) = outputs[0].try_extract_tensor::<f32>() {
            if shape.len() == 2 && shape[1] >= 1 {
                let cols = shape[1] as usize;
                let rows = shape[0] as usize;
                for b in 0..rows {
                    chunk_scores.push(data[b * cols + (cols - 1)]);
                }
            } else {
                chunk_scores.extend_from_slice(data);
            }
        } else {
            let (shape, data) = outputs[0]
                .try_extract_tensor::<half::f16>()
                .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, format!("extract logits (f32/f16): {e}")))?;
            if shape.len() == 2 && shape[1] >= 1 {
                let cols = shape[1] as usize;
                let rows = shape[0] as usize;
                for b in 0..rows {
                    chunk_scores.push(data[b * cols + (cols - 1)].to_f32());
                }
            } else {
                chunk_scores.extend(data.iter().map(|v| v.to_f32()));
            }
        }
        scatter_scores(idx_chunk, &chunk_scores, &mut all_scores)
            .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e))?;
    }

    Ok(Json(RerankResponse {
        scores: all_scores,
        elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
        provider: st.provider.clone(),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn length_order_sorts_indices_by_char_length_stably() {
        let texts: Vec<String> = ["ccc", "a", "bb", "x", "dddd"].iter().map(|s| s.to_string()).collect();
        assert_eq!(length_order(&texts, true), vec![1, 3, 2, 0, 4]);
    }

    #[test]
    fn length_order_off_is_identity() {
        let texts: Vec<String> = ["ccc", "a", "bb"].iter().map(|s| s.to_string()).collect();
        assert_eq!(length_order(&texts, false), vec![0, 1, 2]);
    }

    #[test]
    fn scatter_scores_restores_request_order() {
        let order = vec![1usize, 3, 2, 0];
        let mut out = vec![f32::NAN; 4];
        // scores arrive in `order` sequence, split across two chunks
        scatter_scores(&order[..2], &[10.0, 30.0], &mut out).unwrap();
        scatter_scores(&order[2..], &[20.0, 0.0], &mut out).unwrap();
        assert_eq!(out, vec![0.0, 10.0, 20.0, 30.0]);
    }

    #[test]
    fn scatter_scores_rejects_count_mismatch() {
        let mut out = vec![0.0f32; 2];
        assert!(scatter_scores(&[0, 1], &[1.0], &mut out).is_err());
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt::init();
    let args = Args::parse();

    let (session, provider, has_token_type_ids) = build_session(&args)?;
    let tokenizer = build_tokenizer(&args.tokenizer, args.max_length)?;
    let model_name = args
        .model
        .file_name()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| "unknown.onnx".to_string());

    tracing::info!(
        "Loaded {} on {} (max_length={}, batch_size={}, token_type_ids={}, length_sort={})",
        model_name,
        provider,
        args.max_length,
        args.batch_size,
        has_token_type_ids,
        args.length_sort
    );

    let state = Arc::new(AppState {
        session: Mutex::new(session),
        tokenizer,
        model_name,
        provider,
        max_length: args.max_length,
        batch_size: args.batch_size,
        has_token_type_ids,
        length_sort: args.length_sort,
    });

    let app = Router::new()
        .route("/health", get(health))
        .route("/ready", get(health))
        .route("/encode/rerank", post(encode_rerank))
        .with_state(state);

    let addr: SocketAddr = format!("{}:{}", args.host, args.port).parse()?;
    let listener = tokio::net::TcpListener::bind(addr).await?;
    tracing::info!("cymatix-rerank-daemon listening on http://{}", addr);
    axum::serve(listener, app).await?;
    Ok(())
}
