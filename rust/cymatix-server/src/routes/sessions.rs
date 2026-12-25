//! Who is working with the store, what each session was sent, and the moments
//! somebody had to be asked (`server/routes_registry.py`).

use std::sync::Arc;

use axum::extract::{Path, State};
use axum::http::StatusCode;
use axum::response::Response;
use cymatix_core::engine::Heard;
use cymatix_core::principal::Bound;
use cymatix_core::pytext::{char_len, strip};
use cymatix_core::registry::{self, EventFilter, Filter, NewEvent, NewParticipant};
use cymatix_core::signals::{is_true, py_str};
use serde_json::{json, Value};

use super::params::{Params, RawParams};
use super::{answer_with, detail, error, json_object, Body, Fields};
use crate::caller::Caller;
use crate::Shared;

type App = State<Arc<Shared>>;

const NOT_THEIRS: &str = "Participant not in caller organization";
const BAD: StatusCode = StatusCode::BAD_REQUEST;

fn text(fields: &Fields, name: &str) -> Option<String> {
    let value = fields.get(name).filter(|value| is_true(value))?;
    Some(py_str(value))
}

// -- Participants ------------------------------------------------------------

/// What is wrong with the two names a registration needs.
fn problem(party: &Value, handle: &Value) -> Option<&'static str> {
    if party.is_null() || handle.is_null() {
        return Some("party_id and handle are required");
    }
    let (Some(party), Some(handle)) = (party.as_str(), handle.as_str()) else {
        return Some("party_id and handle must be strings");
    };
    if party.contains('\0') || handle.contains('\0') {
        return Some(
            "party_id/handle contain NULL bytes (binary payload declared as text). Base64-encode \
             binary content before POSTing.",
        );
    }
    let lengths = [party, handle].map(|name| char_len(strip(name)));
    match lengths.into_iter().min() {
        Some(0) => Some("party_id and handle must be non-empty"),
        Some(1 | 2) => Some("party_id and handle must be at least 3 characters"),
        _ => None,
    }
}

pub async fn register(State(shared): App, who: Caller, body: Body) -> Response {
    let fields = match json_object(body) {
        Ok(fields) => fields,
        Err(refused) => return *refused,
    };
    let field = |name: &str| fields.get(name).unwrap_or(&Value::Null);
    if let Some(problem) = problem(field("party_id"), field("handle")) {
        return detail(BAD, problem);
    }
    let mut new: NewParticipant = match serde_json::from_value(fields.into()) {
        Ok(new) => new,
        Err(e) => return error(BAD, &format!("Registration failed: {e}")),
    };
    new.party = strip(&new.party).to_string();
    new.handle = strip(&new.handle).to_string();
    answer_with(shared, who, "a registration", move |engine| {
        let party = new.party.clone();
        let (bound, reserved) = (engine.viewer().bound(), engine.reserved_parties());
        let (id, now) = engine.write(move |tx, now| {
            let whose = (&bound, reserved.as_slice());
            Ok((registry::register_for(tx, &new, whose, now)?, now))
        })?;
        let id = match id {
            Ok(id) => id,
            Err(why) => return Ok((StatusCode::FORBIDDEN, json!({ "error": why }))),
        };
        let body = json!({
            "participant_id": id,
            "party_id": party,
            "registered_at": now,
            "heartbeat_interval_s": registry::HEARTBEAT_INTERVAL_S,
            "ttl_s": registry::TTL_S,
        });
        Ok((StatusCode::OK, body))
    })
    .await
}

pub async fn announce(
    State(shared): App,
    who: Caller,
    Path(id): Path<String>,
    body: Body,
) -> Response {
    let fields = match json_object(body) {
        Ok(fields) => fields,
        Err(refused) => return *refused,
    };
    let field = |name: &str| match fields.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) => Ok(Some(text.clone())),
        Some(_) => Err(detail(BAD, &format!("{name} must be a string"))),
    };
    let (model, ide) = match (field("model_id"), field("ide_override")) {
        (Ok(model), Ok(ide)) => (model, ide),
        (Err(refused), _) | (_, Err(refused)) => return refused,
    };
    answer_with(shared, who, "an announcement", move |engine| {
        let bound = engine.viewer().bound();
        let is_done = engine.write(move |tx, _| {
            let is_theirs = registry::may_write_for(tx, &id, &bound)?;
            if bound != Bound::Nothing && is_theirs != Some(true) {
                return Ok(false);
            }
            registry::announce(tx, &id, model.as_deref(), ide.as_deref())?;
            Ok(true)
        })?;
        Ok(match is_done {
            true => (StatusCode::OK, json!({"ok": true})),
            false => (StatusCode::FORBIDDEN, json!({ "error": NOT_THEIRS })),
        })
    })
    .await
}

pub async fn heartbeat(
    State(shared): App,
    who: Caller,
    Path(id): Path<String>,
    body: Body,
) -> Response {
    // Anything that is not an object counts as no note.
    let note = json_object(body).unwrap_or_default();
    answer_with(shared, who, "a heartbeat", move |engine| {
        let refused = |status, text: &str| Ok((status, json!({ "error": text })));
        let note = match engine.heartbeat(&id, &note)? {
            Heard::Noted(note) => note,
            Heard::Unknown => {
                let text = "Unknown participant_id -- please re-register";
                return refused(StatusCode::NOT_FOUND, text);
            }
            Heard::NotTheirs => return refused(StatusCode::FORBIDDEN, NOT_THEIRS),
            Heard::Denied(why) => return refused(StatusCode::FORBIDDEN, &why),
        };
        let body = json!({
            "ok": true,
            "ttl_remaining_s": registry::TTL_S,
            "status": "active",
            "presence_gene_id": note,
        });
        Ok((StatusCode::OK, body))
    })
    .await
}

pub async fn list(State(shared): App, who: Caller, params: RawParams) -> Response {
    let params = Params::from(params);
    answer_with(shared, who, "listing participants", move |engine| {
        let filter = Filter {
            party: params.text("party_id"),
            status: params.text("status").unwrap_or("active"),
            workspace_prefix: params.text("workspace"),
        };
        let bound = engine.viewer().bound();
        let found = engine.read(|conn, now| {
            let mut found = registry::participants(conn, &filter, now)?;
            registry::keep_own(conn, &mut found, &bound)?;
            Ok(found)
        })?;
        let count = found.len();
        let body = json!({"participants": found, "count": count});
        Ok((StatusCode::OK, body))
    })
    .await
}

pub async fn recent(
    State(shared): App,
    who: Caller,
    Path(handle): Path<String>,
    params: RawParams,
) -> Response {
    let params = Params::from(params);
    let (limit, since) = match (params.whole("limit", 10), params.number("since")) {
        (Ok(limit), Ok(since)) => (limit, since),
        (Err(refused), _) | (_, Err(refused)) => return *refused,
    };
    answer_with(shared, who, "listing recent documents", move |engine| {
        let party = params.text("party_id");
        let found = engine.recently_added(&handle, party, since, limit)?;
        let count = found.len();
        let body = json!({"handle": handle, "genes": found, "count": count});
        Ok((StatusCode::OK, body))
    })
    .await
}

pub async fn manifest(
    State(shared): App,
    who: Caller,
    Path(session): Path<String>,
    params: RawParams,
) -> Response {
    let limit = match Params::from(params).whole("limit", 500) {
        Ok(limit) => limit,
        Err(refused) => return *refused,
    };
    let known_as = who.session(&session);
    answer_with(
        shared,
        who,
        "listing what a session was sent",
        move |engine| {
            let mut sent = engine.manifest(&known_as, limit)?;
            sent["session_id"] = session.into();
            Ok((StatusCode::OK, sent))
        },
    )
    .await
}

// -- Human in the loop -------------------------------------------------------

pub async fn emit(State(shared): App, who: Caller, body: Body) -> Response {
    let fields = match json_object(body) {
        Ok(fields) => fields,
        Err(refused) => return *refused,
    };
    let Some(pause_type) = text(&fields, "pause_type") else {
        return error(BAD, "pause_type is required");
    };
    let any = |name: &str| fields.get(name).cloned().unwrap_or_default();
    let event = NewEvent {
        participant: text(&fields, "participant_id"),
        party: text(&fields, "party_id"),
        pause_type,
        task_context: fields.get("task_context").and_then(|v| match v {
            Value::Null => None,
            other => Some(py_str(other)),
        }),
        resolved_without_operator: is_true(&any("resolved_without_operator")),
        chat_signals: any("chat_signals"),
        genome_snapshot: any("genome_snapshot"),
        metadata: any("metadata"),
    };
    answer_with(shared, who, "an event", move |engine| {
        let bound = engine.viewer().bound();
        let id = engine.write(move |tx, now| {
            Ok(match registry::may_emit(tx, &event, &bound)? {
                true => Some(registry::emit(tx, &event, now)?),
                false => None,
            })
        })?;
        let Some(id) = id else {
            let text = "participant/party is not in the caller's org";
            return Ok((StatusCode::FORBIDDEN, json!({ "error": text })));
        };
        Ok(match id {
            Some(id) => (StatusCode::OK, json!({"event_id": id, "ok": true})),
            None => {
                let text = "Event not written -- unknown participant_id and no party_id provided, \
                            or participant_id not registered.";
                (BAD, json!({ "error": text }))
            }
        })
    })
    .await
}

pub async fn events(State(shared): App, who: Caller, params: RawParams) -> Response {
    let params = Params::from(params);
    let numbers = (
        params.number("since"),
        params.number("until"),
        params.whole("limit", 50),
    );
    let (since, until, limit) = match numbers {
        (Ok(since), Ok(until), Ok(limit)) => (since, until, limit),
        (Err(refused), ..) | (_, Err(refused), _) | (.., Err(refused)) => return *refused,
    };
    let filter = EventFilter {
        party: params.owned("party_id"),
        participant: params.owned("participant_id"),
        pause_type: params.owned("pause_type"),
        since,
        until,
        limit: limit.clamp(1, 500),
    };
    answer_with(shared, who, "listing events", move |engine| {
        let bound = engine.viewer().bound();
        let found = engine.read(|conn, _| {
            let mut found = registry::events(conn, &filter)?;
            registry::keep_own(conn, &mut found, &bound)?;
            Ok(found)
        })?;
        let count = found.len();
        let body = json!({"events": found, "count": count});
        Ok((StatusCode::OK, body))
    })
    .await
}
