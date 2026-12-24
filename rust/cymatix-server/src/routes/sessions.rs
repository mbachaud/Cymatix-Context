//! Who is working with the store, and what each session was sent
//! (`server/routes_registry.py`).

use std::sync::Arc;

use axum::extract::{Path, State};
use axum::http::StatusCode;
use axum::response::Response;

use super::answer_with;
use super::params::{Params, RawParams};
use crate::Shared;

pub async fn manifest(
    State(shared): State<Arc<Shared>>,
    Path(session): Path<String>,
    params: RawParams,
) -> Response {
    let limit = match Params::from(params).whole("limit", 500) {
        Ok(limit) => limit,
        Err(refused) => return *refused,
    };
    answer_with(shared, "listing what a session was sent", move |engine| {
        Ok::<_, cymatix_core::store::StoreError>((
            StatusCode::OK,
            engine.manifest(&session, limit)?,
        ))
    })
    .await
}
