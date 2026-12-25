//! The folder sync (`server/routes_sync.py`), and hiding what came from one
//! source.

use std::sync::Arc;

use axum::extract::State;
use axum::http::{HeaderMap, StatusCode};
use axum::response::Response;
use cymatix_core::signals::is_true;
use serde_json::{json, Value};

use super::{answer_from, answer_with, error, fields_of, json_of, Body};
use crate::caller::Caller;
use crate::Shared;

type App = State<Arc<Shared>>;

pub async fn status(State(shared): App, who: Caller) -> Response {
    if let Some(refused) = who.refuse_limited() {
        return refused;
    }
    answer_with(shared, who, "the state of the folder sync", |engine| {
        let status = engine.sync_status()?;
        let off = json!({"enabled": false});
        Ok((StatusCode::OK, status.map_or(off, |status| json!(status))))
    })
    .await
}

/// Runs a pass now and answers with its report.
pub async fn rescan(State(shared): App, who: Caller, headers: HeaderMap, body: Body) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    // Without a body, or with one that is no JSON, it is a plain pass.
    let allow = match json_of(body) {
        Ok(Value::Object(fields)) => fields.get("allow_mass_delete").is_some_and(is_true),
        _ => false,
    };
    // It can take minutes, which no question should wait for.
    let seat = shared.seats.ingests.clone();
    answer_from(seat, shared, who, "a folder sync", move |engine| {
        let report = engine.sync_folders(allow)?;
        let off = json!({"enabled": false});
        Ok((StatusCode::OK, report.map_or(off, |report| json!(report))))
    })
    .await
}

pub async fn hide_source(
    State(shared): App,
    who: Caller,
    headers: HeaderMap,
    body: Body,
) -> Response {
    if let Some(refused) = who.refuse_stranger(&shared, &headers) {
        return refused;
    }
    let fields = match fields_of(body) {
        Ok(fields) => fields,
        Err(refused) => return refused,
    };
    let source = match fields.get("source_id") {
        Some(Value::String(source)) if !source.is_empty() => source.clone(),
        _ => return error(StatusCode::BAD_REQUEST, "source_id required"),
    };
    answer_with(shared, who, "hiding a source", move |engine| {
        let hidden = engine.hide_source(source.clone())?;
        let body = json!({"source_id": source, "tombstoned": hidden.len(), "gene_ids": hidden});
        Ok((StatusCode::OK, body))
    })
    .await
}
