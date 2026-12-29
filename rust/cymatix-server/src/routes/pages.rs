//! Pages that plugins of this server answer themselves. Who may see one is
//! decided as for any other address: its action is `plugin.<name>`.

use std::sync::Arc;

use axum::extract::{Path, State};
use axum::http::{header, HeaderMap, Method, StatusCode, Uri};
use axum::response::{IntoResponse, Response};
use cymatix_plugins::{page_question, Problem, PAGE_POLICY};
use serde_json::json;

use super::{error, noted, Body};
use crate::caller::{Caller, Note};
use crate::Shared;

type App = State<Arc<Shared>>;

/// The page of a plugin without a path of its own.
pub async fn root(
    shared: App,
    who: Caller,
    Path(name): Path<String>,
    method: Method,
    uri: Uri,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let path = Path((name, String::new()));
    page(shared, who, path, method, uri, headers, body).await
}

pub async fn page(
    State(shared): App,
    who: Caller,
    Path((name, path)): Path<(String, String)>,
    method: Method,
    uri: Uri,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let body = match body {
        Ok(body) => body,
        Err(e) => return error(e.status(), "the body could not be read"),
    };
    let Some(plugins) = shared.protections.plugins() else {
        return error(StatusCode::NOT_FOUND, "unknown plugin");
    };
    let kind = headers.get(header::CONTENT_TYPE);
    let kind = kind.and_then(|kind| kind.to_str().ok());
    let query = uri.query().unwrap_or_default();
    let mut question = page_question(method.as_str(), &path, query, kind, &body);
    question["principal"] = json!(who.viewer.principal);
    let answered = match plugins.page(name, question).await {
        Ok(answered) => answered,
        Err(problem) => {
            let status = match problem {
                Problem::Unknown | Problem::NotOffered => StatusCode::NOT_FOUND,
                Problem::NotRunning => StatusCode::SERVICE_UNAVAILABLE,
                Problem::BadAnswer(_) => StatusCode::BAD_GATEWAY,
            };
            return error(status, &problem.to_string());
        }
    };
    let status = StatusCode::from_u16(answered.page.status).unwrap_or(StatusCode::BAD_GATEWAY);
    let headers = [
        (header::CONTENT_TYPE, answered.page.kind),
        (header::CONTENT_SECURITY_POLICY, PAGE_POLICY.into()),
        (header::X_CONTENT_TYPE_OPTIONS, "nosniff".into()),
    ];
    let note = Note {
        action: answered.action,
        resource_ids: answered.resource_ids,
        reason: None,
    };
    let page = (status, headers, answered.page.body).into_response();
    noted(page, Some(note))
}
