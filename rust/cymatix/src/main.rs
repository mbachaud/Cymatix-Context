//! The `cymatix-rs` command.

use std::path::PathBuf;
use std::process::ExitCode;

use clap::{Parser, Subcommand};
use cymatix_server::{Options, Server, ServerError};

/// The Rust version of Cymatix (in development; use the Python `cymatix`).
#[derive(Parser)]
#[command(name = "cymatix-rs", version)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Answer questions over HTTP from an existing store.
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
}

fn main() -> ExitCode {
    let filter = env_logger::Env::default().default_filter_or("warn");
    env_logger::Builder::from_env(filter).init();
    let done = match Cli::parse().command {
        Command::Serve {
            config,
            store,
            host,
            port,
            read_only,
        } => serve(&Options {
            config,
            store,
            host,
            port,
            read_only,
        }),
    };
    match done {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("cymatix-rs: {e}");
            ExitCode::FAILURE
        }
    }
}

fn serve(options: &Options) -> Result<(), ServerError> {
    let server = Server::open(options, &|name| std::env::var(name).ok())?;
    eprintln!("cymatix-rs listens on http://{}", server.address());
    server.run(async {
        if let Err(e) = tokio::signal::ctrl_c().await {
            log::warn!("Ctrl+C will not stop this server: {e}");
            std::future::pending::<()>().await;
        }
    })
}
