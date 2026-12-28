//! The `cymatix` command.

pub mod chats;
pub mod commands;
mod ingest;
pub mod launcher;
pub mod lifecycle;
pub mod output;
pub mod roots;

use std::path::PathBuf;
use std::process::ExitCode;

use clap::{Args, CommandFactory, Parser, Subcommand, ValueEnum};
use commands::{
    compare, config, diag, document, marks, packet, plugins, query, report, status, trace,
    uninstall, update,
};
use cymatix_core::config::Config;
use cymatix_server::{mcp, Options, Server, ServerError};

use commands::mcp as chats_mcp;

/// Cymatix finds what matters in your files and gives it to your chat programs.
#[derive(Parser)]
#[command(name = "cymatix", version)]
struct Cli {
    #[command(subcommand)]
    command: Option<Command>,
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
        /// [default: the one of the settings, else 11437]
        #[arg(long)]
        port: Option<u16>,
        /// Write nothing at all to the store
        #[arg(long)]
        read_only: bool,
    },
    /// Add a file, or a folder of files, to the store.
    Ingest(ingest::Options),
    /// Ask the store a question.
    Query(query::Options),
    /// Ask for evidence that says how fresh it is.
    Packet(packet::Options),
    /// Ask only which sources to read again.
    RefreshTargets(packet::TargetOptions),
    /// Look at one document.
    #[command(alias = "gene")]
    Document {
        #[command(subcommand)]
        action: document::Action,
    },
    /// Say which answers were right, so that the store learns when it knows.
    Marks {
        #[command(subcommand)]
        action: marks::Action,
    },
    /// Look at the store itself.
    Diag {
        #[command(subcommand)]
        target: diag::Target,
    },
    /// Look at the settings.
    Config {
        #[command(subcommand)]
        action: config::Action,
    },
    /// Check the store, the settings and the servers.
    Status(status::Options),
    /// Show the dashboard and look after the servers.
    Launcher(launcher::Options),
    /// Put a newer version in the place of this one.
    Update(update::Options),
    /// Take Cymatix off this computer. Your stores stay unless you say so.
    Uninstall(uninstall::Options),
    /// Write one file to attach to a bug report. Nothing is sent.
    Report(report::Options),
    /// Turn the packet trace on or off, and work with it.
    Trace {
        #[command(subcommand)]
        action: Option<trace::Action>,
    },
    /// Ask two servers the same questions and write down the differences.
    Compare(compare::Options),
    #[command(hide = true, disable_help_flag = true)]
    Neighbors(Gone),
    #[command(hide = true, disable_help_flag = true)]
    Bench(Gone),
    /// Look at the plugins.
    Plugins {
        #[command(subcommand)]
        action: plugins::Action,
    },
    /// The name of a plugin that offers a command, and words for it.
    #[command(external_subcommand)]
    Plugin(Vec<String>),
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
    /// List the lanes and the address of each.
    Lanes,
    /// Connect a chat program.
    Install(chats_mcp::Install),
    /// Give a chat program the text that tells how to use Cymatix.
    InstallSkill(chats_mcp::InstallSkill),
    /// Connect a chat program with a plugin of its own kind.
    InstallPlugin(chats_mcp::InstallPlugin),
    /// Disconnect chat programs.
    Remove(chats_mcp::Remove),
}

/// Whatever such a command was given.
#[derive(Args)]
struct Gone {
    #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
    _rest: Vec<String>,
}

#[derive(Args)]
struct McpServe {
    /// The Cymatix server [default: CYMATIX_MCP_URL, else http://127.0.0.1:11437]
    #[arg(long, conflicts_with = "lane")]
    url: Option<String>,
    /// The lane whose server to use; see `mcp lanes`
    #[arg(long)]
    lane: Option<String>,
    /// Listen on HTTP instead of stdin
    #[arg(long)]
    http: bool,
    /// A loopback address
    #[arg(long, default_value = "127.0.0.1", requires = "http")]
    host: String,
    #[arg(long, default_value_t = 11441, requires = "http")]
    port: u16,
    /// End when stdin is closed, as it is when the program that started this
    /// one ends
    #[arg(long, requires = "http")]
    until_stdin_closes: bool,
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

/// Runs the command that was typed.
pub fn main() -> ExitCode {
    let Some(command) = Cli::parse().command else {
        return ask_for_more(&mut Cli::command());
    };
    let is_serving_tools = matches!(
        command,
        Command::Mcp {
            command: McpCommand::Serve(_)
        }
    );
    // The launcher writes its log to a file too.
    if !is_serving_tools && !matches!(command, Command::Launcher(_)) {
        log_from("warn");
    }
    let done = match command {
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
            plugin_data: match roots::Roots::real(&env) {
                Ok(roots) => launcher::plugins::data(&roots),
                // Only plugins need it, and theirs is then in this folder.
                Err(_) => ".cymatix/plugin-data".into(),
            },
        }),
        Command::Ingest(options) => {
            return ingest::run(&options, &env);
        }
        Command::Query(options) => return query::run(&options, &env),
        Command::Packet(options) => return packet::run(&options, &env),
        Command::RefreshTargets(options) => return packet::targets(&options, &env),
        Command::Document { action } => return document::run(&action, &env),
        Command::Marks { action } => return marks::run(&action, &env),
        Command::Diag { target } => return diag::run(&target, &env),
        Command::Config { action } => return config::run(&action, &env),
        Command::Status(options) => return status::run(&options, &env),
        Command::Launcher(options) => return launcher::run(options, env),
        Command::Update(options) => return update::run(&options, &env),
        Command::Uninstall(options) => return uninstall::run(&options, &env),
        Command::Report(options) => return report::run(&options, &env),
        Command::Compare(options) => return compare::run(&options, &env),
        Command::Trace { action } => {
            return match action {
                Some(action) => trace::run(&action, &env),
                None => {
                    let mut all = Cli::command();
                    let trace = all.find_subcommand_mut("trace");
                    ask_for_more(trace.expect("the command that was just read"))
                }
            }
        }
        Command::Plugins { action } => return plugins::run(&action, &env),
        Command::Plugin(words) => return plugin(&words),
        Command::Neighbors(_) => {
            return gone("neighbors", "the search behind it was removed (#593)")
        }
        Command::Bench(_) => {
            return gone("bench", "the page it opened is not part of this version")
        }
        Command::Mcp { command } => match command {
            McpCommand::Serve(mut options) => {
                if let Some(lane) = &options.lane {
                    match chats_mcp::lane_url(lane, &env) {
                        Ok((_, url)) => options.url = Some(url),
                        Err((problem, code)) => {
                            eprintln!("{problem}");
                            return code.into();
                        }
                    }
                }
                serve_mcp(options)
            }
            McpCommand::Lanes => return chats_mcp::show_lanes(&env),
            McpCommand::Install(options) => return chats_mcp::install(&options, &env),
            McpCommand::InstallSkill(options) => return chats_mcp::install_skill(&options, &env),
            McpCommand::InstallPlugin(options) => return chats_mcp::install_plugin(&options, &env),
            McpCommand::Remove(options) => return chats_mcp::remove(&options, &env),
        },
    };
    match done {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("cymatix: {e}");
            ExitCode::FAILURE
        }
    }
}

/// Only the name of a program or of a group of commands was typed.
fn ask_for_more(command: &mut clap::Command) -> ExitCode {
    eprintln!("{}", command.render_help());
    ExitCode::FAILURE
}

/// Runs the command of a plugin.
fn plugin(words: &[String]) -> ExitCode {
    let (name, words) = words.split_first().expect("clap found a word");
    let wrong = |problem: &str| {
        eprintln!("cymatix {name}: {problem}");
        output::BAD_ARGUMENTS.into()
    };
    let found = Config::load(None, &env).map_err(|e| e.to_string());
    let found = found.and_then(|(config, _)| {
        let roots = roots::Roots::real(&env)?;
        let mut all = launcher::plugins::find(&config, &env).into_iter();
        let url = format!("http://127.0.0.1:{}", config.server.port);
        Ok(all
            .find(|one| one.name == *name)
            .map(|one| (one, roots, url, config)))
    });
    let (found, roots, url, config) = match found {
        Ok(Some(found)) => found,
        Err(e) => return wrong(&e),
        Ok(None) => {
            // Most likely a slip, so clap says what there is.
            let kind = clap::error::ErrorKind::InvalidSubcommand;
            let mut all = Cli::command();
            let names = all
                .get_subcommands()
                .filter(|command| !command.is_hide_set());
            let names: Vec<&str> = names.map(clap::Command::get_name).collect();
            let text = format!(
                "unrecognized subcommand '{name}'\n\nThere are: {}, and the commands of plugins",
                names.join(", ")
            );
            all.error(kind, text).exit()
        }
    };
    let plugin = match found.plugin {
        Ok(plugin) => plugin,
        Err(why) => return wrong(&format!("the plugin does not run: {why}")),
    };
    let data = launcher::plugins::data(&roots);
    let belongs = cymatix_plugins::Belongs::new("command", url, data, &config);
    let Some(mut command) = cymatix_plugins::command(&plugin, &belongs, words) else {
        return wrong("the plugin offers no command");
    };
    match command.status() {
        Ok(status) => {
            let code = status.code().and_then(|code| u8::try_from(code).ok());
            code.map_or(ExitCode::FAILURE, ExitCode::from)
        }
        Err(e) => wrong(&format!("it cannot be started: {e}")),
    }
}

fn gone(command: &str, why: &str) -> ExitCode {
    eprintln!("cymatix {command} is gone: {why}");
    output::BAD_ARGUMENTS.into()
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
    eprintln!("cymatix listens on http://{}", server.address());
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
    let ends_with_stdin = options.until_stdin_closes;
    let options = mcp::Options {
        url: options.url,
        http: options.http.then_some((options.host, options.port)),
        profile: options.profile.map(|profile| match profile {
            Profile::Lean => mcp::Profile::Lean,
            Profile::Full => mcp::Profile::Full,
            Profile::RemoteRead => mcp::Profile::RemoteRead,
        }),
    };
    let stop = async move {
        match ends_with_stdin {
            true => tokio::select! {
                () = interrupted() => {}
                () = stdin_closed() => {}
            },
            false => interrupted().await,
        }
    };
    mcp::serve(&options, &env, stop)
}

async fn stdin_closed() {
    let (closed, is_closed) = tokio::sync::oneshot::channel();
    // A thread of its own, as nothing can call off a read from stdin.
    std::thread::spawn(move || {
        let _ = std::io::copy(&mut std::io::stdin(), &mut std::io::sink());
        let _ = closed.send(());
    });
    let _ = is_closed.await;
}
