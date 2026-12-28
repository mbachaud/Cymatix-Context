//! What this server is, and whether it works.

use std::sync::Arc;

use axum::extract::State;
use axum::http::{header, HeaderMap, HeaderValue};
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::engine::Access;
use serde_json::{json, Value};

use super::seated;
use crate::caller::Caller;
use crate::Shared;

/// How many documents the store holds; `None` when it cannot be read.
async fn corpus_size(shared: Arc<Shared>) -> Option<i64> {
    let seat = shared.seats.health.clone();
    let count = move || shared.whole_engine().store().reader()?.corpus_size();
    match seated(&seat, count).await {
        Ok(Ok(count)) => Some(count),
        Ok(Err(e)) => {
            log::warn!("could not count the documents: {e}");
            None
        }
        Err(e) => {
            log::warn!("counting the documents crashed: {e}");
            None
        }
    }
}

pub async fn health(State(shared): State<Arc<Shared>>, who: Caller) -> Response {
    if shared.protections.needs_sign_in() && !who.is_signed_in() {
        return Json(json!({ "status": "ok" })).into_response();
    }
    let genes = corpus_size(shared.clone()).await;
    let shown = match who.is_limited() {
        true => Value::Null,
        false => genes.unwrap_or(0).into(),
    };
    let (status, message) = match genes {
        Some(_) => ("ok", "Cymatix answered readiness checks."),
        None => (
            "degraded",
            "Genome stats failed; inspect the local knowledge store.",
        ),
    };
    let body = json!({
        "status": status,
        "message": message,
        "ribosome": "disabled",
        "genes": shown,
        "engine": engine(),
    });
    Json(body).into_response()
}

fn engine() -> Value {
    json!({
        "name": "cymatix",
        "version": env!("CARGO_PKG_VERSION"),
        "commit": option_env!("CYMATIX_BUILD_COMMIT"),
    })
}

/// What this process runs with, for the receipt of a measurement.
pub async fn config_dump(
    State(shared): State<Arc<Shared>>,
    who: Caller,
    headers: HeaderMap,
) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    let engine_now = shared.whole_engine();
    let config = engine_now.config();
    let path = engine_now.store().path();
    let mut body = json!({
        "engine": engine(),
        "genome": {
            "path": path.to_string_lossy(),
            "total_genes": corpus_size(shared.clone()).await,
            "bytes": std::fs::metadata(path).map(|m| m.len()).ok(),
            "read_only": engine_now.access() != Access::ReadWrite,
        },
        "config": config.shown(),
        "config_source": config.source,
        // `[trace]` with the CYMATIX_TRACE_* variables this process has.
        "trace": {
            "recording": engine_now.tracer().is_enabled(),
            "level": engine_now.tracer().level(),
        },
        "test_settings": {"test_now": shared.frozen_at, "math": "loops"},
    });
    if config.know.judges_itself() {
        // `null` until there were enough questions.
        body["know_calibration"] = json!(config.know.own.get().map(|made| made.as_json()));
    }
    Json(body).into_response()
}

pub(crate) fn has_admin_token(shared: &Shared) -> bool {
    let engine = shared.whole_engine();
    !engine.config().server.admin_token.is_empty()
}

/// Whether a request brings the admin token. Without one in the settings,
/// everybody does.
pub(crate) fn knows_admin_token(shared: &Shared, headers: &HeaderMap) -> bool {
    let engine = shared.whole_engine();
    let token = &engine.config().server.admin_token;
    let given = headers.get(header::AUTHORIZATION);
    let given = given.map(HeaderValue::as_bytes).unwrap_or_default();
    let wanted = format!("Bearer {token}");
    token.is_empty() || same_bytes(given, wanted.as_bytes())
}

/// Takes the same time wherever the two differ, so a token cannot be guessed
/// one character at a time.
pub(crate) fn same_bytes(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0, |all, (x, y)| all | (x ^ y)) == 0
}
