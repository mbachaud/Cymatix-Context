//! Questions to the store.

use std::net::SocketAddr;
use std::sync::Arc;

use axum::extract::{ConnectInfo, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::engine::{Answer, Caller, Engine, EngineError};

use super::{error, fields_of, seated, Body, Fields};
use crate::Shared;

type Client = ConnectInfo<SocketAddr>;

pub async fn context(
    State(shared): State<Arc<Shared>>,
    client: Client,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let ask = move |engine: &Engine, fields: &Fields, may_dump: bool| {
        let address = client.0.ip().to_string();
        engine.context_from(fields, caller(&address, &headers), may_dump)
    };
    answer(shared, body, ask).await
}

pub async fn packet(
    State(shared): State<Arc<Shared>>,
    client: Client,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let ask = move |engine: &Engine, fields: &Fields, may_dump: bool| {
        let address = client.0.ip().to_string();
        engine.packet_from(fields, caller(&address, &headers), may_dump)
    };
    answer(shared, body, ask).await
}

fn caller<'a>(address: &'a str, headers: &'a HeaderMap) -> Caller<'a> {
    let traceparent = headers.get("traceparent");
    Caller {
        address,
        traceparent: traceparent.and_then(|value| value.to_str().ok()),
    }
}

pub async fn refresh_plan(State(shared): State<Arc<Shared>>, body: Body) -> Response {
    let ask = |engine: &Engine, fields: &Fields, _| engine.refresh_plan(fields);
    answer(shared, body, ask).await
}

pub async fn fingerprint(State(shared): State<Arc<Shared>>, body: Body) -> Response {
    let ask = |engine: &Engine, fields: &Fields, _| engine.fingerprint(fields);
    answer(shared, body, ask).await
}

async fn answer(
    shared: Arc<Shared>,
    body: Body,
    ask: impl FnOnce(&Engine, &Fields, bool) -> Result<Answer, EngineError> + Send + 'static,
) -> Response {
    let fields = match fields_of(body) {
        Ok(fields) => fields,
        Err(refused) => return refused,
    };
    let seat = shared.seats.questions.clone();
    let work = move || ask(&shared.engine(), &fields, shared.may_dump);
    let answer = match seated(&seat, work).await {
        Ok(Ok(answer)) => answer,
        Ok(Err(e @ EngineError::PacketTooSmall)) => {
            return error(StatusCode::INTERNAL_SERVER_ERROR, &e.to_string())
        }
        // The cause may name paths, so it goes to the log only.
        Ok(Err(e)) => {
            log::error!("a question failed: {e}");
            return error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error");
        }
        Err(e) => {
            log::error!("a question crashed: {e}");
            return error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error");
        }
    };
    let status = StatusCode::from_u16(answer.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    let mut response = (status, Json(answer.body)).into_response();
    if let Some(id) = answer.packet_id {
        if let Ok(id) = HeaderValue::from_str(&id) {
            response.headers_mut().insert("x-cymatix-packet-id", id);
        }
    }
    response
}
