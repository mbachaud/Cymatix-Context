//! The routes of the dashboard. Each does its work on a thread of its own,
//! as starting a server or counting a store takes long.

use std::future::Future;
use std::net::TcpListener;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use axum::body::{Body, Bytes};
use axum::extract::{Path as Part, Query, Request, State};
use axum::http::{header, HeaderMap, Method, StatusCode, Uri};
use axum::middleware::{from_fn_with_state, Next};
use axum::response::Response;
use axum::routing::{any, get, post};
use axum::Router;
use cymatix_core::clock;
use cymatix_core::config::{Config, Lane};
use cymatix_core::engine::{Access, Engine};
use cymatix_core::pytext::round_to;
use cymatix_core::store_settings::StoreSettings;
use cymatix_plugins::{page_question, Problem, PAGE_POLICY};
use serde_json::{json, Map, Value};
use tokio::sync::Notify;

use super::host_status::{utc, HostStatus};
use super::lanes::{self, ensure_snapshot, resolved, Copied, Plan};
use super::plugin_page::{Answer, PluginPage};
use super::plugins::Plugins;
use super::state::now;
use super::stores::{change, Stores};
use super::supervisor::{Failure, Spec, Started, Supervisor};
use super::support::Support;
use super::{expanded, pages, panels, OwnEnv};
use crate::chats::hosts;
use crate::commands::client;
use crate::commands::status::is_loopback;
use crate::roots::Roots;

/// How long open requests may go on once the launcher ends.
const FINISH_WITHIN: Duration = Duration::from_secs(2);
const COOKIE: &str = "cymatix_launcher_token";

/// What every request can use.
pub struct Launcher {
    pub primary: Supervisor,
    /// The lane of the main server.
    pub lane: Lane,
    pub lanes: Vec<Extra>,
    pub stores: Stores,
    pub plugins: Arc<Plugins>,
    pub plugin_page: PluginPage,
    pub support: Support,
    pub host_status: Arc<HostStatus>,
    /// Where to ask for the models that are loaded.
    pub ollama: String,
    pub token: Option<String>,
    /// There was no store, and the user wants to be asked for one.
    pub asks_for_store: bool,
    pub ends: Notify,
    pub roots: Roots,
    pub env: OwnEnv,
}

/// A lane besides the main one, with its server.
pub struct Extra {
    pub plan: Plan,
    pub server: Supervisor,
}

type Shared = State<Arc<Launcher>>;

// -- Serving -------------------------------------------------------------------

pub fn serve(
    launcher: Arc<Launcher>,
    listener: TcpListener,
    stop: impl Future<Output = ()> + Send + 'static,
) -> Result<(), String> {
    let failed = |e: std::io::Error| format!("the dashboard failed: {e}");
    listener.set_nonblocking(true).map_err(failed)?;
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .max_blocking_threads(32)
        .enable_all()
        .build()
        .map_err(failed)?;
    let served = runtime.block_on(async {
        let listener = tokio::net::TcpListener::from_std(listener)?;
        let (asked, is_asked) = tokio::sync::oneshot::channel();
        let ending = launcher.clone();
        let stop = async move {
            tokio::select! {
                () = stop => {}
                () = ending.ends.notified() => {}
            }
            let _ = asked.send(());
        };
        let too_long = async {
            if is_asked.await.is_err() {
                std::future::pending::<()>().await;
            }
            tokio::time::sleep(FINISH_WITHIN).await;
        };
        tokio::select! {
            served = axum::serve(listener, router(launcher)).with_graceful_shutdown(stop) => served,
            () = too_long => Ok(()),
        }
    });
    runtime.shutdown_timeout(Duration::from_secs(1));
    served.map_err(failed)
}

/// `work` on a thread that may wait.
async fn on_thread(
    launcher: Arc<Launcher>,
    work: impl FnOnce(&Arc<Launcher>) -> Response + Send + 'static,
) -> Response {
    let done = tokio::task::spawn_blocking(move || work(&launcher)).await;
    done.unwrap_or_else(|e| {
        log::error!("a request failed: {e}");
        refuse(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error")
    })
}

fn router(launcher: Arc<Launcher>) -> Router {
    /// Work for a request with a body.
    macro_rules! with_body {
        ($work:expr) => {
            |State(launcher): Shared, body: Bytes| {
                on_thread(launcher, move |launcher| match fields(&body) {
                    Ok(fields) => $work(launcher, &fields),
                    Err(refused) => refused,
                })
            }
        };
    }
    macro_rules! without_body {
        ($work:expr) => {
            |State(launcher): Shared| on_thread(launcher, move |launcher| $work(launcher))
        };
    }
    let page =
        |State(launcher): Shared, query: Query<Vec<(String, String)>>, headers: HeaderMap| {
            let is_embedded = query
                .iter()
                .any(|(name, is)| name == "embedded" && is == "1");
            let port = port_of(&headers);
            on_thread(launcher, move |launcher| launcher.page(is_embedded, port))
        };
    let panels = |State(launcher): Shared, headers: HeaderMap| {
        // Somebody went there by hand.
        let is_visit = headers
            .get("sec-fetch-mode")
            .is_some_and(|mode| mode == "navigate");
        on_thread(launcher, move |launcher| match is_visit {
            true => {
                let answer = Response::builder().status(StatusCode::SEE_OTHER);
                let answer = answer.header(header::LOCATION, "/").body(Body::empty());
                answer.expect("a fixed answer")
            }
            false => launcher.panels(),
        })
    };
    Router::new()
        .route("/", get(page))
        .route("/api/state/panels", get(panels))
        .route(
            "/api/state",
            get(without_body!(|it: &Arc<Launcher>| answer(
                200,
                it.state().into()
            ))),
        )
        .route(
            "/api/lanes",
            get(without_body!(|it: &Arc<Launcher>| it.list_lanes())),
        )
        .route(
            "/api/control/lanes/{name}/{action}",
            post(
                |State(launcher): Shared, Part((name, action)): Part<(String, String)>| {
                    on_thread(launcher, move |launcher| {
                        launcher.control_lane(&name, &action)
                    })
                },
            ),
        )
        .route(
            "/api/control/start",
            post(without_body!(|it: &Arc<Launcher>| it.start())),
        )
        .route(
            "/api/control/stop",
            post(without_body!(|it: &Arc<Launcher>| it.stop())),
        )
        .route(
            "/api/control/restart",
            post(without_body!(|it: &Arc<Launcher>| it.restart())),
        )
        .route(
            "/api/genomes",
            get(without_body!(|it: &Arc<Launcher>| {
                answer(200, it.stores.list(it.config().ok().as_ref()))
            })),
        )
        .route(
            "/api/genome/settings",
            post(with_body!(Launcher::change_store)),
        )
        .route(
            "/api/genome/select",
            post(with_body!(Launcher::select_store)),
        )
        .route(
            "/api/genome/create",
            post(with_body!(Launcher::create_store)),
        )
        .route(
            "/api/sync/rescan",
            post(without_body!(|it: &Arc<Launcher>| it.rescan())),
        )
        .route(
            "/api/shutdown",
            post(without_body!(|it: &Arc<Launcher>| {
                let stopped = it.stop_servers("desktop app quit");
                it.ends.notify_one();
                answer(200, stopped)
            })),
        )
        .route(
            "/api/plugins",
            get(without_body!(|it: &Arc<Launcher>| answer(
                200,
                it.plugins.list()
            ))),
        )
        .route(
            "/api/plugins/{name}/actions/{id}",
            post(
                |State(launcher): Shared, Part((name, id)): Part<(String, String)>| {
                    on_thread(launcher, move |launcher| launcher.act(&name, &id))
                },
            ),
        )
        .route("/plugins/{name}/{*path}", any(plugin_page))
        .nest("/api/plugin-manager", plugin_manager())
        .route(
            "/api/support/trace",
            get(without_body!(|it: &Arc<Launcher>| {
                let (status, body) = it.support.trace(it.base_url());
                answer(status, body)
            }))
            .post(with_body!(|it: &Arc<Launcher>, asked: &Value| {
                let (status, body) = it.support.switch(&it.base_url(), asked);
                answer(status, body)
            })),
        )
        .route(
            "/api/support/report",
            post(with_body!(|it: &Arc<Launcher>, asked: &Value| {
                let (status, body) = it.support.report(it.base_url(), asked);
                answer(status, body)
            })),
        )
        .route(
            "/static/{*name}",
            get(|Part(name): Part<String>| async move {
                match pages::file(&name) {
                    Some((kind, bytes)) => {
                        let answer = Response::builder().header(header::CONTENT_TYPE, kind);
                        answer.body(bytes.into()).expect("a fixed answer")
                    }
                    None => not_found(),
                }
            }),
        )
        .fallback(|uri: Uri| async move {
            match uri.path().starts_with("/api/plugins/") {
                true => refuse(StatusCode::NOT_FOUND, "unknown plugin"),
                false => not_found(),
            }
        })
        .method_not_allowed_fallback(|| async {
            answer(405, json!({"detail": "Method Not Allowed"}))
        })
        .layer(from_fn_with_state(launcher.clone(), guard))
        .with_state(launcher)
}

/// What the Plugins page asks for and does.
fn plugin_manager() -> Router<Arc<Launcher>> {
    /// Each can wait for the network, the keyring or the disk.
    fn does(
        work: impl Fn(&Launcher) -> Answer + Clone + Send + Sync + 'static,
    ) -> axum::routing::MethodRouter<Arc<Launcher>> {
        post(|State(launcher): Shared| {
            on_thread(launcher, move |launcher| {
                let refused = launcher.support.refuse_stranger();
                let (status, body) = refused.unwrap_or_else(|| work(launcher));
                answer(status, body)
            })
        })
    }
    let state = |State(launcher): Shared| {
        on_thread(launcher, |launcher| {
            let panels = launcher.plugins.panels();
            let of = |name: &str| {
                let panels = panels.iter().filter(|panel| panel["plugin"] == name);
                let panels = panels.map(|p| json!({"id": p["id"], "title": p["title"]}));
                panels.collect()
            };
            answer(200, launcher.plugin_page.state(&of))
        })
    };
    let catalog = |State(launcher): Shared, query: Query<Vec<(String, String)>>| {
        let is_anew = query
            .iter()
            .any(|(name, is)| name == "refresh" && is != "0");
        on_thread(launcher, move |launcher| {
            answer(200, launcher.plugin_page.catalog(is_anew))
        })
    };
    let act = |State(launcher): Shared, Part((name, action)): Part<(String, String)>| {
        on_thread(launcher, move |launcher| {
            let page = &launcher.plugin_page;
            if let Some((status, body)) = launcher.support.refuse_stranger() {
                return answer(status, body);
            }
            let (status, body) = match action.as_str() {
                "enable" => page.set_enabled(&name, true),
                "disable" => page.set_enabled(&name, false),
                "install" | "update" => page.install(&name),
                "uninstall" => page.uninstall(&name),
                _ => (404, json!({"error": "unknown action"})),
            };
            answer(status, body)
        })
    };
    Router::new()
        .route("/state", get(state))
        .route("/catalog", get(catalog))
        .route(
            "/account/signin/start",
            does(|it| it.plugin_page.start_sign_in()),
        )
        .route(
            "/account/signin/poll",
            does(|it| it.plugin_page.poll_sign_in()),
        )
        .route(
            "/account/signin/cancel",
            does(|it| it.plugin_page.cancel_sign_in()),
        )
        .route("/account/signout", does(|it| it.plugin_page.sign_out()))
        .route("/plugins/{name}/{action}", post(act))
}

/// A page of a plugin. The browser keeps it apart from the dashboard, which has
/// the same address.
async fn plugin_page(
    State(launcher): Shared,
    Part((name, path)): Part<(String, String)>,
    uri: Uri,
    method: Method,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let kind = headers.get(header::CONTENT_TYPE);
    let kind = kind.and_then(|kind| kind.to_str().ok());
    let query = uri.query().unwrap_or_default();
    let question = page_question(method.as_str(), &path, query, kind, &body);
    on_thread(launcher, move |launcher| {
        match launcher.plugins.page(&name, &question) {
            Ok(page) => Response::builder()
                .status(page.status)
                .header(header::CONTENT_TYPE, page.kind)
                .header(header::CONTENT_SECURITY_POLICY, PAGE_POLICY)
                .header(header::X_CONTENT_TYPE_OPTIONS, "nosniff")
                .body(page.body.into())
                .unwrap_or_else(|_| refuse(StatusCode::BAD_GATEWAY, "a bad page")),
            Err(problem) => not_answered(&problem),
        }
    })
    .await
}

fn not_answered(problem: &Problem) -> Response {
    let status = match problem {
        Problem::Unknown | Problem::NotOffered => StatusCode::NOT_FOUND,
        Problem::NotRunning => StatusCode::SERVICE_UNAVAILABLE,
        Problem::BadAnswer(_) => StatusCode::BAD_GATEWAY,
    };
    refuse(status, &problem.to_string())
}

fn answer(status: u16, body: Value) -> Response {
    let answer = Response::builder()
        .status(status)
        .header(header::CONTENT_TYPE, "application/json");
    answer
        .body(body.to_string().into())
        .expect("a known status")
}

fn refuse(status: StatusCode, why: &str) -> Response {
    answer(status.as_u16(), json!({"error": why}))
}

fn not_done(status: u16, why: impl ToString) -> Response {
    answer(status, json!({"ok": false, "error": why.to_string()}))
}

fn not_found() -> Response {
    answer(404, json!({"detail": "Not Found"}))
}

fn html(page: Result<String, String>) -> Response {
    match page {
        Ok(page) => Response::builder()
            .header(header::CONTENT_TYPE, "text/html; charset=utf-8")
            .body(page.into())
            .expect("a fixed answer"),
        Err(e) => {
            log::error!("{e}");
            refuse(
                StatusCode::INTERNAL_SERVER_ERROR,
                "the page cannot be shown",
            )
        }
    }
}

fn fields(body: &[u8]) -> Result<Value, Response> {
    let body = serde_json::from_slice(body).ok().filter(Value::is_object);
    body.ok_or_else(|| not_done(400, "the body is no JSON object"))
}

// -- Who may ask ---------------------------------------------------------------

/// `Host` without the port.
fn host_of(headers: &HeaderMap) -> Option<&str> {
    let host = headers.get(header::HOST)?.to_str().ok()?.trim();
    match host.rsplit_once(':') {
        Some((name, port)) if !port.contains(']') => Some(name),
        _ => Some(host),
    }
}

/// The port the page was asked for at.
fn port_of(headers: &HeaderMap) -> u16 {
    let host = headers
        .get(header::HOST)
        .and_then(|host| host.to_str().ok());
    let port = host.and_then(|host| host.rsplit_once(':')?.1.parse().ok());
    port.unwrap_or(11438)
}

/// Lets only this computer in, and no page of another site that is open in
/// its browser.
async fn guard(State(launcher): Shared, request: Request, next: Next) -> Response {
    let headers = request.headers();
    let text = |name: header::HeaderName| headers.get(name).and_then(|value| value.to_str().ok());
    if let Some(token) = &launcher.token {
        let bearer = text(header::AUTHORIZATION).and_then(|text| text.strip_prefix("Bearer "));
        let cookies = headers.get_all(header::COOKIE).iter();
        let cookies = cookies.filter_map(|line| line.to_str().ok());
        let mut cookies = cookies.flat_map(|line| line.split(';'));
        let cookie = cookies.find_map(|one| one.trim().strip_prefix(COOKIE)?.strip_prefix('='));
        if ![bearer, cookie]
            .into_iter()
            .flatten()
            .any(|given| is_equal(given, token))
        {
            return refuse(StatusCode::UNAUTHORIZED, "launcher token required");
        }
    }
    // A name of another site that leads to this computer.
    if !host_of(headers).is_some_and(|host| is_loopback(&host.to_lowercase())) {
        return refuse(StatusCode::FORBIDDEN, "non-loopback host");
    }
    let is_read = [Method::GET, Method::HEAD, Method::OPTIONS].contains(request.method());
    let own = text(header::HOST).map(|host| format!("http://{host}"));
    let origin = headers.get(header::ORIGIN);
    if !is_read && origin.is_some() && text(header::ORIGIN) != own.as_deref() {
        return refuse(StatusCode::FORBIDDEN, "request from another site");
    }
    let path = request.uri().path();
    let what = match path {
        path if path.starts_with("/api/plugins") => Some("plugin"),
        path if path.starts_with("/api/plugin-manager") => Some("plugin manager"),
        path if path.starts_with("/api/support") => Some("support"),
        _ => None,
    };
    let is_meant = headers.get("x-cymatix-action").is_some_and(|is| is == "1");
    if let Some(what) = what.filter(|_| !is_read && !is_meant) {
        let why = format!("{what} action requires X-Cymatix-Action header");
        return refuse(StatusCode::FORBIDDEN, &why);
    }
    next.run(request).await
}

/// Takes the same time wherever they differ.
fn is_equal(given: &str, token: &str) -> bool {
    let differ = given
        .bytes()
        .zip(token.bytes())
        .fold(0, |all, (a, b)| all | (a ^ b));
    given.len() == token.len() && differ == 0
}

// -- What is shown -------------------------------------------------------------

impl Launcher {
    fn config(&self) -> Result<Config, String> {
        let config = Config::load(None, &self.env);
        config.map(|(config, _)| config).map_err(|e| e.to_string())
    }

    fn base_url(&self) -> String {
        let spec = self.primary.spec();
        let host = match spec.host.as_str() {
            "0.0.0.0" | "::" => "127.0.0.1",
            host => host,
        };
        format!("http://{host}:{}", spec.port)
    }

    /// `GET /api/state`
    fn state(&self) -> Map<String, Value> {
        let config = self.config();
        let about = panels::process(&self.primary);
        let is_running = about["running"] == true;
        let mut host_status = self.host_status.get();
        host_status["launcher"] = json!({
            "state": if is_running { "running" } else { "stopped" },
            "source": "supervisor",
            "observed_at": utc(now()),
        });
        let mut state = Map::new();
        state.insert("cymatix".into(), about);
        state.insert("switchboard".into(), panels::switchboard(&config));
        let store = self.stores.active(config.as_ref().ok());
        state.insert("database".into(), self.stores.panel(config.as_ref().ok()));
        if let Some(graph) = self.stores.graph(&store) {
            state.insert("graph_summary".into(), graph);
        }
        state.insert("host_status".into(), host_status);
        if is_running {
            panels::add_answers(&mut state, &self.base_url());
            let models = panels::models(&self.ollama);
            state.extend(models.map(|models| ("models".into(), models)));
        }
        let update = json!({
            "current_version": env!("CARGO_PKG_VERSION"),
            "latest_version": null,
            "update_available": false,
            "checked_at": null,
            "error": null,
        });
        state.insert("update".into(), update);
        let needs_store = self.asks_for_store && !is_running;
        state.insert("needs_db_selection".into(), needs_store.into());
        state.insert("lanes".into(), self.lane_views().into());
        state
    }

    fn page(&self, is_embedded: bool, port: u16) -> Response {
        let context = json!({
            "state": self.state(),
            "launcher_port": port,
            "embedded": is_embedded,
            "mcp_hosts": hosts::with_config(),
            "lacks_bench": true,
            "has_support": true,
            "plugin_panels": self.plugins.panels(),
        });
        html(pages::render("dashboard.html", &context))
    }

    fn panels(&self) -> Response {
        let context = json!({"state": self.state(), "plugin_panels": self.plugins.panels()});
        html(pages::render("components/panels.html", &context))
    }

    fn lane_views(&self) -> Vec<Value> {
        let view = |lane: &Lane, server: &Supervisor, store: &str, is_primary: bool| {
            json!({
                "name": lane.name,
                "role": lane.role,
                "port": lane.port,
                "genome": store,
                "running": server.pid().is_some(),
                "primary": is_primary,
                "autostart": lane.autostart,
                "genome_source": lane.genome_source,
            })
        };
        let store = self.stores.active(self.config().ok().as_ref());
        let mut views = vec![view(
            &self.lane,
            &self.primary,
            &store.to_string_lossy(),
            true,
        )];
        let others = self.lanes.iter();
        views.extend(
            others.map(|Extra { plan, server }| {
                view(&plan.lane, server, &plan.lane.genome_path, false)
            }),
        );
        views
    }

    /// With the address a chat program needs for each.
    fn list_lanes(&self) -> Response {
        let host = &self.primary.spec().host;
        let mut views = self.lane_views();
        for view in &mut views {
            view["mcp_url"] = format!("http://{host}:{}", view["port"]).into();
        }
        answer(200, json!({"lanes": views}))
    }

    fn act(&self, name: &str, id: &str) -> Response {
        match self.plugins.act(name, id) {
            Ok(result) => answer(200, json!({"ok": true, "result": result})),
            Err(problem) => not_answered(&problem),
        }
    }

    // -- Starting and stopping -------------------------------------------------

    fn start(&self) -> Response {
        match self.primary.start() {
            Ok(started) => is_started(started, "spawned"),
            Err(e @ Failure::AlreadyRunning(_)) => refuse(StatusCode::CONFLICT, &e.to_string()),
            Err(e) => refuse(StatusCode::INTERNAL_SERVER_ERROR, &e.to_string()),
        }
    }

    fn stop(&self) -> Response {
        match self.primary.stop("manual stop from launcher UI") {
            Ok(()) => answer(200, json!({"ok": true})),
            Err(e) => {
                let status = match e {
                    Failure::NotRunning => StatusCode::CONFLICT,
                    Failure::Stuck(_) => StatusCode::REQUEST_TIMEOUT,
                    _ => StatusCode::INTERNAL_SERVER_ERROR,
                };
                refuse(status, &e.to_string())
            }
        }
    }

    fn restart(&self) -> Response {
        match self.primary.restart("manual restart from launcher UI") {
            Ok(started) => is_started(started, "respawned"),
            Err(e) => refuse(StatusCode::INTERNAL_SERVER_ERROR, &e.to_string()),
        }
    }

    fn control_lane(&self, name: &str, action: &str) -> Response {
        if !["start", "stop", "restart", "snapshot"].contains(&action) {
            return not_done(404, format!("unknown action '{action}'"));
        }
        if name == self.lane.name {
            return match action {
                "start" => self.start(),
                "stop" => self.stop(),
                "restart" => self.restart(),
                _ => not_done(409, "the primary lane has no snapshot source"),
            };
        }
        let Some(Extra { plan, server }) = self.lanes.iter().find(|one| one.plan.lane.name == name)
        else {
            let others = self.lanes.iter().map(|one| one.plan.lane.name.as_str());
            let names: Vec<&str> = std::iter::once(self.lane.name.as_str())
                .chain(others)
                .collect();
            let why = format!("no lane named '{name}'");
            return answer(404, json!({"ok": false, "error": why, "lanes": names}));
        };
        let started = |started: Started| json!({"ok": true, "pid": started.pid, "started_pending": started.is_pending});
        let stopped = || server.stop(&format!("manual {name} lane stop from launcher UI"));
        let done = match action {
            "start" => match ensure_snapshot(plan, false) {
                Ok(_) => server.start().map(started),
                Err(e) => return not_done(500, e),
            },
            "stop" => stopped().map(|()| json!({"ok": true})),
            "restart" => {
                let why = format!("manual {name} lane restart from launcher UI");
                server.restart(&why).map(started)
            }
            _ => {
                if plan.snapshot.is_none() {
                    let why = format!("lane '{name}' has no genome_source = \"snapshot:<lane>\"");
                    return not_done(409, why);
                }
                let was_running = server.pid().is_some();
                let is_free = if was_running { stopped() } else { Ok(()) };
                let copied = match is_free.map(|()| ensure_snapshot(plan, true)) {
                    Ok(Ok(copied)) => Ok(copied),
                    Ok(Err(e)) => return not_done(500, e),
                    Err(e) => Err(e),
                };
                copied.and_then(|copied| {
                    if was_running {
                        server.start()?;
                    }
                    let copied = copied.as_ref().map(receipt);
                    Ok(json!({"ok": true, "snapshot": copied, "restarted": was_running}))
                })
            }
        };
        match done {
            Ok(done) => answer(200, done),
            Err(e @ (Failure::AlreadyRunning(_) | Failure::NotRunning)) => not_done(409, e),
            Err(e) => not_done(500, e),
        }
    }

    /// Stops what this launcher started. Others go on.
    pub fn stop_servers(&self, reason: &str) -> Value {
        let (mut stopped, mut others) = (Vec::new(), Vec::new());
        let lanes = self.lanes.iter().map(|one| (&one.plan.lane, &one.server));
        for (lane, server) in std::iter::once((&self.lane, &self.primary)).chain(lanes) {
            if server.pid().is_some() {
                match server.stop_if_mine(reason) {
                    true => stopped.push(&lane.name),
                    false => others.push(&lane.name),
                }
            }
        }
        json!({"ok": true, "stopped": stopped, "left_running": others})
    }

    fn rescan(&self) -> Response {
        if self.primary.pid().is_none() {
            return not_done(503, "Cymatix server is not running");
        }
        let url = format!("{}/sync/rescan", self.base_url());
        let done = client(Duration::from_secs(10)).and_then(|http| {
            let reply = http.post(url).send().map_err(|e| e.to_string())?;
            let status = reply.status().as_u16();
            let body = reply.bytes().map_err(|e| e.to_string())?;
            let body = match body.is_empty() {
                true => json!({}),
                false => serde_json::from_slice(&body).map_err(|e| e.to_string())?,
            };
            Ok((status, body))
        });
        match done {
            Ok((status, body)) => answer(status, body),
            Err(e) => not_done(502, e),
        }
    }

    // -- Stores ----------------------------------------------------------------

    fn path_in(&self, text: &str) -> PathBuf {
        resolved(
            &expanded(text, &self.roots.home).to_string_lossy(),
            &self.roots.cwd,
        )
    }

    fn change_store(self: &Arc<Self>, body: &Value) -> Response {
        let Some(path) = body["path"].as_str().filter(|path| !path.is_empty()) else {
            return not_done(400, "missing 'path'");
        };
        let store = resolved(path, &self.roots.cwd);
        let active = self.stores.active(self.config().ok().as_ref());
        if !self.stores.is_known(&store, &active) {
            return not_done(404, "unknown knowledge store");
        }
        let mut settings = StoreSettings::load(&store);
        if let Err(e) = change(&mut settings, body, &|path| self.path_in(path)) {
            return not_done(400, e);
        }
        if let Err(e) = settings.save(&store) {
            return not_done(500, e);
        }
        self.stores.look_again();
        let lower = |path: &PathBuf| path.to_string_lossy().to_lowercase();
        let is_used = lower(&store) == lower(&active) && self.primary.pid().is_some();
        if is_used {
            let name = store.file_name().unwrap_or_default().to_string_lossy();
            let why = format!("store settings changed for {name} (dashboard)");
            self.in_background(move |it| it.primary.restart(&why).map(drop));
        }
        let status = if is_used { 202 } else { 200 };
        answer(status, json!({"ok": true, "restarting": is_used}))
    }

    /// Goes on while the page already has its answer.
    fn in_background(
        self: &Arc<Self>,
        work: impl FnOnce(&Launcher) -> Result<(), Failure> + Send + 'static,
    ) {
        let this = self.clone();
        std::thread::spawn(move || {
            if let Err(e) = work(&this) {
                log::error!("the server could not be started again: {e}");
            }
        });
    }

    fn select_store(self: &Arc<Self>, body: &Value) -> Response {
        let Some(path) = body["path"].as_str().filter(|path| !path.is_empty()) else {
            return not_done(400, "missing 'path'");
        };
        let path = match self.stores.choose(path.as_ref()) {
            Ok(path) => path,
            Err(e) => return not_done(404, e),
        };
        let shown = path.to_string_lossy().into_owned();
        self.in_background(move |it| it.serve_store(&path, "switch genome to"));
        answer(
            202,
            json!({"ok": true, "selected": shown, "restarting": true}),
        )
    }

    /// Starts the main server again with this store.
    fn serve_store(&self, store: &std::path::Path, why: &str) -> Result<(), Failure> {
        let lane = Lane {
            genome_path: store.to_string_lossy().into_owned(),
            ..self.lane.clone()
        };
        let (base, before) = (&self.roots.cwd, self.primary.spec());
        let python_path = (self.env)("PYTHONPATH");
        let changed = Spec {
            command: lanes::command(&lane, &before.host, base, &self.roots.program),
            env: lanes::environment(&lane, base, python_path.as_deref()),
            ..(*before).clone()
        };
        self.primary.change(with_choice(changed, true));
        let name = store.file_name().unwrap_or_default().to_string_lossy();
        self.primary
            .restart(&format!("{why} {name} (dashboard)"))
            .map(drop)
    }

    fn create_store(self: &Arc<Self>, body: &Value) -> Response {
        let Some(path) = body["path"].as_str().filter(|path| !path.is_empty()) else {
            return not_done(400, "missing 'path'");
        };
        let path = expanded(path, &self.roots.home);
        let shown = path.to_string_lossy().into_owned();
        if path.extension().is_none_or(|ending| ending != "db") {
            return not_done(400, "genome path must end in .db");
        }
        if path.exists() {
            return not_done(409, format!("already exists: {shown}"));
        }
        let folder = path
            .parent()
            .filter(|folder| !folder.as_os_str().is_empty());
        if let Some(Err(e)) = folder.map(std::fs::create_dir_all) {
            return not_done(500, format!("cannot create parent dir: {e}"));
        }
        self.in_background(move |it| {
            it.make_store(&path).map_err(Failure::Failed)?;
            let path = it.stores.choose(&path).map_err(Failure::Failed)?;
            it.serve_store(&path, "create+switch genome")
        });
        answer(
            202,
            json!({"ok": true, "creating": shown, "restarting": true}),
        )
    }

    /// Makes an empty store.
    fn make_store(&self, path: &std::path::Path) -> Result<(), String> {
        let env = |name: &str| match name {
            "CYMATIX_TRACE_ENABLED" => Some("0".into()),
            name => (self.env)(name),
        };
        let clock = clock::from_env(&env);
        let made = Engine::open(path, self.config()?, Access::ReadWrite, clock, &env);
        made.map_err(|e| e.to_string())?.close();
        Ok(())
    }
}

/// The main server takes the store from its settings, unless one was chosen.
/// It then says so, as the environment names it.
pub fn with_choice(mut spec: Spec, is_chosen: bool) -> Spec {
    if let Some(at) = spec.command.iter().position(|word| word == "--store") {
        spec.command.drain(at..at + 2);
    }
    if !is_chosen {
        spec.env.retain(|(name, _)| name != "CYMATIX_GENOME_PATH");
    }
    spec
}

/// A server that does not answer yet is no failure, but not ready either.
fn is_started(started: Started, how: &str) -> Response {
    let mut body = json!({"ok": true, "pid": started.pid, "started_pending": started.is_pending});
    if !started.is_pending {
        return answer(200, body);
    }
    body["message"] = format!(
        "Backend pid was {how} but /stats did not answer within the wait timeout. The process is \
         still alive; poll /api/state or GET /stats to confirm readiness."
    )
    .into();
    answer(202, body)
}

fn receipt(copied: &Copied) -> Value {
    json!({
        "source": copied.source.to_string_lossy(),
        "dest": copied.dest.to_string_lossy(),
        "bytes": copied.bytes,
        "seconds": round_to(copied.seconds, 3),
        "taken_at": now(),
    })
}
