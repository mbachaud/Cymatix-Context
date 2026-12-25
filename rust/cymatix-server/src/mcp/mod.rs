//! Cymatix as tools for a chat program, over the Model Context Protocol
//! (`mcp/mcp_server.py`). A thin layer: every tool is a request to a running
//! Cymatix server.
//!
//! Over stdio, stdout belongs to the protocol alone. Everything else goes to
//! stderr.

mod client;
mod http;
mod identity;
mod tools;

use std::sync::Arc;
use std::time::Duration;

use axum::http::request::Parts;
use rmcp::model::{
    CallToolRequestParams, CallToolResponse, CallToolResult, ContentBlock, Implementation,
    ListToolsResult, PaginatedRequestParams, ServerCapabilities, ServerConfig, Tool,
};
use rmcp::service::{RequestContext, RoleServer};
use rmcp::{ErrorData, ServerHandler, ServiceExt};
use serde_json::{json, Map, Value};
use tokio::sync::{Mutex, OwnedMutexGuard};

pub use tools::Profile;

use crate::{Env, ServerError};
use client::{CymatixClient, Request, Token};
use identity::{Identity, Settings};
use tools::{Args, Step};

/// Registering and heartbeats do not wait longer than this.
const REGISTRY_TIMEOUT: Duration = Duration::from_secs(5);

pub struct Options {
    /// The Cymatix server; else `CYMATIX_MCP_URL`, else the usual address.
    pub url: Option<String>,
    /// Over HTTP on this address and port instead of stdio.
    pub http: Option<(String, u16)>,
    /// Else `CYMATIX_MCP_FULL` decides between `Lean` and `Full`.
    pub profile: Option<Profile>,
}

/// Serves the tools until the other side hangs up or `stop` completes.
pub fn serve(
    options: &Options,
    env: Env<'_>,
    stop: impl std::future::Future<Output = ()> + Send + 'static,
) -> Result<(), ServerError> {
    let failed = |e: &dyn std::fmt::Display| ServerError(e.to_string());
    let settings = Settings::new(options.url.as_deref(), env)?;
    let is_full = env("CYMATIX_MCP_FULL").is_some_and(|v| is_on(&v));
    let profile = options.profile.unwrap_or(match is_full {
        true => Profile::Full,
        false => Profile::Lean,
    });
    let forwards = settings.forwards_sign_in;
    let lends_a_token = settings.api_token.is_some() && !forwards;
    let registry = CymatixClient::new(&settings, None, REGISTRY_TIMEOUT).map_err(|e| failed(&e))?;
    let server = Cymatix(Arc::new(Shared {
        client: CymatixClient::new(&settings, settings.api_token.clone(), settings.timeout)
            .map_err(|e| failed(&e))?,
        registry,
        tools: tools::tools(profile),
        participant: Arc::default(),
        settings,
    }));
    let http = match &options.http {
        Some((host, port)) => Some(http::Listener::open(
            host,
            *port,
            (lends_a_token, forwards),
            env,
        )?),
        None => None,
    };
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
        .map_err(|e| failed(&e))?;
    let served = runtime.block_on(async {
        log::info!("cymatix-mcp proxies to {}", server.0.settings.url);
        // Taken here, so that no call is faster than the registration.
        let slot = server.0.participant.clone().lock_owned().await;
        tokio::spawn(stay_registered(server.0.clone(), slot));
        match http {
            Some(listener) => listener.serve(server, stop).await,
            None => tokio::select! {
                done = over_stdio(server) => done,
                () = stop => Ok(()),
            },
        }
    });
    // A read from stdin cannot be called off.
    runtime.shutdown_background();
    served
}

async fn over_stdio(server: Cymatix) -> Result<(), ServerError> {
    match server.serve(rmcp::transport::stdio()).await {
        Ok(running) => match running.waiting().await {
            Ok(_) => Ok(()),
            Err(e) => Err(ServerError(format!("the MCP server failed: {e}"))),
        },
        // The other side left before it said anything.
        Err(e) => {
            log::warn!("no MCP connection: {e}");
            Ok(())
        }
    }
}

fn is_on(value: &str) -> bool {
    ["1", "true", "yes", "on"].contains(&value.trim().to_ascii_lowercase().as_str())
}

// -- The server --------------------------------------------------------------

struct Shared {
    settings: Settings,
    client: CymatixClient,
    registry: CymatixClient,
    tools: Vec<Tool>,
    /// Our id among the sessions. Locked while we register.
    participant: Arc<Mutex<Option<String>>>,
}

#[derive(Clone)]
struct Cymatix(Arc<Shared>);

impl ServerHandler for Cymatix {
    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build())
            .with_server_info(Implementation::new("cymatix", env!("CARGO_PKG_VERSION")))
    }

    async fn list_tools(
        &self,
        _page: Option<PaginatedRequestParams>,
        _context: RequestContext<RoleServer>,
    ) -> Result<ListToolsResult, ErrorData> {
        Ok(ListToolsResult::with_all_items(self.0.tools.clone()))
    }

    async fn call_tool(
        &self,
        call: CallToolRequestParams,
        context: RequestContext<RoleServer>,
    ) -> Result<CallToolResponse, ErrorData> {
        // Only a call over HTTP has headers.
        let who = match context.extensions.get::<Parts>() {
            Some(request) => Identity::from_headers(&request.headers),
            None => Identity::default(),
        };
        let given = call.arguments.unwrap_or_default();
        let done = self.0.call(&call.name, &given, &who).await;
        Ok(match done {
            Ok(value) => {
                let text = value.to_string();
                let mut result = CallToolResult::success(vec![ContentBlock::text(text)]);
                // This has to be an object.
                result.structured_content = Some(match value.is_object() {
                    true => value,
                    false => json!({ "result": value }),
                });
                result
            }
            Err(problem) => CallToolResult::error(vec![ContentBlock::text(problem)]),
        }
        .into())
    }
}

impl Shared {
    async fn call(
        &self,
        name: &str,
        given: &Map<String, Value>,
        who: &Identity,
    ) -> Result<Value, String> {
        let tool = self.tools.iter().find(|tool| tool.name == name);
        let tool = tool.ok_or_else(|| format!("Unknown tool: {name}"))?;
        let failed = format!("Error executing tool {name}");
        let args = Args::read(name, &tool.input_schema, given)
            .map_err(|problem| format!("{failed}: {problem}"))?;
        match tools::step(name, &args, who, &self.settings) {
            Step::Ask(request) => {
                let token = match who.is_remote && self.settings.forwards_sign_in {
                    true => Token::Callers(who.authorization.as_ref()),
                    false => Token::Own,
                };
                let reply = self.client.send(&request, token).await;
                let reply = reply.map_err(|_| failed)?;
                Ok(tools::shown(name, reply))
            }
            Step::Announce(body) => Ok(self.announce(body).await),
        }
    }

    async fn announce(&self, body: Map<String, Value>) -> Value {
        let participant = self.participant.lock().await.clone();
        let Some(participant) = participant else {
            let error = "Not yet registered with cymatix; announce skipped.";
            return json!({"ok": false, "error": error});
        };
        let path = format!("/sessions/{participant}/announce");
        let sent = self.registry.plain(&Request::post(path, body)).await;
        json!({ "ok": sent.is_ok_and(|(status, _)| status < 400) })
    }
}

// -- Among the sessions ------------------------------------------------------

/// Registers this program, so that others see it, and says every so often
/// that it is still there. The tools work without that.
async fn stay_registered(shared: Arc<Shared>, mut slot: OwnedMutexGuard<Option<String>>) {
    let s = &shared.settings;
    let host = s.host.as_deref().unwrap_or("unknown");
    let mut body = json!({
        "party_id": s.party_or_host(),
        "handle": s.handle,
        "capabilities": ["mcp_tools", format!("host:{host}")],
        "ide_detection_via": s.ide.1,
        "pid": std::process::id(),
    });
    let folder = std::env::current_dir().ok();
    for (name, value) in [
        (
            "workspace",
            folder.map(|f| f.to_string_lossy().into_owned()),
        ),
        ("agent_kind", s.agent_kind.clone()),
        ("mcp_host", s.host.clone().filter(|host| host != "unknown")),
        ("ide_detected", s.ide.0.clone()),
    ] {
        if let Some(value) = value {
            body[name] = value.into();
        }
    }
    let Value::Object(body) = body else { return };
    let register = Request::post("/sessions/register", body);
    let (id, every) = match shared.registry.plain(&register).await {
        Ok((status, reply)) if status < 400 => {
            let every = reply["heartbeat_interval_s"].as_f64().unwrap_or(30.0);
            (reply["participant_id"].as_str().map(String::from), every)
        }
        _ => (None, 0.0),
    };
    slot.clone_from(&id);
    drop(slot);
    let Some(id) = id else {
        let url = &s.url;
        log::warn!("not registered with Cymatix (is it running at {url}?); the tools still work");
        return;
    };
    let every = Duration::try_from_secs_f64(every).unwrap_or(REGISTRY_TIMEOUT);
    let every = every.max(Duration::from_millis(100));
    let beat = Request {
        body: None,
        ..Request::post(format!("/sessions/{id}/heartbeat"), Map::new())
    };
    loop {
        tokio::time::sleep(every).await;
        match shared.registry.plain(&beat).await {
            Ok((404, _)) => {
                log::warn!("Cymatix does not know this session any more");
                *shared.participant.lock().await = None;
                return;
            }
            Ok((status, _)) if status >= 400 => log::warn!("a heartbeat got HTTP {status}"),
            Ok(_) => {}
            Err(e) => log::warn!("a heartbeat failed: {}", e.without_url()),
        }
    }
}
