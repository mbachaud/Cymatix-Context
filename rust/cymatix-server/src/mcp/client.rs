//! Requests to the Cymatix server. What goes wrong becomes an answer the
//! model can read, with nothing in it the server did not mean to show.

use std::error::Error;
use std::time::Duration;

use axum::http::HeaderValue;
use reqwest::Method;
use serde_json::{json, Map, Value};

use super::identity::Settings;
use crate::loopback;

/// An error page longer than this is not read.
const MAX_ERROR_BYTES: usize = 8 * 1024;

pub struct Request {
    pub method: Method,
    pub path: String,
    pub body: Option<Value>,
}

impl Request {
    pub fn get(path: impl Into<String>) -> Self {
        Self {
            method: Method::GET,
            path: path.into(),
            body: None,
        }
    }

    pub fn post(path: impl Into<String>, body: Map<String, Value>) -> Self {
        Self {
            method: Method::POST,
            path: path.into(),
            body: Some(body.into()),
        }
    }
}

/// Who a request says it is from.
pub enum Token<'a> {
    /// The one this program was given, if any.
    Own,
    /// The caller's. One without stays without: ours is not lent.
    Callers(Option<&'a HeaderValue>),
}

pub struct CymatixClient {
    http: reqwest::Client,
    url: String,
    /// Sent along, for a server that guards some addresses.
    token: Option<String>,
}

impl CymatixClient {
    pub fn new(
        settings: &Settings,
        token: Option<String>,
        timeout: Duration,
    ) -> Result<Self, reqwest::Error> {
        let host = reqwest::Url::parse(&settings.url).ok();
        let host = host.as_ref().and_then(|url| url.host_str());
        let is_here = host.is_some_and(|h| loopback(h.trim_matches(['[', ']'])).is_ok());
        let plain = || {
            let http = reqwest::Client::builder()
                .connect_timeout(timeout)
                .read_timeout(timeout);
            // A proxy cannot reach what runs on this computer.
            if is_here {
                http.no_proxy()
            } else {
                http
            }
        };
        // Without certificates in the system only `https` does not work.
        let http = plain().build();
        let http = http.or_else(|_| plain().tls_certs_only([]).build())?;
        Ok(Self {
            http,
            url: settings.url.clone(),
            token,
        })
    }

    fn prepare(&self, request: &Request, token: &Token<'_>) -> reqwest::RequestBuilder {
        let url = format!("{}{}", self.url, request.path);
        let mut http = self.http.request(request.method.clone(), url);
        if let Some(body) = &request.body {
            http = http
                .header("content-type", "application/json")
                .body(body.to_string());
        }
        match (token, &self.token) {
            (Token::Callers(Some(theirs)), _) => http.header("authorization", *theirs),
            (Token::Own, Some(token)) => http.bearer_auth(token),
            (Token::Callers(None), _) | (Token::Own, None) => http,
        }
    }

    /// Only for what this program does on its own: the status and the body.
    pub async fn plain(&self, request: &Request) -> Result<(u16, Value), reqwest::Error> {
        let reply = self.prepare(request, &Token::Own).send().await?;
        let status = reply.status().as_u16();
        let body = reply.bytes().await?;
        Ok((status, serde_json::from_slice(&body).unwrap_or_default()))
    }

    /// `_http`. `Err` is for what is neither an answer nor a server that is
    /// not there; its cause is in the log.
    pub async fn send(&self, request: &Request, token: Token<'_>) -> Result<Value, Unanswered> {
        let url = format!("{}{}", self.url, request.path);
        let reply = match self.prepare(request, &token).send().await {
            Ok(reply) => reply,
            Err(e) if e.is_connect() => {
                return Ok(json!({
                    "_error": "cymatix unreachable",
                    "_detail": format!("{} at {url}", cause(&e)),
                    "_hint": "Start `cymatix-launcher` (recommended) or run `cymatix` manually. \
                              If Cymatix is already running elsewhere, check CYMATIX_MCP_URL.",
                }))
            }
            Err(e) => return Err(unanswered(e)),
        };
        let status = reply.status();
        if status.is_client_error() || status.is_server_error() {
            return problem(reply, status.as_u16()).await;
        }
        let text = reply.bytes().await.map_err(unanswered)?;
        Ok(serde_json::from_slice(&text)
            .unwrap_or_else(|_| json!({ "_raw": String::from_utf8_lossy(&text) })))
    }
}

/// The words of an error, without the address around them.
fn cause(e: &reqwest::Error) -> String {
    let mut cause: &dyn Error = e;
    while let Some(next) = cause.source() {
        cause = next;
    }
    cause.to_string()
}

/// The server took too long, or hung up.
#[derive(Debug)]
pub struct Unanswered;

fn unanswered(e: reqwest::Error) -> Unanswered {
    log::warn!("a request to Cymatix failed: {}", cause(&e));
    Unanswered
}

async fn problem(mut reply: reqwest::Response, status: u16) -> Result<Value, Unanswered> {
    let code = format!("HTTP {status}");
    let mut text = Vec::new();
    while let Some(piece) = reply.chunk().await.map_err(unanswered)? {
        text.extend_from_slice(&piece);
        if text.len() > MAX_ERROR_BYTES {
            let detail =
                format!("HTTP error response body exceeded {MAX_ERROR_BYTES}-byte safety limit.");
            return Ok(json!({"_error": code, "_detail": detail}));
        }
    }
    let text = String::from_utf8_lossy(&text);
    let Ok(Value::Object(payload)) = serde_json::from_str(&text) else {
        return Ok(json!({"_error": code, "_detail": first(&text, 500)}));
    };
    // Other fields may hold what went wrong inside the server.
    let mut out = Map::new();
    if let Some(error) = payload.get("error").and_then(Value::as_str) {
        out.insert("error".into(), first(error, 512).into());
    }
    if let Some(allowed) = payload.get("allowed").and_then(Value::as_array) {
        let names = allowed.iter().take(16).filter_map(Value::as_str);
        out.insert("allowed".into(), names.map(|n| first(n, 128)).collect());
    }
    out.insert("_error".into(), code.into());
    Ok(out.into())
}

fn first(text: &str, characters: usize) -> &str {
    cymatix_core::pytext::char_prefix(text, characters)
}
