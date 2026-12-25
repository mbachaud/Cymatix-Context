//! What was recorded about earlier packets, and what agents did with them
//! (`server/routes_trace.py`). Records can hold questions and texts, so the
//! admin token is asked for, if there is one.

use std::sync::Arc;

use axum::extract::{Path, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use cymatix_core::trace::{Action, Parent};
use serde_json::{json, Value};

use super::about::refuse_stranger;
use super::params::{Params, RawParams};
use super::{answer_with, error, fields_of, Body, Fields};
use crate::Shared;

type App = State<Arc<Shared>>;

/// A field that is text, `null` or not there.
fn text(fields: &Fields, name: &str) -> Result<Option<String>, Value> {
    match fields.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) => Ok(Some(text.clone())),
        Some(other) => Err(json!({
            "type": "string_type",
            "loc": ["body", name],
            "msg": "Input should be a valid string",
            "input": other,
        })),
    }
}

pub async fn action(State(shared): App, headers: HeaderMap, body: Body) -> Response {
    if let Some(refused) = refuse_stranger(&shared, &headers) {
        return refused;
    }
    let fields = match fields_of(body) {
        Ok(fields) => fields,
        Err(refused) => return refused,
    };
    let missing = || {
        let input = fields.clone();
        json!({"type": "missing", "loc": ["body", "tool_name"], "msg": "Field required", "input": input})
    };
    let read = text(&fields, "session_id").and_then(|session| {
        let tool = text(&fields, "tool_name")?.ok_or_else(missing)?;
        Ok((session, tool, text(&fields, "packet_id")?))
    });
    let (session, tool, packet_id) = match read {
        Ok(read) => read,
        Err(problem) => {
            let body = Json(json!({ "detail": [problem] }));
            return (StatusCode::UNPROCESSABLE_ENTITY, body).into_response();
        }
    };
    if !shared.engine().tracer().is_enabled() {
        return error(StatusCode::NOT_FOUND, "tracing disabled");
    }
    let parent = headers.get("traceparent").and_then(|v| v.to_str().ok());
    let parent = parent.and_then(Parent::parse);
    answer_with(shared, "tracing an action", move |engine| {
        let recorded = engine.tracer().action(&Action {
            session: session.as_deref(),
            tool: &tool,
            args: fields.get("args").unwrap_or(&Value::Null),
            packet_id: packet_id.as_deref(),
            parent,
        });
        Ok(match recorded {
            Some(id) => (
                StatusCode::OK,
                json!({"packet_id": id, "orphan": id.is_none()}),
            ),
            None => (
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"error": "action not recorded"}),
            ),
        })
    })
    .await
}

pub async fn recent(State(shared): App, headers: HeaderMap, params: RawParams) -> Response {
    if let Some(refused) = refuse_stranger(&shared, &headers) {
        return refused;
    }
    let params = Params::from(params);
    let limit = match params.whole("limit", 20) {
        Ok(limit) => limit,
        Err(refused) => return *refused,
    };
    answer_with(shared, "reading traces", move |engine| {
        let (session, event) = (params.text("session_id"), params.text("event"));
        let found = engine.tracer().recent(session, limit, event);
        Ok((StatusCode::OK, found.into()))
    })
    .await
}

pub async fn packet(State(shared): App, headers: HeaderMap, Path(id): Path<String>) -> Response {
    if let Some(refused) = refuse_stranger(&shared, &headers) {
        return refused;
    }
    answer_with(shared, "reading a trace", move |engine| {
        Ok(match engine.tracer().get(&id) {
            Some(record) => (StatusCode::OK, record),
            None => (StatusCode::NOT_FOUND, json!({"error": "trace not found"})),
        })
    })
    .await
}
