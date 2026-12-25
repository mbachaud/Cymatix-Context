//! The `cymatix-rs` command.

mod ingest;

use std::path::PathBuf;
use std::process::ExitCode;

use clap::{Args, Parser, Subcommand, ValueEnum};
use cymatix_server::{mcp, Options, Server, ServerError};

/// The Rust version of Cymatix (in development; use the Python `cymatix`).
#[derive(Parser)]
#[command(name = "cymatix-rs", version)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Answer questions over HTTP. Creates the store when there is none.
    Serve {
        /// The settings [default: CYMATIX_CONFIG, else ./cymatix.toml]
        #[arg(long, value_name = "FILE")]
        config: Option<PathBuf>,
        /// The knowledge store [default: the one the settings name]
        #[arg(long, value_name = "FILE")]
        store: Option<PathBuf>,
        /// A loopback address
        #[arg(long, default_value = "127.0.0.1")]
        host: String,
        #[arg(long, default_value_t = 11442)]
        port: u16,
        /// Write nothing at all to the store
        #[arg(long)]
        read_only: bool,
    },
    /// Add a file, or a folder of files, to the store.
    Ingest(ingest::Options),
    /// Offer Cymatix to chat programs as tools.
    Mcp {
        #[command(subcommand)]
        command: McpCommand,
    },
}

#[derive(Subcommand)]
enum McpCommand {
    /// Speak the Model Context Protocol over stdin and stdout, or over HTTP.
    Serve(McpServe),
}

#[derive(Args)]
struct McpServe {
    /// The Cymatix server [default: CYMATIX_MCP_URL, else http://127.0.0.1:11437]
    #[arg(long)]
    url: Option<String>,
    /// Listen on HTTP instead of stdin
    #[arg(long)]
    http: bool,
    /// A loopback address
    #[arg(long, default_value = "127.0.0.1", requires = "http")]
    host: String,
    #[arg(long, default_value_t = 11441, requires = "http")]
    port: u16,
    /// The tools to offer [default: lean, or full if CYMATIX_MCP_FULL is set]
    #[arg(long, value_enum)]
    profile: Option<Profile>,
}

#[derive(Clone, Copy, ValueEnum)]
enum Profile {
    /// What an agent needs in every session
    Lean,
    Full,
    /// Only reading
    RemoteRead,
}

fn main() -> ExitCode {
    let done = match Cli::parse().command {
        Command::Serve {
            config,
            store,
            host,
            port,
            read_only,
        } => {
            log_from("warn");
            serve(&Options {
                config,
                store,
                host,
                port,
                read_only,
            })
        }
        Command::Ingest(options) => {
            log_from("warn");
            return ingest::run(&options, &env);
        }
        Command::Mcp {
            command: McpCommand::Serve(options),
        } => serve_mcp(options),
    };
    match done {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("cymatix-rs: {e}");
            ExitCode::FAILURE
        }
    }
}

/// Logs go to stderr, from this level on unless `RUST_LOG` says otherwise.
fn log_from(level: &str) {
    let filter = env_logger::Env::default().default_filter_or(level);
    env_logger::Builder::from_env(filter).init();
}

fn env(name: &str) -> Option<String> {
    std::env::var(name).ok()
}

/// Ctrl+C, and on Unix also being told to end, as the launcher does.
async fn interrupted() {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{signal, SignalKind};
        match signal(SignalKind::terminate()) {
            Ok(mut ended) => tokio::select! {
                _ = ended.recv() => return,
                () = ctrl_c() => return,
            },
            Err(e) => log::warn!("SIGTERM will not stop this server cleanly: {e}"),
        }
    }
    ctrl_c().await;
}

async fn ctrl_c() {
    if let Err(e) = tokio::signal::ctrl_c().await {
        log::warn!("Ctrl+C will not stop this server: {e}");
        std::future::pending::<()>().await;
    }
}

fn serve(options: &Options) -> Result<(), ServerError> {
    let server = Server::open(options, &env)?;
    eprintln!("cymatix-rs listens on http://{}", server.address());
    server.run(interrupted())
}

fn serve_mcp(options: McpServe) -> Result<(), ServerError> {
    let level = env("CYMATIX_MCP_LOG_LEVEL").unwrap_or_default();
    // Python's names for the levels.
    log_from(match level.trim().to_ascii_uppercase().as_str() {
        "DEBUG" => "debug",
        "WARNING" | "WARN" => "warn",
        "ERROR" | "CRITICAL" => "error",
        _ => "info",
    });
    let options = mcp::Options {
        url: options.url,
        http: options.http.then_some((options.host, options.port)),
        profile: options.profile.map(|profile| match profile {
            Profile::Lean => mcp::Profile::Lean,
            Profile::Full => mcp::Profile::Full,
            Profile::RemoteRead => mcp::Profile::RemoteRead,
        }),
    };
    mcp::serve(&options, &env, interrupted())
}
