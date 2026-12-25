//! The tools over HTTP, for programs on this computer that do not start
//! servers of their own. No sessions: every request stands alone and says
//! itself who it is from.

use std::future::Future;
use std::net::{SocketAddr, TcpListener};
use std::sync::Arc;

use axum::extract::{Request, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::middleware::{self, Next};
use axum::response::Response;
use axum::Router;
use rmcp::transport::streamable_http_server::session::local::LocalSessionManager;
use rmcp::transport::streamable_http_server::{StreamableHttpServerConfig, StreamableHttpService};

use super::{is_on, Cymatix};
use crate::late_body::read_the_rest;
use crate::routes::about::same_bytes;
use crate::routes::{error, is_from_a_local_page, names_this_computer};
use crate::{loopback, Env, ServerError};

pub struct Listener {
    listener: TcpListener,
    address: SocketAddr,
    token: Option<String>,
}

impl Listener {
    /// `lends_a_token`: calls to Cymatix carry a token of this program.
    pub fn open(
        host: &str,
        port: u16,
        lends_a_token: bool,
        env: Env<'_>,
    ) -> Result<Self, ServerError> {
        // Protections and permissions that cannot be honoured must not look
        // as if they were.
        for name in ["CYMATIX_MCP_FORWARD_AUTH", "CYMATIX_MCP_ALLOW_NON_LOOPBACK"] {
            if env(name).is_some_and(|v| is_on(&v)) {
                return Err(ServerError(format!(
                    "{name} is not supported by this version yet"
                )));
            }
        }
        let name = "CYMATIX_MCP_ALLOWED_HOSTS";
        if env(name).is_some_and(|v| !v.trim().is_empty()) {
            return Err(ServerError(format!(
                "{name} is not supported by this version yet"
            )));
        }
        let token = env("CYMATIX_MCP_HTTP_TOKEN").map(|t| t.trim().to_string());
        let token = token.filter(|t| !t.is_empty());
        if lends_a_token && token.is_none() {
            let problem = "CYMATIX_API_TOKEN or CYMATIX_ADMIN_TOKEN is set, and any program on \
                           this computer could use it through this server. Set \
                           CYMATIX_MCP_HTTP_TOKEN too";
            return Err(ServerError(problem.into()));
        }
        let address = SocketAddr::new(loopback(host)?, port);
        let taken = |e| ServerError(format!("cannot listen on {address}: {e}"));
        let listener = TcpListener::bind(address).map_err(taken)?;
        listener.set_nonblocking(true).map_err(taken)?;
        Ok(Self {
            address: listener.local_addr().map_err(taken)?,
            listener,
            token,
        })
    }

    pub async fn serve(
        self,
        server: Cymatix,
        stop: impl Future<Output = ()> + Send + 'static,
    ) -> Result<(), ServerError> {
        log::info!("cymatix-mcp listens on http://{}/mcp", self.address);
        let mut config = StreamableHttpServerConfig::default().with_json_response(true);
        config.legacy_session_mode = false;
        // `admit` looks at the host before the library does.
        let config = config.disable_allowed_hosts();
        let sessions = Arc::new(LocalSessionManager::default());
        let service = StreamableHttpService::new(move || Ok(server.clone()), sessions, config);
        let app = Router::new()
            .route_service("/mcp", service)
            .layer(middleware::from_fn_with_state(Arc::new(self.token), admit))
            .layer(middleware::from_fn(read_the_rest));
        let failed = |e| ServerError(format!("the MCP server failed: {e}"));
        let listener = tokio::net::TcpListener::from_std(self.listener).map_err(failed)?;
        let served = axum::serve(listener, app).with_graceful_shutdown(stop);
        served.await.map_err(failed)
    }
}

/// Lets in who knows the token, if there is one, and no web page from
/// elsewhere.
async fn admit(State(token): State<Arc<Option<String>>>, request: Request, next: Next) -> Response {
    let headers = request.headers();
    if token
        .as_ref()
        .as_ref()
        .is_some_and(|token| !knows(headers, token))
    {
        return error(StatusCode::UNAUTHORIZED, "unauthorized");
    }
    if !names_this_computer(headers) {
        return error(StatusCode::MISDIRECTED_REQUEST, "Invalid host header");
    }
    if !is_from_a_local_page(headers) {
        return error(StatusCode::FORBIDDEN, "Invalid origin");
    }
    next.run(request).await
}

fn knows(headers: &HeaderMap, token: &str) -> bool {
    let given = headers.get(header::AUTHORIZATION);
    let given = given.map(|v| v.as_bytes()).unwrap_or_default();
    let Some(space) = given.iter().position(|b| *b == b' ') else {
        return false;
    };
    let (scheme, given) = given.split_at(space);
    scheme.eq_ignore_ascii_case(b"bearer") && same_bytes(given.trim_ascii(), token.as_bytes())
}
