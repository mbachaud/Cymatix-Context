//! What each address answers: one file per group, and here what they share.

pub(crate) mod about;
mod admin;
mod context;
mod ingest;
mod inspect;
mod pages;
mod params;
mod sessions;
mod sync;
mod trace;

use std::sync::Arc;

use axum::body::Bytes;
use axum::extract::rejection::BytesRejection;
use axum::extract::DefaultBodyLimit;
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::middleware;
use axum::response::{IntoResponse, Response};
use axum::routing::{any, get, post};
use axum::{Json, Router};
use cymatix_core::engine::Engine;
use cymatix_core::store::StoreError;
use cymatix_core::wire::to_canonical;
use serde_json::{json, Map, Value};
use tokio::sync::Semaphore;
use tokio::task::JoinError;

use crate::caller::{resource_ids, Caller, Note};
use crate::late_body::read_the_rest;
use crate::protect::guard;
use crate::{loopback, proxy, Shared};

pub(crate) type Fields = Map<String, Value>;
pub(crate) type Body = Result<Bytes, BytesRejection>;

pub(crate) fn router(shared: Arc<Shared>) -> Router {
    let limit = match shared.whole_engine().config().server.max_request_bytes {
        bytes if bytes > 0 => DefaultBodyLimit::max(bytes as usize),
        _ => DefaultBodyLimit::disable(),
    };
    let protections = shared.protections.clone();
    Router::new()
        .route("/context", post(context::context))
        .route("/context/packet", post(context::packet))
        .route("/context/refresh-plan", post(context::refresh_plan))
        .route("/context/expand", get(inspect::expand))
        .route("/fingerprint", post(context::fingerprint))
        .route("/genes/{id}", get(inspect::document))
        .route("/documents/{id}", get(inspect::document))
        .route("/debug/preview", get(inspect::preview))
        .route("/debug/resonance", get(inspect::spectrum))
        .route("/debug/neighbors", get(inspect::neighbors))
        .route("/stats", get(inspect::stats))
        .route("/health/history", get(inspect::health_history))
        .route("/metrics/tokens", get(inspect::tokens))
        .route("/trace/action", post(trace::action))
        .route("/trace/recent", get(trace::recent))
        .route("/trace/{id}", get(trace::packet))
        .route("/v1/chat/completions", post(proxy::chat))
        .route("/ingest", post(ingest::ingest))
        .route("/session/{id}/manifest", get(sessions::manifest))
        .route("/sessions", get(sessions::list))
        .route("/sessions/register", post(sessions::register))
        .route("/sessions/{id}/announce", post(sessions::announce))
        .route("/sessions/{id}/heartbeat", post(sessions::heartbeat))
        .route("/sessions/{id}/recent", get(sessions::recent))
        .route("/hitl/emit", post(sessions::emit))
        .route("/hitl/recent", get(sessions::events))
        .route("/health", get(about::health))
        .route("/sync/status", get(sync::status))
        .route("/sync/rescan", post(sync::rescan))
        .route("/debug/pipeline/recent", get(inspect::stages))
        .route("/admin/config-dump", get(about::config_dump))
        .route("/admin/components", get(admin::components))
        .route("/admin/genome", get(admin::store_file))
        .route("/admin/reload", post(admin::reload))
        .route("/admin/shutdown", post(admin::shut_down))
        .route("/admin/genes/tombstone", post(sync::hide_source))
        .route("/admin/refresh", post(admin::refresh))
        .route("/admin/checkpoint", post(admin::checkpoint))
        .route("/admin/vacuum", post(admin::vacuum))
        .route("/admin/compact", post(admin::compact))
        .route("/admin/kv-backfill", post(admin::backfill_facts))
        .route("/admin/swap-db", post(admin::swap))
        .route("/admin/documents/delete", post(admin::erase))
        .route("/admin/know/marks", get(admin::marks).post(admin::mark))
        .route("/plugins/{name}", any(pages::root))
        .route("/plugins/{name}/{*path}", any(pages::page))
        .fallback(|| async { detail(StatusCode::NOT_FOUND, "Not Found") })
        .method_not_allowed_fallback(|| async {
            detail(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed")
        })
        .layer(limit)
        .layer(middleware::from_fn_with_state(protections, guard))
        .layer(middleware::from_fn(read_the_rest))
        .with_state(shared)
}

fn is_local(host: &str) -> bool {
    let name = match host.rsplit_once(':') {
        Some((name, port)) if port.bytes().all(|b| b.is_ascii_digit()) => name,
        _ => host,
    };
    let name = name.trim_start_matches('[').trim_end_matches(']');
    loopback(&name.to_ascii_lowercase()).is_ok()
}

pub(crate) fn names_this_computer(headers: &HeaderMap) -> bool {
    let host = headers.get(header::HOST);
    host.is_none_or(|host| host.to_str().is_ok_and(is_local))
}

/// Or from no page at all. Any page may post without reading the reply, which
/// is enough to write to the store; the browser then says which page it was.
pub(crate) fn is_from_a_local_page(headers: &HeaderMap) -> bool {
    let is_local_page = |origin: &HeaderValue| {
        let origin = origin.to_str().unwrap_or_default();
        let host = origin
            .strip_prefix("http://")
            .or_else(|| origin.strip_prefix("https://"));
        host.is_some_and(is_local)
    };
    headers.get(header::ORIGIN).is_none_or(is_local_page)
}

// -- Answers -----------------------------------------------------------------

pub(crate) fn detail(status: StatusCode, text: &str) -> Response {
    (status, Json(json!({ "detail": text }))).into_response()
}

pub(crate) fn error(status: StatusCode, text: &str) -> Response {
    (status, Json(json!({ "error": text }))).into_response()
}

/// How many requests of each kind are worked on at once; the rest wait. A
/// health check never waits for questions or for a long count.
pub(crate) struct Seats {
    pub questions: Arc<Semaphore>,
    ingests: Arc<Semaphore>,
    upkeep: Arc<Semaphore>,
    stats: Arc<Semaphore>,
    health: Arc<Semaphore>,
}

impl Seats {
    /// Seats that are not for questions.
    pub const OTHERS: usize = 5;

    pub fn new(questions: usize) -> Self {
        Self {
            questions: Arc::new(Semaphore::new(questions)),
            ingests: Arc::new(Semaphore::new(2)),
            upkeep: Arc::new(Semaphore::new(1)),
            stats: Arc::new(Semaphore::new(1)),
            health: Arc::new(Semaphore::new(1)),
        }
    }
}

/// Runs `work` on a thread of its own once there is a seat. Work that has
/// begun is finished, and keeps its seat, even when nobody waits any more.
pub(crate) async fn seated<T: Send + 'static>(
    seat: &Arc<Semaphore>,
    work: impl FnOnce() -> T + Send + 'static,
) -> Result<T, JoinError> {
    let seat = seat.clone().acquire_owned().await;
    let work = move || {
        let _seat = seat;
        work()
    };
    tokio::task::spawn_blocking(work).await
}

/// Runs `work` as a question, and sends what it returns in the configured
/// vocabulary. A failure's cause may name paths, so it goes to the log only.
async fn answer_with(
    shared: Arc<Shared>,
    who: Caller,
    what: &'static str,
    work: impl FnOnce(&Engine) -> Result<(StatusCode, Value), StoreError> + Send + 'static,
) -> Response {
    let seat = shared.seats.questions.clone();
    answer_from(seat, shared, who, what, work).await
}

async fn answer_from(
    seat: Arc<Semaphore>,
    shared: Arc<Shared>,
    who: Caller,
    what: &'static str,
    work: impl FnOnce(&Engine) -> Result<(StatusCode, Value), StoreError> + Send + 'static,
) -> Response {
    let canonical = shared.whole_engine().config().budget.wire_format == "canonical";
    let is_recorded = shared.protections.plugins().is_some();
    let done = seated(&seat, move || work(&who.engine(&shared))).await;
    let failed = |cause: &dyn std::fmt::Display| {
        log::error!("{what} failed: {cause}");
        error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error")
    };
    match done {
        Ok(Ok((status, body))) => {
            let note = is_recorded.then(|| Note {
                resource_ids: resource_ids(&body),
                ..Note::default()
            });
            let body = match canonical {
                true => to_canonical(body),
                false => Ok(body),
            };
            match body {
                Ok(body) => noted((status, Json(body)).into_response(), note),
                Err(e) => failed(&e),
            }
        }
        Ok(Err(e @ StoreError::ReadOnly)) => error(StatusCode::FORBIDDEN, &e.to_string()),
        Ok(Err(e)) => failed(&e),
        Err(e) => failed(&e),
    }
}

/// Adds what is to be recorded.
pub(crate) fn noted(mut answer: Response, note: Option<Note>) -> Response {
    if let Some(note) = note {
        answer.extensions_mut().insert(note);
    }
    answer
}

// -- Requests ----------------------------------------------------------------

/// Why a body is no JSON.
enum Unread {
    /// It did not arrive.
    Refused(Response),
    NoJson(serde_json::Error),
}

#[allow(clippy::result_large_err)]
fn json_of(body: Body) -> Result<Value, Unread> {
    let body = match body {
        Ok(body) => body,
        Err(e) if e.status() == StatusCode::PAYLOAD_TOO_LARGE => {
            return Err(Unread::Refused(error(e.status(), "Request body too large")))
        }
        Err(e) => {
            let refused = error(e.status(), "the body could not be read");
            return Err(Unread::Refused(refused));
        }
    };
    // Python also skips this mark, which some Windows tools write first.
    let json = body.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&body);
    let parsed = serde_json::from_slice(json);
    parsed
        .or_else(|_| serde_json::from_slice(&whole_characters(json)))
        .map_err(Unread::NoJson)
}

/// The fields of a JSON body, or the answer that refuses it.
#[allow(clippy::result_large_err)]
pub(crate) fn fields_of(body: Body) -> Result<Fields, Response> {
    match json_of(body) {
        Ok(Value::Object(fields)) => Ok(fields),
        Ok(_) => Err(error(
            StatusCode::BAD_REQUEST,
            "the body must be a JSON object",
        )),
        Err(Unread::Refused(refused)) => Err(refused),
        Err(Unread::NoJson(e)) => {
            let text = format!("the body must be a JSON object: {e}");
            Err(error(StatusCode::BAD_REQUEST, &text))
        }
    }
}

/// Like [`fields_of`], for the addresses where Python has its own words for a
/// body that is no JSON.
fn json_object(body: Body) -> Result<Fields, Box<Response>> {
    fields_of(body).map_err(|refused| {
        Box::new(match refused.status() {
            StatusCode::BAD_REQUEST => error(StatusCode::BAD_REQUEST, "Invalid JSON body"),
            _ => refused,
        })
    })
}

/// JSON text with `\ufffd` for every half of a character. JavaScript writes
/// one when it cut a text in the middle of an emoji; Python reads it.
fn whole_characters(json: &[u8]) -> Vec<u8> {
    let escape_at = |at: usize| -> Option<u32> {
        let hex = json.get(at..at + 6)?.strip_prefix(b"\\u")?;
        let hex = std::str::from_utf8(hex).ok()?;
        u32::from_str_radix(hex, 16).ok()
    };
    let mut out = Vec::with_capacity(json.len());
    let mut at = 0;
    while at < json.len() {
        let length = match (json[at], escape_at(at)) {
            (b'\\', Some(0xd800..=0xdbff)) => match escape_at(at + 6) {
                Some(0xdc00..=0xdfff) => 12,
                _ => 0,
            },
            (b'\\', Some(0xdc00..=0xdfff)) => 0,
            (b'\\', Some(_)) => 6,
            // The next character is escaped, so it starts nothing itself.
            (b'\\', None) => 2,
            _ => 1,
        };
        if length == 0 {
            out.extend_from_slice(b"\\ufffd");
            at += 6;
        } else {
            let end = (at + length).min(json.len());
            out.extend_from_slice(&json[at..end]);
            at = end;
        }
    }
    out
}
