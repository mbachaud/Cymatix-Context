//! HTTP front end. Parses a request, calls `cymatix-core`, sends the answer;
//! no retrieval logic belongs here.
//!
//! There is no sign-in yet, so it only serves this computer.

use std::fmt;
use std::future::Future;
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpListener};
use std::path::PathBuf;
use std::sync::Arc;

use axum::body::Bytes;
use axum::extract::rejection::BytesRejection;
use axum::extract::{ConnectInfo, DefaultBodyLimit, Request, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use cymatix_core::clock;
use cymatix_core::config::Config;
use cymatix_core::engine::{Access, Answer, Engine, EngineError};
use serde_json::{json, Map, Value};

/// How many questions are worked on at once; the rest wait.
const WORKERS: usize = 8;

type Env<'a> = &'a dyn Fn(&str) -> Option<String>;

pub struct Options {
    /// Else `CYMATIX_CONFIG`, else `cymatix.toml` in the working folder.
    pub config: Option<PathBuf>,
    /// Else the store the config names.
    pub store: Option<PathBuf>,
    pub host: String,
    pub port: u16,
    /// Write nothing at all to the store.
    pub read_only: bool,
}

/// Why the server did not start, or stopped.
#[derive(Debug)]
pub struct ServerError(String);

impl fmt::Display for ServerError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ServerError {}

struct Shared {
    engine: Engine,
    /// `CYMATIX_STAGE_DUMP=1`: requests may ask for the retrieval stages.
    may_dump: bool,
    /// The moment `CYMATIX_TEST_NOW` froze the clock at.
    frozen_at: Option<f64>,
}

/// A server that has its store open and its port taken.
pub struct Server {
    listener: TcpListener,
    address: SocketAddr,
    shared: Arc<Shared>,
}

impl Server {
    pub fn open(options: &Options, env: Env<'_>) -> Result<Self, ServerError> {
        let host = loopback(&options.host)?;
        let failed = |e: &dyn fmt::Display| ServerError(e.to_string());
        let (config, warnings) =
            Config::load(options.config.as_deref(), env).map_err(|e| failed(&e))?;
        for warning in warnings {
            log::warn!("{warning}");
        }
        if options.config.is_some() && config.source.status == "missing" {
            let path = &config.source.path;
            return Err(ServerError(format!("no such config file: {path}")));
        }
        refuse_missing_protections(&config)?;

        let store = match &options.store {
            Some(path) => path.clone(),
            None => PathBuf::from(&config.genome.path),
        };
        let clock = clock::from_env(env);
        let is_set = |name: &str| env(name).is_some_and(|v| !v.trim().is_empty());
        let frozen_at = is_set("CYMATIX_TEST_NOW")
            .then(|| (clock.now(), clock.now()))
            .filter(|(a, b)| a == b)
            .map(|(at, _)| at);
        let access = match options.read_only {
            true => Access::ReadOnly,
            false => Access::ReadWrite,
        };
        let engine = Engine::open(&store, config, access, clock, env).map_err(|e| failed(&e))?;

        let address = SocketAddr::new(host, options.port);
        let listener = TcpListener::bind(address)
            .map_err(|e| ServerError(format!("cannot listen on {address}: {e}")))?;
        listener.set_nonblocking(true).map_err(|e| failed(&e))?;
        Ok(Self {
            address: listener.local_addr().map_err(|e| failed(&e))?,
            listener,
            shared: Arc::new(Shared {
                engine,
                may_dump: env("CYMATIX_STAGE_DUMP").is_some_and(|v| v.trim() == "1"),
                frozen_at,
            }),
        })
    }

    /// With the real port, when port 0 asked for any.
    pub fn address(&self) -> SocketAddr {
        self.address
    }

    /// Serves until `stop` completes and the open requests are answered.
    pub fn run(self, stop: impl Future<Output = ()> + Send + 'static) -> Result<(), ServerError> {
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .max_blocking_threads(WORKERS)
            .enable_all()
            .build();
        let served = runtime.and_then(|runtime| {
            runtime.block_on(async {
                let listener = tokio::net::TcpListener::from_std(self.listener)?;
                let app = router(self.shared);
                let app = app.into_make_service_with_connect_info::<SocketAddr>();
                axum::serve(listener, app)
                    .with_graceful_shutdown(stop)
                    .await
            })
        });
        served.map_err(|e| ServerError(format!("the server failed: {e}")))
    }
}

fn loopback(host: &str) -> Result<IpAddr, ServerError> {
    let address = match host {
        "localhost" => Some(IpAddr::V4(Ipv4Addr::LOCALHOST)),
        host => host.parse().ok().filter(IpAddr::is_loopback),
    };
    address.ok_or_else(|| {
        ServerError(format!(
            "cannot serve on '{host}': this version has no sign-in, so it only serves a \
             loopback address such as 127.0.0.1"
        ))
    })
}

/// A protection that is configured must work or stop the server.
fn refuse_missing_protections(config: &Config) -> Result<(), ServerError> {
    let s = &config.server;
    let set: Vec<&str> = [
        ("server.require_auth", s.require_auth),
        ("server.rate_limit_rpm", s.rate_limit_rpm > 0),
        ("server.trusted_hosts", !s.trusted_hosts.is_empty()),
        (
            "server.cors_allowed_origins",
            !s.cors_allowed_origins.is_empty(),
        ),
    ]
    .into_iter()
    .filter_map(|(key, set)| set.then_some(key))
    .collect();
    if set.is_empty() {
        return Ok(());
    }
    Err(ServerError(format!(
        "not supported by this version yet: {}",
        set.join(", ")
    )))
}

fn router(shared: Arc<Shared>) -> Router {
    let limit = match shared.engine.config().server.max_request_bytes {
        bytes if bytes > 0 => DefaultBodyLimit::max(bytes as usize),
        _ => DefaultBodyLimit::disable(),
    };
    Router::new()
        .route("/context", post(context))
        .route("/context/packet", post(packet))
        .route("/health", get(health))
        .route("/admin/config-dump", get(config_dump))
        .fallback(|| async { detail(StatusCode::NOT_FOUND, "Not Found") })
        .method_not_allowed_fallback(|| async {
            detail(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed")
        })
        .layer(limit)
        .layer(middleware::from_fn(only_this_computer))
        .with_state(shared)
}

fn detail(status: StatusCode, text: &str) -> Response {
    (status, Json(json!({ "detail": text }))).into_response()
}

fn error(status: StatusCode, text: &str) -> Response {
    (status, Json(json!({ "error": text }))).into_response()
}

/// A web page can give its own name this computer's address, and would then
/// be allowed to read answers. Its name still shows in the request.
async fn only_this_computer(request: Request, next: Next) -> Response {
    let host = request.headers().get(header::HOST);
    let is_local = host.is_none_or(|host| {
        let host = host.to_str().unwrap_or_default();
        let name = match host.rsplit_once(':') {
            Some((name, port)) if port.bytes().all(|b| b.is_ascii_digit()) => name,
            _ => host,
        };
        let name = name.trim_start_matches('[').trim_end_matches(']');
        loopback(&name.to_ascii_lowercase()).is_ok()
    });
    if !is_local {
        return error(StatusCode::BAD_REQUEST, "Invalid host header");
    }
    next.run(request).await
}

// -- Questions ---------------------------------------------------------------

async fn context(
    state: State<Arc<Shared>>,
    ConnectInfo(client): ConnectInfo<SocketAddr>,
    body: Result<Bytes, BytesRejection>,
) -> Response {
    let client = client.ip().to_string();
    let ask = move |engine: &Engine, fields: &Map<String, Value>, may_dump: bool| {
        engine.context_from(fields, &client, may_dump)
    };
    answer(state, body, ask).await
}

async fn packet(state: State<Arc<Shared>>, body: Result<Bytes, BytesRejection>) -> Response {
    answer(state, body, Engine::packet).await
}

async fn answer(
    State(shared): State<Arc<Shared>>,
    body: Result<Bytes, BytesRejection>,
    ask: impl FnOnce(&Engine, &Map<String, Value>, bool) -> Result<Answer, EngineError> + Send + 'static,
) -> Response {
    let body = match body {
        Ok(body) => body,
        Err(e) if e.status() == StatusCode::PAYLOAD_TOO_LARGE => {
            return error(e.status(), "Request body too large")
        }
        Err(e) => return error(e.status(), "the body could not be read"),
    };
    // Python also skips this mark, which some Windows tools write first.
    let json = body.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&body);
    let parsed = serde_json::from_slice(json);
    let fields = match parsed.or_else(|_| serde_json::from_slice(&whole_characters(json))) {
        Ok(Value::Object(fields)) => fields,
        Ok(_) => return error(StatusCode::BAD_REQUEST, "the body must be a JSON object"),
        Err(e) => {
            let text = format!("the body must be a JSON object: {e}");
            return error(StatusCode::BAD_REQUEST, &text);
        }
    };
    let work = move || ask(&shared.engine, &fields, shared.may_dump);
    let answer = match tokio::task::spawn_blocking(work).await {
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

// -- About the server --------------------------------------------------------

/// How many documents the store holds; `None` when it cannot be read.
async fn corpus_size(shared: Arc<Shared>) -> Option<i64> {
    let count = move || shared.engine.store().reader()?.corpus_size();
    match tokio::task::spawn_blocking(count).await {
        Ok(Ok(count)) => Some(count),
        Ok(Err(e)) => {
            log::warn!("could not count the documents: {e}");
            None
        }
        Err(e) => {
            log::warn!("counting the documents crashed: {e}");
            None
        }
    }
}

async fn health(State(shared): State<Arc<Shared>>) -> Response {
    let genes = corpus_size(shared.clone()).await;
    let (status, message) = match genes {
        Some(_) => ("ok", "Cymatix answered readiness checks."),
        None => (
            "degraded",
            "Genome stats failed; inspect the local knowledge store.",
        ),
    };
    let body = json!({
        "status": status,
        "message": message,
        "ribosome": "disabled",
        "genes": genes.unwrap_or(0),
        "engine": engine(),
    });
    Json(body).into_response()
}

fn engine() -> Value {
    json!({
        "name": "cymatix-rs",
        "version": env!("CARGO_PKG_VERSION"),
        "commit": option_env!("CYMATIX_BUILD_COMMIT"),
    })
}

/// What this process runs with, for the receipt of a measurement.
async fn config_dump(State(shared): State<Arc<Shared>>, headers: HeaderMap) -> Response {
    let config = shared.engine.config();
    let token = &config.server.admin_token;
    if !token.is_empty() {
        let given = headers
            .get(header::AUTHORIZATION)
            .map(HeaderValue::as_bytes);
        let wanted = format!("Bearer {token}");
        if !same_bytes(given.unwrap_or_default(), wanted.as_bytes()) {
            return detail(StatusCode::UNAUTHORIZED, "admin token required");
        }
    }
    let mut shown = json!(config);
    if !token.is_empty() {
        shown["server"]["admin_token"] = "<redacted>".into();
    }
    let path = shared.engine.store().path();
    let body = json!({
        "engine": engine(),
        "genome": {
            "path": path.to_string_lossy(),
            "total_genes": corpus_size(shared.clone()).await,
            "bytes": std::fs::metadata(path).map(|m| m.len()).ok(),
            "read_only": shared.engine.access() == Access::ReadOnly,
        },
        "config": shown,
        "config_source": config.source,
        "test_settings": {"test_now": shared.frozen_at, "math": "loops"},
    });
    Json(body).into_response()
}

/// Takes the same time wherever the two differ, so a token cannot be guessed
/// one character at a time.
fn same_bytes(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0, |all, (x, y)| all | (x ^ y)) == 0
}
