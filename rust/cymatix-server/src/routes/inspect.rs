//! Looking into the store: documents, their links, what a query finds, and
//! counts (`server/routes_admin.py`).

use std::sync::Arc;

use axum::extract::{Path, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::engine::Engine;
use cymatix_core::inspect::{resonance, DIRECTIONS, PROFILES};
use cymatix_core::pytext::{lower, strip};
use cymatix_core::recent::KEPT;
use serde_json::json;

use super::params::{Params, RawParams, Refused};
use super::{answer_from, answer_with, error};
use crate::caller::Caller;
use crate::Shared;

type App = State<Arc<Shared>>;
type Answered = Result<Response, Refused>;

const OK: StatusCode = StatusCode::OK;
const BAD: StatusCode = StatusCode::BAD_REQUEST;

/// Either answer, as axum wants it.
fn sent(answer: Answered) -> Response {
    answer.unwrap_or_else(|refused| *refused)
}

pub async fn document(
    State(shared): App,
    who: Caller,
    Path(id): Path<String>,
    params: RawParams,
) -> Response {
    let party = Params::from(params).owned("party_id");
    answer_with(shared, who, "reading a document", move |engine| {
        Ok(match engine.document(&id, party.as_deref())? {
            Some(document) => (OK, document),
            None => {
                let problem = format!("Unknown gene_id: {id}");
                (StatusCode::NOT_FOUND, json!({ "error": problem }))
            }
        })
    })
    .await
}

pub async fn expand(State(shared): App, who: Caller, params: RawParams) -> Response {
    sent(expanded(shared, who, params.into()).await)
}

async fn expanded(shared: Arc<Shared>, who: Caller, params: Params) -> Answered {
    let id = params.required("gene_id")?;
    let k = params.whole("k", 5)?;
    let direction = params.text("direction").unwrap_or("forward").to_string();
    if !DIRECTIONS.contains(&direction.as_str()) {
        let problem = format!(
            "direction must be one of ('forward', 'backward', 'sideways'), got '{direction}'"
        );
        return Ok(error(BAD, &problem));
    }
    let (session, party) = (params.owned("session_id"), params.owned("party_id"));
    let session = session.map(|named| who.session(&named));
    let work = move |engine: &Engine| {
        let (session, party) = (session.as_deref(), party.as_deref());
        Ok((OK, engine.expand(&id, &direction, k, session, party)?))
    };
    Ok(answer_with(shared, who, "following links", work).await)
}

pub async fn preview(State(shared): App, who: Caller, params: RawParams) -> Response {
    sent(previewed(shared, who, params.into()).await)
}

async fn previewed(shared: Arc<Shared>, who: Caller, params: Params) -> Answered {
    let query = params.required("query")?;
    let max_genes = params.whole("max_genes", 12)?;
    let score_floor = params.number("score_floor")?.unwrap_or(0.0);
    let profile = params.text("profile").filter(|p| !p.is_empty());
    let profile = lower(strip(profile.unwrap_or("balanced")));
    if !PROFILES.contains(&profile.as_str()) {
        let body = json!({"error": "Invalid profile", "allowed": PROFILES});
        return Ok((BAD, Json(body)).into_response());
    }
    if score_floor < 0.0 {
        return Ok(error(BAD, "score_floor must be >= 0"));
    }
    if !score_floor.is_finite() {
        return Ok(error(BAD, "score_floor must be a number"));
    }
    let party = params.owned("party_id");
    let work = move |engine: &Engine| {
        let party = party.as_deref();
        let found = engine.preview(&query, &profile, max_genes, score_floor, party)?;
        Ok((OK, found))
    };
    Ok(answer_with(shared, who, "a preview", work).await)
}

pub async fn spectrum(params: RawParams) -> Response {
    let read = |params: Params| -> Answered {
        let query = params.required("query")?;
        let k = params.whole("k", 10)?;
        let bins = params.whole("downsample", 64)?;
        if bins < 1 {
            return Ok(error(BAD, "downsample must be at least 1"));
        }
        let body = json!({
            "query": query,
            "query_sema": null,
            "query_spectrum": resonance(&query, bins as usize),
            "spectrum_bins": bins,
            "spectrum_bins_raw": 256,
            // Kept for old readers: the search behind these is gone.
            "neighbors": [],
            "edges": [],
            "edge_count": 0,
            "k": k,
            "sema_available": false,
        });
        Ok(Json(body).into_response())
    };
    sent(read(params.into()))
}

/// Kept for old readers: the search behind it is gone.
pub async fn neighbors(params: RawParams) -> Response {
    let read = |params: Params| -> Answered {
        let body = json!({
            "query": params.required("query")?,
            "k": params.whole("k", 10)?,
            "count": 0,
            "neighbors": [],
            "note": "SEMA neighbor search was removed (#593)",
        });
        Ok(Json(body).into_response())
    };
    sent(read(params.into()))
}

/// Reads every document, which takes long on a large store.
pub async fn stats(State(shared): App, who: Caller) -> Response {
    if let Some(refused) = who.refuse_limited() {
        return refused;
    }
    let count = |engine: &Engine| Ok((OK, engine.stats()?));
    let seat = shared.seats.stats.clone();
    answer_from(seat, shared, who, "counting", count).await
}

pub async fn health_history(State(shared): App, who: Caller, params: RawParams) -> Response {
    match Params::from(params).whole("limit", 50) {
        Ok(limit) => {
            let read = move |engine: &Engine| Ok((OK, engine.health_history(limit)?));
            answer_with(shared, who, "reading the health log", read).await
        }
        Err(refused) => *refused,
    }
}

pub async fn tokens(State(shared): App, who: Caller) -> Response {
    let refused = who.refuse_limited();
    refused.unwrap_or_else(|| Json(shared.tokens.snapshot()).into_response())
}

/// How long the parts of the last answers took.
pub async fn stages(State(shared): App, who: Caller, params: RawParams) -> Response {
    if let Some(refused) = who.refuse_limited() {
        return refused;
    }
    match Params::from(params).whole("limit", 32) {
        Ok(limit) => {
            let events = shared
                .whole_engine()
                .recent()
                .last(limit.clamp(1, 200) as usize);
            Json(json!({"events": events, "ring_max": KEPT})).into_response()
        }
        Err(refused) => *refused,
    }
}
