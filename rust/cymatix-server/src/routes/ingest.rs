//! `POST /ingest` (`server/routes_ingest.py`).

use std::sync::Arc;

use axum::extract::State;
use axum::http::{HeaderMap, StatusCode};
use axum::response::Response;
use cymatix_core::engine::{Access, NotIngested};
use cymatix_core::pytext::strip;
use serde_json::{json, Value};

use super::{answer_from, error, json_of, Body, Unread};
use crate::caller::Caller;
use crate::Shared;

const FROZEN: &str =
    "This knowledge store is frozen (read-only). Unfreeze it from the dashboard to ingest.";

pub async fn ingest(
    State(shared): State<Arc<Shared>>,
    who: Caller,
    headers: HeaderMap,
    body: Body,
) -> Response {
    if let Some(refused) = who.refuse_outsider(&shared, &headers) {
        return refused;
    }
    shared.is_active();
    if shared.whole_engine().access() != Access::ReadWrite {
        return error(StatusCode::CONFLICT, FROZEN);
    }
    let bad = |text: &str| error(StatusCode::BAD_REQUEST, text);
    let fields = match json_of(body) {
        Ok(Value::Object(fields)) => fields,
        Ok(_) => return bad("Request body must be a JSON object"),
        Err(Unread::NoJson(_)) => return bad("Request body must be valid JSON"),
        Err(Unread::Refused(refused)) => return refused,
    };
    match fields.get("content") {
        None => return bad("No content provided"),
        Some(Value::String(text)) if strip(text).is_empty() => return bad("No content provided"),
        Some(Value::String(text)) if text.contains('\0') => {
            return bad(
                "content contains NULL bytes (binary payload declared as text). Base64-encode \
                 binary content before POSTing.",
            )
        }
        Some(Value::String(_)) => {}
        Some(_) => return bad("content must be a string"),
    }
    // A long text is cut and tagged beside the questions, not instead of one.
    let seat = shared.seats.ingests.clone();
    answer_from(seat, shared, who, "an ingest", move |engine| {
        Ok(match engine.ingest(&fields) {
            Ok(done) => (StatusCode::OK, done),
            Err(NotIngested::Nobody) => {
                let text = "The caller's identity does not lead to a party, so nothing was \
                            stored. Send party_id, or the participant_id that /sessions/register \
                            returned.";
                (StatusCode::BAD_REQUEST, json!({ "error": text }))
            }
            Err(NotIngested::Refused(why)) => (StatusCode::FORBIDDEN, json!({ "error": why })),
            Err(NotIngested::Denied(why)) => (StatusCode::FORBIDDEN, json!({ "error": why })),
            Err(NotIngested::Frozen) => (StatusCode::CONFLICT, json!({ "error": FROZEN })),
            Err(NotIngested::Failed(reason)) => {
                log::warn!("an ingest failed: {reason}");
                let text = format!("Ingest failed: {reason}");
                let body = json!({"error": text, "gene_ids": [], "count": 0});
                (StatusCode::UNPROCESSABLE_ENTITY, body)
            }
        })
    })
    .await
}
