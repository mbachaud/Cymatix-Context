//! The commands that read a store or ask a running server. Each does what the
//! Python command of the same name does (`cli/cmd_*.py`).

pub mod compare;
pub mod config;
pub mod diag;
pub mod document;
pub mod marks;
pub mod mcp;
pub mod packet;
pub mod plugins;
pub mod query;
pub mod report;
pub mod status;
pub mod trace;
pub mod trace_switch;
pub mod uninstall;
pub mod update;

use std::path::PathBuf;
use std::time::Duration;

use cymatix_core::clock;
use cymatix_core::config::Config;
use cymatix_core::engine::{Access, Engine};
use cymatix_core::store_settings::StoreSettings;

pub type Env<'a> = &'a dyn Fn(&str) -> Option<String>;

fn load_config(path: Option<&std::path::Path>, env: Env<'_>) -> Result<Config, String> {
    let (config, warnings) = Config::load(path, env).map_err(|e| e.to_string())?;
    for warning in warnings {
        log::warn!("{warning}");
    }
    Ok(config)
}

/// Opens the store of the settings; `work` asks it. Creates it when there is
/// none, as the server does.
fn with_engine<T>(
    env: Env<'_>,
    work: impl FnOnce(&Engine) -> Result<T, String>,
) -> Result<T, String> {
    let config = load_config(None, env)?;
    let store = PathBuf::from(&config.genome.path);
    let access = match StoreSettings::load(&store).is_frozen {
        true => Access::Frozen,
        false => Access::ReadWrite,
    };
    // Traces are about what a server delivers.
    let env = |name: &str| match name {
        "CYMATIX_TRACE_ENABLED" => Some("0".into()),
        name => env(name),
    };
    let engine = Engine::open(&store, config, access, clock::from_env(&env), &env);
    let engine = engine.map_err(|e| e.to_string())?;
    let done = work(&engine);
    engine.close();
    done
}

/// For servers on this computer: never through a proxy, never led elsewhere.
pub fn client(patience: Duration) -> Result<reqwest::blocking::Client, String> {
    let plain = || {
        reqwest::blocking::Client::builder()
            .timeout(patience)
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
    };
    // Without certificates in the system only `https` does not work.
    let client = plain().build();
    let client = client.or_else(|_| plain().tls_certs_only([]).build());
    client.map_err(|e| e.to_string())
}

/// `20261224-231500`. SQLite knows the time zone of this computer.
pub fn local_time(since_1970: Duration) -> Result<String, String> {
    let sql = "SELECT strftime('%Y%m%d-%H%M%S', ?, 'unixepoch', 'localtime')";
    let seconds = i64::try_from(since_1970.as_secs()).map_err(|e| e.to_string())?;
    let time = rusqlite::Connection::open_in_memory()
        .and_then(|conn| conn.query_row(sql, [seconds], |row| row.get(0)));
    time.map_err(|e| e.to_string())
}
