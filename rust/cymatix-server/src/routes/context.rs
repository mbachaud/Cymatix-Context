//! Questions to the store.

use std::net::SocketAddr;
use std::sync::Arc;

use axum::extract::{ConnectInfo, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::engine::{self, Answer, Engine, EngineError, OWN_SESSION};
use cymatix_core::pytext::strip;
use cymatix_core::signals::is_true;
use serde_json::Value;

use super::{error, fields_of, noted, seated, Body, Fields};
use crate::caller::{resource_ids, Caller, Note};
use crate::Shared;

type Client = ConnectInfo<SocketAddr>;

pub async fn context(
    State(shared): State<Arc<Shared>>,
    client: Client,
    who: Caller,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let ask = move |engine: &Engine, fields: &Fields, may_dump: bool| {
        let address = client.0.ip().to_string();
        engine.context_from(fields, caller(&address, &headers), may_dump)
    };
    answer(shared, who, body, ask).await
}

pub async fn packet(
    State(shared): State<Arc<Shared>>,
    client: Client,
    who: Caller,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let ask = move |engine: &Engine, fields: &Fields, may_dump: bool| {
        let address = client.0.ip().to_string();
        engine.packet_from(fields, caller(&address, &headers), may_dump)
    };
    answer(shared, who, body, ask).await
}

fn caller<'a>(address: &'a str, headers: &'a HeaderMap) -> engine::Caller<'a> {
    let header = |name: &str| headers.get(name).and_then(|value| value.to_str().ok());
    engine::Caller {
        address,
        traceparent: header("traceparent"),
        agent: header("x-cymatix-agent"),
    }
}

pub async fn refresh_plan(State(shared): State<Arc<Shared>>, who: Caller, body: Body) -> Response {
    let ask = |engine: &Engine, fields: &Fields, _| engine.refresh_plan(fields);
    answer(shared, who, body, ask).await
}

pub async fn fingerprint(State(shared): State<Arc<Shared>>, who: Caller, body: Body) -> Response {
    let ask = |engine: &Engine, fields: &Fields, _| engine.fingerprint(fields);
    answer(shared, who, body, ask).await
}

/// A signed-in caller reaches only its own sessions, also to forget them.
fn as_asked_by(who: &Caller, fields: &mut Fields) {
    if let Some(Value::String(session)) = fields.get_mut("session_id") {
        if !strip(session).is_empty() {
            *session = who.session(strip(session));
        }
    }
    if fields.get("clean").is_some_and(is_true) {
        fields.insert("clean".into(), OWN_SESSION.into());
    }
}

async fn answer(
    shared: Arc<Shared>,
    who: Caller,
    body: Body,
    ask: impl FnOnce(&Engine, &Fields, bool) -> Result<Answer, EngineError> + Send + 'static,
) -> Response {
    let mut fields = match fields_of(body) {
        Ok(fields) => fields,
        Err(refused) => return refused,
    };
    if who.is_signed_in() {
        as_asked_by(&who, &mut fields);
    }
    shared.is_active();
    let seat = shared.seats.questions.clone();
    let is_recorded = shared.protections.plugins().is_some();
    let work = move || ask(&who.engine(&shared), &fields, shared.may_dump);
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
    let note = is_recorded.then(|| Note {
        resource_ids: resource_ids(&answer.body),
        ..Note::default()
    });
    let mut response = noted((status, Json(answer.body)).into_response(), note);
    if let Some(id) = answer.packet_id {
        if let Ok(id) = HeaderValue::from_str(&id) {
            response.headers_mut().insert("x-cymatix-packet-id", id);
        }
    }
    response
}
