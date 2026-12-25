//! Servers that open one store at the same moment.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use rusqlite::config::DbConfig;
use rusqlite::Connection;

const SERVERS: usize = 8;
const ROUNDS: usize = 25;

struct Folder(PathBuf);

impl Folder {
    fn new(name: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("cymatix-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("cymatix.toml"), "[trace]\nenabled = false\n").unwrap();
        Self(dir)
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

struct Server(Child);

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn start(dir: &Path, store: &Path, read_only: bool) -> Server {
    let mut command = Command::new(env!("CARGO_BIN_EXE_cymatix-rs"));
    command
        .args(["serve", "--port", "0", "--config"])
        .arg(dir.join("cymatix.toml"))
        .arg("--store")
        .arg(store)
        .current_dir(dir)
        .env_remove("RUST_LOG")
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    if read_only {
        command.arg("--read-only");
    }
    Server(command.spawn().unwrap())
}

/// Its answer to `/health`, or what it said before it stopped.
fn health(server: &mut Server) -> Result<(), String> {
    let mut said = String::new();
    let mut lines = BufReader::new(server.0.stderr.take().unwrap());
    let address = loop {
        let from = said.len();
        if lines.read_line(&mut said).unwrap() == 0 {
            return Err(said);
        }
        if let Some((_, address)) = said[from..].split_once("listens on http://") {
            break address.trim().to_owned();
        }
    };
    let mut stream = TcpStream::connect(&address).map_err(|e| e.to_string())?;
    stream
        .set_read_timeout(Some(Duration::from_secs(30)))
        .unwrap();
    write!(
        stream,
        "GET /health HTTP/1.1\r\nHost: {address}\r\nConnection: close\r\n\r\n"
    )
    .unwrap();
    let mut answer = String::new();
    stream
        .read_to_string(&mut answer)
        .map_err(|e| e.to_string())?;
    if answer.starts_with("HTTP/1.1 200") {
        Ok(())
    } else {
        Err(format!("{said}{answer}"))
    }
}

/// `leave_log`: the store has the `-wal` and `-shm` files of a writer that
/// ended before it could clean up.
fn open_together(name: &str, read_only: bool, leave_log: bool) {
    let source = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/store-parties.db");
    let dir = Folder::new(name);
    let mut failed = Vec::new();
    for round in 0..ROUNDS {
        let store = dir.0.join(format!("{round}.db"));
        std::fs::copy(&source, &store).unwrap();
        let db = Connection::open(&store).unwrap();
        db.query_row("PRAGMA journal_mode = WAL", [], |_| Ok(()))
            .unwrap();
        db.set_db_config(DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, leave_log)
            .unwrap();
        db.execute("UPDATE genes SET epigenetics = epigenetics", [])
            .unwrap();
        drop(db);
        assert_eq!(dir.0.join(format!("{round}.db-wal")).exists(), leave_log);
        let mut servers: Vec<_> = (0..SERVERS)
            .map(|_| start(&dir.0, &store, read_only))
            .collect();
        for server in &mut servers {
            if let Err(said) = health(server) {
                failed.push(format!("round {round}: {said}"));
            }
        }
    }
    assert!(
        failed.is_empty(),
        "{} of {} servers failed:\n{}",
        failed.len(),
        SERVERS * ROUNDS,
        failed.concat()
    );
}

#[test]
fn eight_readers_open_one_store_together() {
    open_together("readers", true, false);
}

#[test]
fn eight_readers_open_one_store_with_a_log_left_behind() {
    open_together("readers-log", true, true);
}

#[test]
fn eight_servers_open_one_store_together() {
    open_together("servers", false, false);
}

#[test]
fn eight_servers_open_one_store_with_a_log_left_behind() {
    open_together("servers-log", false, true);
}
