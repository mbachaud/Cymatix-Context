//! `launcher`: the dashboard, and the servers it looks after
//! (`launcher/app.py`).

pub mod account;
pub mod host_status;
pub mod lanes;
mod log_file;
pub mod pages;
pub mod panels;
pub mod plugin_page;
pub mod plugins;
pub mod processes;
pub mod service;
pub mod state;
pub mod stores;
pub mod supervisor;
pub mod support;
pub mod web;

use std::io::Write as _;
use std::net::{IpAddr, Ipv4Addr, TcpListener};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use clap::{Args, ValueEnum};
use cymatix_core::config::Config;
use cymatix_core::lanes::{resolve, PRIMARY};
use cymatix_plugins::{folder_of, TRUSTED};
use serde_json::json;

use crate::commands::trace_switch::settings_file;
use crate::output::BAD_ARGUMENTS;
use crate::roots::Roots;
use lanes::{Plan, Setting};
use processes::is_gone_within;
use supervisor::{Failure, Supervisor};
use web::{Extra, Launcher};

/// What the desktop app waits for on stdout.
const READY: &str = "CYMATIX_LAUNCHER_READY";
const TOKEN: &str = "CYMATIX_LAUNCHER_TOKEN";
const PARENT: &str = "CYMATIX_DESKTOP_PARENT_PID";

/// The environment of this program.
pub type OwnEnv = fn(&str) -> Option<String>;

#[derive(Args)]
pub struct Options {
    /// Start the launcher, or start it at every login from now on, or no more
    #[arg(value_enum, default_value = "run")]
    command: Task,
    /// A loopback address for the dashboard
    #[arg(long, default_value = "127.0.0.1")]
    host: String,
    /// The port of the dashboard; 0 takes any that is free
    #[arg(long, default_value_t = 11438)]
    port: u16,
    /// For the desktop app: opens no browser, and says on stdout where it
    /// listens. CYMATIX_LAUNCHER_TOKEN is asked for then, when it is set
    #[arg(long)]
    headless: bool,
    /// Also look after the server for measurements ([server] bench_*)
    #[arg(long)]
    bench: bool,
    /// Add the log to this file too
    #[arg(long, value_name = "FILE")]
    log_file: Option<PathBuf>,
    /// The address of the main server
    #[arg(long, default_value = "127.0.0.1")]
    cymatix_host: String,
    /// The port of the main server
    #[arg(long, default_value_t = 11437)]
    cymatix_port: u16,
    /// Start no server
    #[arg(long)]
    no_autostart: bool,
    /// Open no browser
    #[arg(long)]
    no_browser: bool,
    /// Where to ask which models are loaded
    #[arg(long, value_name = "URL", default_value = "http://127.0.0.1:11434")]
    ollama_base_url: String,
    /// With install-service and uninstall-service: only say what would happen
    #[arg(long)]
    dry_run: bool,
    /// Write more to the log
    #[arg(short, long)]
    verbose: bool,
    #[arg(long, hide = true)]
    tray: bool,
    #[arg(long, hide = true)]
    native: bool,
}

#[derive(Clone, Copy, PartialEq, ValueEnum)]
enum Task {
    Run,
    InstallService,
    UninstallService,
}

pub fn run(options: Options, env: OwnEnv) -> ExitCode {
    if options.tray || options.native {
        eprintln!(
            "--tray and --native are gone: the desktop app has the tray icon and the window. \
             Without them the dashboard opens in the browser."
        );
        return BAD_ARGUMENTS.into();
    }
    // The servers must not inherit it. Nothing else runs yet.
    let token = env(TOKEN).map(|token| token.trim().to_string());
    std::env::remove_var(TOKEN);
    let token = token.filter(|token| options.headless && !token.is_empty());

    let done = Roots::real(&env).and_then(|roots| match options.command {
        Task::Run => {
            let folder = roots.state.join("launcher");
            log_file::begin(&folder, options.log_file.as_deref(), options.verbose);
            start(&options, token, roots, env)
        }
        Task::InstallService => {
            let done = service::install(&roots, options.port, options.dry_run);
            done.map(|text| println!("{text}"))
        }
        Task::UninstallService => {
            service::uninstall(&roots, options.dry_run).map(|text| println!("{text}"))
        }
    });
    match done {
        Ok(()) => ExitCode::SUCCESS,
        Err(problem) => {
            eprintln!("{problem}");
            ExitCode::FAILURE
        }
    }
}

fn loopback(host: &str) -> Result<IpAddr, String> {
    let address = match host {
        "localhost" => Some(Ipv4Addr::LOCALHOST.into()),
        host => host.parse().ok().filter(IpAddr::is_loopback),
    };
    address.ok_or_else(|| {
        format!(
            "the dashboard can start and stop servers, so it is only for this computer: '{host}' \
             is no loopback address such as 127.0.0.1"
        )
    })
}

fn start(
    options: &Options,
    token: Option<String>,
    roots: Roots,
    env: OwnEnv,
) -> Result<(), String> {
    let address = (loopback(&options.host)?, options.port);
    let listener = TcpListener::bind(address)
        .map_err(|e| format!("cannot listen on {}:{}: {e}", options.host, options.port))?;
    let port = listener.local_addr().map_err(|e| e.to_string())?.port();

    let launcher = Arc::new(set_up(options, token, roots, env));
    launcher.primary.note_launcher();
    start_servers(&launcher, options.no_autostart);

    if options.headless {
        let ready = json!({"host": options.host, "port": port, "pid": std::process::id()});
        let mut out = std::io::stdout();
        let written = writeln!(out, "{READY} {ready}").and_then(|()| out.flush());
        written.map_err(|e| format!("nobody reads where the launcher listens: {e}"))?;
    }
    let parent = env(PARENT).and_then(|pid| pid.parse().ok());
    if let Some(parent) = parent.filter(|pid| options.headless && *pid > 0) {
        let launcher = launcher.clone();
        // An app that was killed cannot say goodbye.
        std::thread::spawn(move || {
            while !is_gone_within(parent, Duration::from_secs(2)) {}
            log::warn!("the desktop app (pid {parent}) is gone, so the launcher ends");
            launcher.ends.notify_one();
        });
    }
    let url = format!("http://{}:{port}/", options.host);
    log::info!("the dashboard is at {url}");
    if !options.headless && !options.no_browser {
        println!("The dashboard is at {url}");
        if let Err(e) = open::that_detached(&url) {
            log::warn!("the browser could not be opened; go to {url} yourself: {e}");
        }
    }
    let served = web::serve(launcher.clone(), listener, crate::interrupted());
    launcher.plugins.stop();
    launcher.stop_servers("launcher shutdown");
    served
}

/// Works out which servers there are.
fn set_up(options: &Options, token: Option<String>, roots: Roots, env: OwnEnv) -> Launcher {
    let base = roots.cwd.clone();
    let state = roots.state.join("launcher");
    let config = Config::load(None, &env).map(|(config, warnings)| {
        for warning in warnings {
            log::warn!("{warning}");
        }
        config
    });
    // The dashboard then shows what is wrong.
    let mut config = config.unwrap_or_else(|e| {
        log::error!("the settings cannot be used, so only the main server is looked after: {e}");
        Config::default()
    });
    let choice = env("CYMATIX_LAUNCHER_STATE_DIR").filter(|folder| !folder.is_empty());
    let choice = choice.map_or(state.clone(), PathBuf::from);
    let stores = stores::Stores::new(&base, &choice, env("CYMATIX_GENOME_PATH"));
    config.server.bench_enabled |= options.bench;
    config.server.port = options.cymatix_port.into();
    let active = stores.active(Some(&config));
    config.genome.path = active.to_string_lossy().into_owned();

    let python_path = env("PYTHONPATH");
    let setting = Setting {
        host: &options.cymatix_host,
        base: &base,
        program: &roots.program,
        state: &state,
        python_path: python_path.as_deref(),
    };
    let all = resolve(&config);
    let mut plans = lanes::plan(&all, &setting).unwrap_or_else(|e| {
        log::error!("the lanes do not fit together, so only the main server is looked after: {e}");
        lanes::unchecked(&all[..1], &setting)
    });
    let primary = plans.remove(0);
    for plan in &plans {
        let lane = &plan.lane;
        log::info!(
            "lane {}: port {}, store {}",
            lane.name,
            lane.port,
            lane.genome_path
        );
    }
    let asks_for_store = env("CYMATIX_DB_SELECT_MODAL").is_some_and(|is_on| {
        let is_on = is_on.trim().to_lowercase();
        ["1", "true", "yes", "on"].contains(&is_on.as_str())
    }) && !active.exists();
    let asked = host_status::Asked::new(roots.clone(), &env);
    let url = format!("http://{}:{}", options.cymatix_host, options.cymatix_port);
    let found = plugins::find(&config, &env);
    let disabled = &config.plugins.disabled;
    let is_on = |one: &&cymatix_plugins::Found| !disabled.contains(&one.name);
    let has_guard = found.iter().filter(is_on).any(|one| one.controls_access);
    let plugins = plugins::Plugins::start(found.clone(), url, &config, &roots);
    let plugins = Arc::new(plugins);
    let runs = plugins.clone();
    let plugin_page = plugin_page::PluginPage::new(plugin_page::Setup {
        found,
        settings: settings_file(None, &env).0,
        root: folder_of(&config, &env),
        plugins: config.plugins,
        keys: TRUSTED.to_vec(),
        core: env!("CARGO_PKG_VERSION").into(),
        safe: Box::new(account::Keyring {
            service: "cymatix".into(),
            is_off: env("CYMATIX_NO_KEYRING").is_some_and(|is| is == "1"),
        }),
        end: Box::new(move |name| runs.end(name)),
    });
    Launcher {
        host_status: host_status::HostStatus::new(move || host_status::report(&asked)),
        primary: Supervisor::new(web::with_choice(primary.spec, stores.is_chosen())),
        lane: primary.lane,
        lanes: plans.into_iter().map(Extra::new).collect(),
        plugins,
        plugin_page,
        support: support::Support {
            roots: roots.clone(),
            env,
            knows_who_asks: token.is_some(),
            has_guard,
            busy: std::sync::Mutex::default(),
        },
        stores,
        ollama: options.ollama_base_url.clone(),
        token,
        asks_for_store,
        ends: tokio::sync::Notify::new(),
        roots,
        env,
    }
}

/// Finds the servers that run already, and starts the others.
fn start_servers(launcher: &Launcher, starts_none: bool) {
    let said = |name: &str, done: Result<supervisor::Started, Failure>| match done {
        Ok(_) | Err(Failure::AlreadyRunning(_)) => {}
        Err(e) => log::error!("the server of lane {name} could not be started: {e}"),
    };
    if launcher.primary.adopt().is_none() && !starts_none {
        if launcher.asks_for_store {
            log::info!("there is no store yet: the dashboard asks for one");
        } else {
            said(PRIMARY, launcher.primary.start());
        }
    }
    for Extra { plan, server } in &launcher.lanes {
        if starts_none {
            break;
        }
        if server.adopt().is_none() && plan.lane.autostart {
            let copied = lanes::ensure_snapshot(plan, false).map_err(Failure::Failed);
            said(&plan.lane.name, copied.and_then(|_| server.start()));
        }
    }
}

impl Extra {
    fn new(plan: Plan) -> Self {
        Self {
            server: Supervisor::new(plan.spec.clone()),
            plan,
        }
    }
}

/// `~/x` as a path in the home folder, with the separators of this system.
pub fn expanded(path: &str, home: &Path) -> PathBuf {
    let slash = ['/', '\\'];
    let path = match path.strip_prefix('~') {
        Some(rest) if rest.is_empty() || rest.starts_with(slash) => {
            home.join(rest.trim_start_matches(slash))
        }
        _ => path.into(),
    };
    path.components().collect()
}
