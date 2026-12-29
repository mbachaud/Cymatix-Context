//! HTTP front end. Parses a request, calls `cymatix-core`, sends the answer;
//! no retrieval logic belongs here.

mod access;
mod caller;
mod late_body;
pub mod mcp;
mod model_calls;
mod protect;
mod proxy;
mod routes;
mod telemetry;
pub mod tokens;

use std::fmt;
use std::future::Future;
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpListener};
use std::path::PathBuf;
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Mutex, PoisonError, RwLock};
use std::time::{Duration, Instant};

use cymatix_core::build_sidecars::Refresher;
use cymatix_core::clock;
use cymatix_core::config::Config;
use cymatix_core::engine::{Access as StoreAccess, Engine};
use cymatix_core::metrics;
use cymatix_core::store_settings::StoreSettings;

use access::{offers, Access};
use cymatix_plugins::Part;
use protect::Protections;
use proxy::Upstream;
use routes::Seats;
use telemetry::Telemetry;
use tokens::TokenCounter;
use tokio::sync::Notify;

/// How many questions are worked on at once; the rest wait.
const WORKERS: usize = 8;
/// How long open requests may go on once the server is asked to stop, and how
/// long the work of those that did not end may. With the writer's and the
/// tracer's own limits, stopping takes less than ten seconds.
const FINISH_WITHIN: Duration = Duration::from_secs(2);
const ABANDON_WITHIN: Duration = Duration::from_secs(1);

/// The first pass of the folder sync leaves the start of the server alone.
const SYNC_AFTER: Duration = Duration::from_secs(5);

const MEASURE_EVERY: Duration = Duration::from_secs(30);
/// How often to look whether the store should calibrate itself.
const CALIBRATE_EVERY: Duration = Duration::from_secs(60);

type Env<'a> = &'a dyn Fn(&str) -> Option<String>;

pub struct Options {
    /// Else `CYMATIX_CONFIG`, else `cymatix.toml` in the working folder.
    pub config: Option<PathBuf>,
    /// Else the store the config names.
    pub store: Option<PathBuf>,
    pub host: String,
    /// Else the one the config names.
    pub port: Option<u16>,
    /// Write nothing at all to the store.
    pub read_only: bool,
    /// Where plugins keep their files.
    pub plugin_data: PathBuf,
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

/// What every request can use.
pub(crate) struct Shared {
    engine: RwLock<Arc<Engine>>,
    pub tokens: TokenCounter,
    pub upstream: Upstream,
    /// Chats are saved.
    pub learns: bool,
    pub seats: Seats,
    pub protections: Arc<Protections>,
    /// `CYMATIX_STAGE_DUMP=1`: requests may ask for the retrieval stages.
    pub may_dump: bool,
    /// The moment `CYMATIX_TEST_NOW` froze the clock at.
    pub frozen_at: Option<f64>,
    /// When somebody last asked or added something.
    pub active: Mutex<Instant>,
    /// The settings file this server was started with, if one was named.
    pub settings: Option<PathBuf>,
    /// `POST /admin/shutdown`
    pub ends: Notify,
}

impl Shared {
    /// The engine on the current store, for the server itself. A request asks
    /// [`caller::Caller::engine`], which shows only what the caller may see.
    pub fn whole_engine(&self) -> Arc<Engine> {
        let engine = self.engine.read();
        engine.unwrap_or_else(PoisonError::into_inner).clone()
    }

    pub fn is_active(&self) {
        *self.active.lock().unwrap_or_else(PoisonError::into_inner) = Instant::now();
    }

    pub fn go_on_with(&self, engine: Arc<Engine>) {
        let current = self.engine.write();
        *current.unwrap_or_else(PoisonError::into_inner) = engine;
    }
}

/// A server that has its store open and its port taken.
pub struct Server {
    listener: TcpListener,
    address: SocketAddr,
    shared: Arc<Shared>,
    telemetry: Option<Telemetry>,
}

impl Server {
    pub fn open(options: &Options, env: Env<'_>) -> Result<Self, ServerError> {
        let host = address_of(&options.host)?;
        let failed = |e: &dyn fmt::Display| ServerError(e.to_string());
        let (mut config, warnings) =
            Config::load(options.config.as_deref(), env).map_err(|e| failed(&e))?;
        for warning in warnings {
            log::warn!("{warning}");
        }
        if options.config.is_some() && config.source.status == "missing" {
            let path = &config.source.path;
            return Err(ServerError(format!("no such config file: {path}")));
        }
        let found = cymatix_plugins::find(&config, env, env!("CARGO_PKG_VERSION"));
        let found = found.map_err(ServerError)?;
        access::guards(&found, &config)?;
        let protections = Protections::new(&config, host, offers(&found, Part::Authenticate))?;

        let port = match options.port {
            Some(port) => port,
            None => u16::try_from(config.server.port).map_err(|_| {
                ServerError(format!("[server] port = {} is no port", config.server.port))
            })?,
        };
        if let Some(path) = &options.store {
            config.genome.path = path.to_string_lossy().into_owned();
        }
        let store = PathBuf::from(&config.genome.path);
        let clock = clock::from_env(env);
        let is_set = |name: &str| env(name).is_some_and(|v| !v.trim().is_empty());
        let frozen_at = is_set("CYMATIX_TEST_NOW")
            .then(|| (clock.now(), clock.now()))
            .filter(|(a, b)| a == b)
            .map(|(at, _)| at);
        let settings = StoreSettings::load(&store);
        settings.apply_to(&mut config.sync);
        let access = match options.read_only {
            true => StoreAccess::ReadOnly,
            false if settings.is_frozen => StoreAccess::Frozen,
            false => StoreAccess::ReadWrite,
        };
        let upstream = Upstream::new(&config).map_err(|e| failed(&e))?;
        let telemetry = Telemetry::start(&config.telemetry, env);
        let engine = Engine::open(&store, config, access, clock, env).map_err(|e| failed(&e))?;

        let address = SocketAddr::new(host, port);
        let listener = TcpListener::bind(address)
            .map_err(|e| ServerError(format!("cannot listen on {address}: {e}")))?;
        listener.set_nonblocking(true).map_err(|e| failed(&e))?;
        // Whoever asks before the plugins are ready waits.
        let port = listener.local_addr().map_err(|e| failed(&e))?.port();
        let url = format!("http://127.0.0.1:{port}");
        let plugins = Access::start(
            found,
            engine.config(),
            url,
            options.plugin_data.clone(),
            env,
        );
        let engine = match &plugins {
            Some(plugins) if plugins.checks_ingests() => engine.with_policy(plugins.clone()),
            _ => engine,
        };
        let protections = protections.with(plugins);
        Ok(Self {
            telemetry,
            address: listener.local_addr().map_err(|e| failed(&e))?,
            listener,
            shared: Arc::new(Shared {
                engine: RwLock::new(Arc::new(engine)),
                upstream,
                learns: !env("CYMATIX_DISABLE_LEARN").is_some_and(|v| {
                    let v = v.trim().to_lowercase();
                    ["1", "true", "yes", "on"].contains(&v.as_str())
                }),
                tokens: TokenCounter::open(
                    &store.with_file_name("metrics.json"),
                    !options.read_only,
                ),
                seats: Seats::new(WORKERS),
                // A dump shows the whole candidate pool.
                may_dump: !protections.controls_access()
                    && env("CYMATIX_STAGE_DUMP").is_some_and(|v| v.trim() == "1"),
                protections: Arc::new(protections),
                frozen_at,
                active: Mutex::new(Instant::now()),
                settings: options.config.clone(),
                ends: Notify::new(),
            }),
        })
    }

    /// With the real port, when port 0 asked for any.
    pub fn address(&self) -> SocketAddr {
        self.address
    }

    /// Serves until `stop` completes and the open requests are answered, or
    /// have had a moment for it.
    pub fn run(self, stop: impl Future<Output = ()> + Send + 'static) -> Result<(), ServerError> {
        let refreshing = refresh_indexes(&self.shared);
        let syncing = sync_folders(&self.shared);
        let checking = check_sources(&self.shared);
        let calibrating = calibrate(&self.shared);
        let measuring = self.telemetry.as_ref().map(|_| measure_log(&self.shared));
        let telemetry = self.telemetry;
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .max_blocking_threads(WORKERS + Seats::OTHERS + access::ASKING)
            .enable_all()
            .build();
        let shared = self.shared.clone();
        let served = runtime.and_then(|runtime| {
            let served = runtime.block_on(async {
                let listener = tokio::net::TcpListener::from_std(self.listener)?;
                let app = routes::router(self.shared);
                let app = app.into_make_service_with_connect_info::<SocketAddr>();
                let (asked, is_asked) = tokio::sync::oneshot::channel();
                let ending = shared.clone();
                let stop = async move {
                    tokio::select! {
                        () = stop => {}
                        () = ending.ends.notified() => {}
                    }
                    let _ = asked.send(());
                };
                let too_long = async {
                    if is_asked.await.is_err() {
                        // The server ended by itself.
                        std::future::pending::<()>().await;
                    }
                    tokio::time::sleep(FINISH_WITHIN).await;
                };
                tokio::select! {
                    served = axum::serve(listener, app).with_graceful_shutdown(stop) => served,
                    () = too_long => {
                        log::warn!("stopped before every open request was answered");
                        Ok(())
                    }
                }
            });
            // Dropping it would wait for a question that waits for the store.
            runtime.shutdown_timeout(ABANDON_WITHIN);
            served
        });
        shared.tokens.flush();
        // A build that has begun may go on; it ends with the program.
        drop((refreshing, syncing, checking, calibrating, measuring));
        shared.whole_engine().close();
        shared.protections.stop();
        if let Some(telemetry) = telemetry {
            telemetry.finish();
        }
        served.map_err(|e| ServerError(format!("the server failed: {e}")))
    }
}

/// Looks every few seconds whether the search indexes beside the store are
/// due to be built again, until what it returns is dropped.
fn refresh_indexes(shared: &Arc<Shared>) -> Option<mpsc::Sender<()>> {
    if shared.whole_engine().access() == StoreAccess::ReadOnly {
        return None;
    }
    let mut refresher = Refresher::new(shared.whole_engine().config())?;
    let (stop, stopped) = mpsc::channel::<()>();
    let shared = shared.clone();
    let look = move || {
        let started = Instant::now();
        while stopped.recv_timeout(refresher.pause()) == Err(RecvTimeoutError::Timeout) {
            let now = started.elapsed().as_secs_f64();
            shared.whole_engine().refresh_indexes(&mut refresher, now);
        }
    };
    in_background("cymatix-refresh", look).then_some(stop)
}

/// Keeps the store in step with its folders, when that is on, until what it
/// returns is dropped.
fn sync_folders(shared: &Arc<Shared>) -> Option<mpsc::Sender<()>> {
    let interval = shared.whole_engine().sync_interval_s()?;
    let interval = Duration::try_from_secs_f64(interval).unwrap_or(Duration::MAX);
    let (stop, stopped) = mpsc::channel::<()>();
    let shared = shared.clone();
    let sync = move || {
        let mut pause = SYNC_AFTER.min(interval);
        while stopped.recv_timeout(pause) == Err(RecvTimeoutError::Timeout) {
            if let Err(e) = shared.whole_engine().sync_folders(false) {
                log::warn!("the folder sync failed and is tried again: {e}");
            }
            pause = interval;
        }
    };
    in_background("cymatix-sync", sync).then_some(stop)
}

/// Looks for source files that have changed, every `[genome] compact_interval`
/// seconds. Python does it before the first question after that time.
fn check_sources(shared: &Arc<Shared>) -> mpsc::Sender<()> {
    let (stop, stopped) = mpsc::channel::<()>();
    let shared = shared.clone();
    let check = move || {
        let mut last = shared.whole_engine().now();
        while stopped.recv_timeout(Duration::from_secs(60)) == Err(RecvTimeoutError::Timeout) {
            let engine = shared.whole_engine();
            if engine.now() - last > engine.config().genome.compact_interval {
                last = engine.now();
                if let Err(e) = engine.mark_changed_sources() {
                    log::warn!("looking for changed source files failed: {e}");
                }
            }
        }
    };
    in_background("cymatix-sources", check);
    stop
}

/// Lets the store find out when its matches can be trusted, whenever that is
/// due. One thread does it, and rests longer than it works.
fn calibrate(shared: &Arc<Shared>) -> mpsc::Sender<()> {
    let (stop, stopped) = mpsc::channel::<()>();
    let shared = shared.clone();
    let work = move || {
        let goes_on = |pause| stopped.recv_timeout(pause) == Err(RecvTimeoutError::Timeout);
        while goes_on(CALIBRATE_EVERY) {
            // The settings and the store can change while the server runs. A
            // store that is left must not stay open for this.
            let engine = shared.whole_engine();
            let is_served = || Arc::ptr_eq(&engine, &shared.whole_engine());
            let rest = |took| goes_on(2 * took) && is_served();
            if let Err(e) = engine.calibrate_know(&rest) {
                log::warn!("the store could not calibrate itself: {e}");
            }
        }
    };
    in_background("cymatix-calibrate", work);
    stop
}

/// Reports the size of the store's write-ahead log twice a minute.
fn measure_log(shared: &Arc<Shared>) -> mpsc::Sender<()> {
    let (stop, stopped) = mpsc::channel::<()>();
    let shared = shared.clone();
    let measure = move || loop {
        let mut log = shared.whole_engine().store().path().as_os_str().to_owned();
        log.push("-wal");
        let size = std::fs::metadata(log).map_or(0, |log| log.len());
        metrics::set("cymatix_genome_wal_size_bytes", size as f64, &[]);
        if stopped.recv_timeout(MEASURE_EVERY) != Err(RecvTimeoutError::Timeout) {
            break;
        }
    };
    in_background("cymatix-measure", measure);
    stop
}

fn in_background(name: &str, work: impl FnOnce() + Send + 'static) -> bool {
    let started = std::thread::Builder::new().name(name.into()).spawn(work);
    if let Err(e) = &started {
        log::warn!("{name} does not run: {e}");
    }
    started.is_ok()
}

fn address_of(host: &str) -> Result<IpAddr, ServerError> {
    match host {
        "localhost" => Ok(IpAddr::V4(Ipv4Addr::LOCALHOST)),
        host => host
            .parse()
            .map_err(|_| ServerError(format!("'{host}' is no address to serve on"))),
    }
}

pub(crate) fn loopback(host: &str) -> Result<IpAddr, ServerError> {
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
